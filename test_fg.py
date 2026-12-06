# -*- coding: utf-8 -*-
"""成品隔离与出货召回单元测试（直接调核心层）。

覆盖：入库唯一、重装必须用完旧包且每张恰好一次、占包/发货与问题包互斥、
问题命中整包扣住、重装后重判、待发单作废释放、已发货保留并可召回、
多问题重叠去重、幂等重送、非法操作无半成品、重启后事实仍可查、
大批张数按段交换。
"""
import os
import tempfile
import unittest

from spotink import core, fg
from spotink.store import connect


def setup_shop(conn):
    """搭一个最小印厂：一张已签出的工单专色，返回 (wo_id, target_id)。"""
    _, net = core.create_net(conn, {
        'name': 'n', 'paper': 'p', 'press': 'pr',
        'inks': ['白墨', '品红墨', '黄墨']})
    nid = net['id']
    core.add_points(conn, nid, {'points': [
        {'weights': [1, 0, 0], 'lab': [95, 0, 2], 'err': 0.2},
        {'weights': [0, 1, 0], 'lab': [48, 62, 6], 'err': 0.4},
        {'weights': [0, 0, 1], 'lab': [88, -6, 92], 'err': 0.4},
        {'weights': [0.5, 0.5, 0], 'lab': [70, 33, 4], 'err': 0.4},
        {'weights': [0.5, 0, 0.5], 'lab': [91, -3, 47], 'err': 0.4},
        {'weights': [0, 0.5, 0.5], 'lab': [66, 29, 50], 'err': 0.4},
    ]})
    pts = core.get_net(conn, nid)[1]['points']
    p = [x['id'] for x in pts]
    core.add_triangles(conn, nid, {'triangles': [[p[0], p[3], p[4]]]})
    core.add_supply(conn, {'batches': [
        {'ink': '白墨', 'qty': 60}, {'ink': '品红墨', 'qty': 60},
        {'ink': '黄墨', 'qty': 60}]})
    _, r = core.create_work_order(conn, {
        'name': 'wo', 'net_id': nid, 'targets': [
            {'name': '专色A', 'box_lo': [70, 20, 5], 'box_hi': [80, 30, 15],
             'qty': 100}]})
    wo, tid = r['work_order_id'], r['target_ids'][0]
    core.sign_work_order(conn, wo, {})
    return wo, tid


def print_job(conn, wo, tid, qty=100):
    core.print_target(conn, wo, {'target_id': tid, 'qty': qty})
    return core.get_work_order(conn, wo)[1]['targets'][0]['prints'][-1][
        'print_id']


def pkg_by_no(conn, no):
    for p in fg.list_packages(conn)[1]['packages']:
        if p['package_no'] == no:
            return p
    raise AssertionError(no)


class FGBase(unittest.TestCase):
    def setUp(self):
        self.conn = connect(':memory:')
        self.conn.isolation_level = None
        self.wo, self.tid = setup_shop(self.conn)

    def intake(self, op, print_id, sheets):
        return fg.register_intake(self.conn, {
            'op_key': op, 'print_id': print_id,
            'counted_sheets': sheets})[1]


class TestIntake(FGBase):
    def test_one_intake_per_print_and_numbering_from_one(self):
        pid = print_job(self.conn, self.wo, self.tid, 10)
        r = self.intake('i-1', pid, 500)
        p = r['package']
        self.assertEqual(p['sheets'], 500)
        self.assertEqual(p['segments'][0]['local_start'], 1)
        self.assertEqual(p['segments'][0]['local_end'], 500)
        self.assertEqual(p['segments'][0]['print_id'], pid)
        self.assertEqual(p['segments'][0]['origin_start'], 1)
        self.assertEqual(p['segments'][0]['origin_end'], 500)
        # 每张回执只能入库一次（换办理号也不行）
        with self.assertRaises(core.Conflict):
            self.intake('i-2', pid, 500)
        # 开机事实与墨账照常
        wo = core.get_work_order(self.conn, self.wo)[1]
        self.assertEqual(wo['targets'][0]['printed_qty'], 10.0)

    def test_bad_requests(self):
        pid = print_job(self.conn, self.wo, self.tid, 10)
        with self.assertRaises(core.NotFound):
            self.intake('i-x', 999, 1)
        with self.assertRaises(ValueError):
            self.intake('i-y', pid, 0)
        with self.assertRaises(ValueError):
            self.intake('i-z', pid, -1)
        # 未入库回执不能登记问题
        with self.assertRaises(core.Conflict):
            fg.add_problem(self.conn, {
                'op_key': 'p-x', 'print_id': 999, 'start': 1, 'end': 1})

    def test_idempotent_replay(self):
        pid = print_job(self.conn, self.wo, self.tid, 10)
        a = self.intake('i-1', pid, 10)
        b = self.intake('i-1', pid, 10)
        self.assertEqual(a, b)
        self.assertEqual(len(fg.list_packages(self.conn)[1]['packages']), 1)
        with self.assertRaises(core.Conflict):
            self.intake('i-1', pid, 9)   # 同号改内容


class TestRepack(FGBase):
    def _two(self):
        p1 = print_job(self.conn, self.wo, self.tid, 10)
        p2 = print_job(self.conn, self.wo, self.tid, 10)
        a = self.intake('i-1', p1, 300)['package']
        b = self.intake('i-2', p2, 200)['package']
        return p1, p2, a, b

    def test_repack_by_segment_order_and_old_exits(self):
        p1, p2, a, b = self._two()
        _, r = fg.repack(self.conn, {
            'op_key': 'r-1', 'package_ids': [a['package_id'], b['package_id']],
            'outputs': [
                {'segments': [
                    {'package_id': b['package_id'], 'start': 150, 'end': 200},
                    {'package_id': a['package_id'], 'start': 300, 'end': 300},
                    {'package_id': a['package_id'], 'start': 1, 'end': 100}]},
                {'segments': [
                    {'package_id': a['package_id'], 'start': 101, 'end': 299},
                    {'package_id': b['package_id'], 'start': 1, 'end': 149}]},
            ]})
        na, nb = r['new_packages']
        self.assertEqual(na['sheets'], 51 + 1 + 100)
        self.assertEqual(na['segments'][0]['local_start'], 1)
        # 段内顺序保持：新包第 1 张对应旧包 b 第 150 张
        self.assertEqual(na['segments'][0]['print_id'], p2)
        self.assertEqual(na['segments'][0]['origin_start'], 150)
        self.assertEqual(na['segments'][0]['local_end'], 51)
        self.assertEqual(na['segments'][1]['local_start'], 52)
        self.assertEqual(na['segments'][1]['origin_start'], 300)
        self.assertEqual(na['segments'][2]['local_start'], 53)
        self.assertEqual(na['segments'][2]['origin_start'], 1)
        self.assertEqual(na['segments'][2]['local_end'], 152)
        self.assertEqual(nb['sheets'], 199 + 149)
        self.assertEqual(nb['segments'][-1]['print_id'], p2)
        self.assertEqual(nb['segments'][-1]['origin_end'], 149)
        # 旧包退出库存、新包号
        old = {p['package_no']: p for p in
               fg.list_packages(self.conn)[1]['packages']}
        self.assertEqual(old[a['package_no']]['state'], 'repacked')
        self.assertEqual(old[b['package_no']]['state'], 'repacked')
        self.assertNotEqual(na['package_no'], a['package_no'])

    def test_must_use_all_old_and_exactly_once(self):
        p1, p2, a, b = self._two()
        # 漏掉一个旧包
        with self.assertRaises(core.Conflict):
            fg.repack(self.conn, {
                'op_key': 'r-1',
                'package_ids': [a['package_id'], b['package_id']],
                'outputs': [{'segments': [
                    {'package_id': a['package_id'], 'start': 1, 'end': 300}]}]})
        # 重复取用
        with self.assertRaises(core.Conflict):
            fg.repack(self.conn, {
                'op_key': 'r-2', 'package_ids': [a['package_id']],
                'outputs': [{'segments': [
                    {'package_id': a['package_id'], 'start': 1, 'end': 300},
                    {'package_id': a['package_id'], 'start': 1, 'end': 1}]}]})
        # 少取
        with self.assertRaises(core.Conflict):
            fg.repack(self.conn, {
                'op_key': 'r-3', 'package_ids': [a['package_id']],
                'outputs': [{'segments': [
                    {'package_id': a['package_id'], 'start': 1, 'end': 299}]}]})
        # 超出范围 / 未选中
        with self.assertRaises(ValueError):
            fg.repack(self.conn, {
                'op_key': 'r-4', 'package_ids': [a['package_id']],
                'outputs': [{'segments': [
                    {'package_id': a['package_id'], 'start': 1, 'end': 301}]}]})
        # 失败必须无半成品：包数仍是 2，旧包仍在库
        pkgs = fg.list_packages(self.conn)[1]['packages']
        self.assertEqual(len(pkgs), 2)
        self.assertTrue(all(p['state'] == 'in_stock' for p in pkgs))

    def test_repack_skips_reserved(self):
        pid = print_job(self.conn, self.wo, self.tid, 10)
        a = self.intake('i-1', pid, 10)['package']
        fg.create_shipment(self.conn, {
            'op_key': 's-1', 'recipient': '客户甲',
            'package_ids': [a['package_id']]})
        with self.assertRaises(core.Conflict):
            fg.repack(self.conn, {
                'op_key': 'r-1', 'package_ids': [a['package_id']],
                'outputs': [{'segments': [
                    {'package_id': a['package_id'], 'start': 1, 'end': 10}]}]})


class TestIsolationAndRecall(FGBase):
    def _base(self):
        """PKG-1: 500 张（回执1）；PKG-2: 400 张（回执2）；PKG-3: 100 张（回执3）。"""
        p1 = print_job(self.conn, self.wo, self.tid, 10)
        p2 = print_job(self.conn, self.wo, self.tid, 10)
        p3 = print_job(self.conn, self.wo, self.tid, 10)
        a = self.intake('i-1', p1, 500)['package']
        b = self.intake('i-2', p2, 400)['package']
        c = self.intake('i-3', p3, 100)['package']
        return p1, p2, p3, a, b, c

    def test_problem_holds_whole_package_and_rejudge_after_repack(self):
        p1, p2, p3, a, b, c = self._base()
        _, r = fg.add_problem(self.conn, {
            'op_key': 'q-1', 'print_id': p1, 'start': 200, 'end': 260,
            'note': '中间一段蹭脏'})
        held = {x['package_no']: x for x in r['held_packages']}
        # 只扣住含问题张号的包（整包），p2/c 干净
        self.assertIn(a['package_no'], held)
        self.assertNotIn(c['package_no'], held)
        self.assertNotIn(b['package_no'], held)
        self.assertEqual(held[a['package_no']]['affected_sheets'], 61)
        # 含问题包的占包/发货一律拒绝
        with self.assertRaises(core.Conflict):
            fg.create_shipment(self.conn, {
                'op_key': 's-1', 'recipient': '客户甲',
                'package_ids': [a['package_id']]})
        # 拆开：干净段单独成包，问题段单独成包
        _, rr = fg.repack(self.conn, {
            'op_key': 'r-1', 'package_ids': [a['package_id']],
            'outputs': [
                {'segments': [{'package_id': a['package_id'],
                               'start': 1, 'end': 199}]},
                {'segments': [{'package_id': a['package_id'],
                               'start': 200, 'end': 260}]},
                {'segments': [{'package_id': a['package_id'],
                               'start': 261, 'end': 500}]},
            ]})
        clean1, dirty, clean2 = rr['new_packages']
        self.assertFalse(clean1['held'])
        self.assertTrue(dirty['held'])
        self.assertEqual(dirty['affected_sheets'], 61)
        # 脏段新包仍不能占包；干净段可以重新占包发货
        with self.assertRaises(core.Conflict):
            fg.create_shipment(self.conn, {
                'op_key': 's-bad', 'recipient': '客户甲',
                'package_ids': [dirty['package_id']]})
        _, sh = fg.create_shipment(self.conn, {
            'op_key': 's-good', 'recipient': '客户乙',
            'package_ids': [clean1['package_id'], clean2['package_id']]})
        _, cf = fg.confirm_shipment(self.conn, sh['shipment']['shipment_id'],
                                    {'op_key': 's-good-confirm'})
        self.assertEqual(cf['total_sheets'], 199 + 240)
        # 局部召回：当前受影响的只有脏包；但问题张号按包内张号段给出
        _, rec = fg.recall(self.conn, [r['problem']['problem_id']])
        self.assertEqual([x['package_no'] for x in rec['current_packages']],
                         [dirty['package_no']])
        pc = rec['current_packages'][0]
        self.assertEqual(pc['problem_local_ranges'], [{'start': 1, 'end': 61}])
        self.assertEqual(pc['problem_origin_ranges'],
                         [{'print_id': p1, 'start': 200, 'end': 260}])
        self.assertEqual(rec['totals']['current_affected_sheets'], 61)

    def test_problem_voids_pending_shipment_and_releases(self):
        p1, p2, p3, a, b, c = self._base()
        _, s1 = fg.create_shipment(self.conn, {
            'op_key': 's-1', 'recipient': '客户甲',
            'package_ids': [a['package_id'], b['package_id']]})
        sid = s1['shipment']['shipment_id']
        # 先占包、后登记问题：命中待发单 -> 整单作废并释放整单所占包
        _, r = fg.add_problem(self.conn, {
            'op_key': 'q-1', 'print_id': p1, 'start': 10, 'end': 20})
        self.assertEqual([x['shipment_id'] for x in r['voided_shipments']], [sid])
        pkgs = {p['package_no']: p for p in
                fg.list_packages(self.conn)[1]['packages']}
        self.assertEqual(pkgs[a['package_no']]['state'], 'in_stock')
        self.assertIsNone(pkgs[a['package_no']]['shipment_id'])
        self.assertEqual(pkgs[b['package_no']]['state'], 'in_stock')  # 干净包也释放
        # 作废单不能确认发货
        with self.assertRaises(core.Conflict):
            fg.confirm_shipment(self.conn, sid, {'op_key': 'confirm-x'})
        # 释放出来的干净包可以重新占包
        _, s2 = fg.create_shipment(self.conn, {
            'op_key': 's-2', 'recipient': '客户丙',
            'package_ids': [b['package_id']]})

    def test_confirm_first_then_problem_must_show_in_recall(self):
        p1, p2, p3, a, b, c = self._base()
        _, s = fg.create_shipment(self.conn, {
            'op_key': 's-1', 'recipient': '客户甲',
            'package_ids': [a['package_id']]})
        sid = s['shipment']['shipment_id']
        fg.confirm_shipment(self.conn, sid, {'op_key': 's-1-c'})
        _, r = fg.add_problem(self.conn, {
            'op_key': 'q-1', 'print_id': p1, 'start': 1, 'end': 5})
        # 已确认发货保留：不作废
        self.assertEqual(r['voided_shipments'], [])
        _, view = fg.get_shipment(self.conn, sid)
        self.assertEqual(view['state'], 'shipped')
        _, rep = fg.recall(self.conn, [r['problem']['problem_id']])
        self.assertEqual(len(rep['shipments']), 1)
        sh = rep['shipments'][0]
        self.assertEqual(sh['recipient'], '客户甲')
        self.assertEqual(sh['affected_sheets'], 5)
        self.assertEqual(sh['packages'][0]['package_no'], a['package_no'])
        # 另一条待发单若含该包？已发货包不会被再次占用
        with self.assertRaises(core.Conflict):
            fg.create_shipment(self.conn, {
                'op_key': 's-2', 'recipient': '客户丁',
                'package_ids': [a['package_id']]})

    def test_problem_on_pending_after_confirm_race(self):
        p1, p2, p3, a, b, c = self._base()
        _, s = fg.create_shipment(self.conn, {
            'op_key': 's-1', 'recipient': '客户甲',
            'package_ids': [a['package_id']]})
        sid = s['shipment']['shipment_id']
        fg.confirm_shipment(self.conn, sid, {'op_key': 's-1-c'})
        # 再登记问题：单已确认 -> 必须出现在召回
        _, r = fg.add_problem(self.conn, {
            'op_key': 'q-1', 'print_id': p1, 'start': 300, 'end': 310})
        _, rep = fg.recall(self.conn, [r['problem']['problem_id']])
        self.assertEqual(rep['shipments'][0]['shipment_id'], sid)
        # 同时，该问题也让当前另一个干净包 c 整包扣住
        _, r2 = fg.add_problem(self.conn, {
            'op_key': 'q-2', 'print_id': p3, 'start': 90, 'end': 100})
        held = {x['package_no'] for x in r2['held_packages']}
        self.assertIn(c['package_no'], held)   # c 正是该回执的 1..100

    def test_overlapping_problems_count_once(self):
        p1, p2, p3, a, b, c = self._base()
        _, r1 = fg.add_problem(self.conn, {
            'op_key': 'q-1', 'print_id': p1, 'start': 200, 'end': 260})
        _, r2 = fg.add_problem(self.conn, {
            'op_key': 'q-2', 'print_id': p1, 'start': 230, 'end': 300})
        _, rep = fg.recall(self.conn, [r1['problem']['problem_id'],
                                        r2['problem']['problem_id']])
        cur = {x['package_no']: x for x in rep['current_packages']}
        self.assertEqual(cur[a['package_no']]['affected_sheets'], 101)  # 200..300
        self.assertEqual(cur[a['package_no']]['problem_local_ranges'],
                         [{'start': 200, 'end': 300}])
        self.assertEqual(rep['totals']['current_affected_sheets'], 101)
        # 同一问题号重复传入也只算一次
        _, rep2 = fg.recall(self.conn, [r1['problem']['problem_id'],
                                        r1['problem']['problem_id']])
        self.assertEqual(rep2['totals']['current_affected_sheets'], 61)

    def test_recall_unknown_problem_rejected(self):
        self._base()
        _, inv = fg.get_inventory(self.conn)
        self.assertEqual(inv['by_state']['in_stock']['packages'], 3)
        self.assertEqual(inv['held_in_stock'], {'packages': 0, 'sheets': 0})
        with self.assertRaises(core.NotFound):
            fg.recall(self.conn, [999])
        with self.assertRaises(ValueError):
            fg.recall(self.conn, [])


class TestAtomicityAndRestart(FGBase):
    def test_invalid_op_leaves_no_partial_state(self):
        pid = print_job(self.conn, self.wo, self.tid, 10)
        a = self.intake('i-1', pid, 100)['package']
        before = fg.list_packages(self.conn)[1]['packages']
        # 一个输出包合法、一个越界：整次重装回滚
        with self.assertRaises(ValueError):
            fg.repack(self.conn, {
                'op_key': 'r-1', 'package_ids': [a['package_id']],
                'outputs': [
                    {'segments': [{'package_id': a['package_id'],
                                   'start': 1, 'end': 50}]},
                    {'segments': [{'package_id': a['package_id'],
                                   'start': 51, 'end': 101}]}]})
        after = fg.list_packages(self.conn)[1]['packages']
        self.assertEqual(len(after), len(before))
        self.assertEqual(after[0]['state'], 'in_stock')
        self.assertEqual(after[0]['sheets'], 100)
        # 失败的占包同样不能留下 reserved 状态
        pid2 = print_job(self.conn, self.wo, self.tid, 10)
        b = self.intake('i-2', pid2, 10)['package']
        with self.assertRaises(core.NotFound):
            fg.create_shipment(self.conn, {
                'op_key': 's-x', 'recipient': '甲',
                'package_ids': [b['package_id'], 99999]})
        pk = {p['package_no']: p for p in
              fg.list_packages(self.conn)[1]['packages']}
        self.assertEqual(pk[b['package_no']]['state'], 'in_stock')
        self.assertIsNone(pk[b['package_no']]['shipment_id'])
        # 失败登记的问题也不落库
        n0 = len(fg.list_problems(self.conn)[1]['problems'])
        with self.assertRaises(ValueError):
            fg.add_problem(self.conn, {
                'op_key': 'q-x', 'print_id': pid, 'start': 1, 'end': 101})
        self.assertEqual(len(fg.list_problems(self.conn)[1]['problems']), n0)

    def test_restart_keeps_facts(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, 'fg.db')
        c = connect(path)
        c.isolation_level = None
        wo, tid = setup_shop(c)
        p1 = print_job(c, wo, tid, 10)
        a = fg.register_intake(c, {
            'op_key': 'i-1', 'print_id': p1, 'counted_sheets': 100})[1]['package']
        fg.repack(c, {
            'op_key': 'r-1', 'package_ids': [a['package_id']],
            'outputs': [
                {'segments': [{'package_id': a['package_id'],
                               'start': 1, 'end': 50}]},
                {'segments': [{'package_id': a['package_id'],
                               'start': 51, 'end': 100}]}]})
        fg.add_problem(c, {'op_key': 'q-1', 'print_id': p1,
                           'start': 60, 'end': 70})
        c.close()
        c = connect(path)
        c.isolation_level = None
        pkgs = fg.list_packages(c)[1]['packages']
        self.assertEqual(len(pkgs), 3)
        self.assertEqual(pkgs[0]['state'], 'repacked')
        held = [p for p in pkgs if p['current'] and p['held']]
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]['affected_sheets'], 11)
        # 办理号重放取原结果
        again = fg.register_intake(c, {
            'op_key': 'i-1', 'print_id': p1, 'counted_sheets': 100})
        self.assertEqual(again[1]['package']['package_no'], a['package_no'])
        c.close()


class TestLargeSheetCounts(FGBase):
    def test_hundreds_of_thousands_use_segments(self):
        pid = print_job(self.conn, self.wo, self.tid, 10)
        a = self.intake('i-1', pid, 300000)['package']
        _, r = fg.add_problem(self.conn, {
            'op_key': 'q-1', 'print_id': pid, 'start': 100000, 'end': 100500})
        self.assertEqual(r['held_packages'][0]['affected_sheets'], 501)
        _, rr = fg.repack(self.conn, {
            'op_key': 'r-1', 'package_ids': [a['package_id']],
            'outputs': [
                {'segments': [{'package_id': a['package_id'],
                               'start': 1, 'end': 99999}]},
                {'segments': [{'package_id': a['package_id'],
                               'start': 100000, 'end': 100500}]},
                {'segments': [{'package_id': a['package_id'],
                               'start': 100501, 'end': 300000}]}]})
        clean1, dirty, clean2 = rr['new_packages']
        self.assertEqual(clean1['sheets'], 99999)
        self.assertEqual(clean2['sheets'], 199500)
        self.assertEqual(len(dirty['segments']), 1)   # 只按段，不逐张
        self.assertTrue(dirty['held'])
        _, rep = fg.recall(self.conn, [r['problem']['problem_id']])
        self.assertEqual(rep['current_packages'][0]['problem_local_ranges'],
                         [{'start': 1, 'end': 501}])


if __name__ == '__main__':
    unittest.main()
