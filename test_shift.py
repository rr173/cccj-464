# -*- coding: utf-8 -*-
"""班次排产与报工单元测试（直接调核心层 + 一个进程内 HTTP 测试）。

覆盖：
- 开班登记校验、办理号幂等/改内容拒绝、印机/批次上限与唯一性；
- 整数格区间语义（含开始格不含结束格）、有向洗车工时、同色不洗、
  恰好到期算按时、洗车组全局争用串行、印机同一时间一项活、停用避让；
- 字典序优先级选批（优先级降序、同优先级登记先后）与两份安排比较；
- 时钟闸门、错过开始格不能补报、同格多项不冲突报工；
- 洗车/开机报工幂等、重复报工拒绝、开机走原配方/锁料/委印闸口、
  成功才记印刷实绩并回链 prints；
- 受管印机原开机入口被守卫拒绝、未受管印机原样放行；
- 取消未开机批次、已报洗车对应批次取消后色组效果保留并惠及同色后批；
- 补登停用不得与已报工占用重叠、只能登记未来停用；
- 委印份额经班次报工同事务扣减；重启后状态与办理号仍在；
- HTTP 路由/状态码/JSON 接线。
"""
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from spotink import core, shift
from spotink.comm import factory as cf
from spotink.comm.crypto import KeyBook
from spotink.server import make_handler
from spotink.store import _NODE_CTX, connect

BOX = ([70.0, 20.0, 5.0], [80.0, 30.0, 15.0])
INK_NAMES = ['白墨', '品红墨', '黄墨']

WASH_MATRIX = [
    {'from_color': 'K', 'to_color': 'R', 'slots': 2},
    {'from_color': 'R', 'to_color': 'K', 'slots': 2},
    {'from_color': 'K', 'to_color': 'B', 'slots': 3},
    {'from_color': 'B', 'to_color': 'K', 'slots': 3},
    {'from_color': 'R', 'to_color': 'B', 'slots': 2},
    {'from_color': 'B', 'to_color': 'R', 'slots': 2},
]


def build_net(conn, press, tag):
    _, net = core.create_net(conn, {
        'name': 'net-' + tag, 'paper': '铜版纸157g', 'press': press,
        'inks': INK_NAMES})
    nid = net['id']
    core.add_points(conn, nid, {'points': [
        {'weights': [1, 0, 0], 'lab': [95, 0, 2], 'err': 0.2},
        {'weights': [0, 1, 0], 'lab': [48, 62, 6], 'err': 0.4},
        {'weights': [0, 0, 1], 'lab': [88, -6, 92], 'err': 0.4},
        {'weights': [0.5, 0.5, 0], 'lab': [70, 33, 4], 'err': 0.4},
        {'weights': [0.5, 0, 0.5], 'lab': [91, -3, 47], 'err': 0.4},
        {'weights': [0, 0.5, 0.5], 'lab': [66, 29, 50], 'err': 0.4},
    ]})
    p = [x['id'] for x in core.get_net(conn, nid)[1]['points']]
    core.add_triangles(conn, nid, {'triangles': [[p[0], p[3], p[4]]]})
    core.add_supply(conn, {'batches': [
        {'ink': k, 'qty': 9999} for k in INK_NAMES]})
    return nid


class ShiftBase(unittest.TestCase):
    def setUp(self):
        self.conn = connect(':memory:')
        self.conn.isolation_level = None
        self._opseq = 0

    def op(self, prefix='op'):
        self._opseq += 1
        return '%s-%d' % (prefix, self._opseq)

    def shop(self, press='P1', n=1, tag=None, sign=True):
        """在指定印机（=控制网 press）上建一张含 n 个可签目标的工单。"""
        tag = tag or press
        build_net(self.conn, press, tag)
        _, wo = core.create_work_order(self.conn, {
            'name': 'WO-' + tag, 'net_id': core.one(
                self.conn, "SELECT id FROM nets WHERE press=?", (press,))['id'],
            'targets': [
                {'name': '%s-专色%d' % (tag, i),
                 'box_lo': BOX[0], 'box_hi': BOX[1], 'qty': 100}
                for i in range(n)]})
        wid, tids = wo['work_order_id'], wo['target_ids']
        if sign:
            core.sign_work_order(self.conn, wid, {})
        return wid, tids

    def open_shift(self, presses=('P1', 'P2'), washes=None, slots=24,
                   downtimes=None, op=None, initial=None):
        body = {
            'op_key': op or self.op('open'), 'slots': slots,
            'presses': [{'press': c, 'name': c,
                         'initial_color': (initial or {}).get(c, 'K')}
                        for c in presses],
            'wash_times': WASH_MATRIX if washes is None else washes}
        if downtimes:
            body['downtimes'] = downtimes
        st, view = shift.open_shift(self.conn, body)
        self.assertEqual(st, 201)
        return view

    def register(self, tid, color='R', duration=2, earliest=0, deadline=24,
                 priority=0, qty=5, op=None, **extra):
        body = {'op_key': op or self.op('b'), 'target_id': tid, 'qty': qty,
                'color': color, 'duration': duration, 'earliest': earliest,
                'deadline': deadline, 'priority': priority}
        body.update(extra)
        st, r = shift.register_batch(self.conn, body)
        self.assertEqual(st, 201)
        return r['batch_id'], r

    def view(self):
        return shift.get_shift(self.conn)[1]

    def item(self, bid, kind, status='planned'):
        for it in self.view()['items']:
            if it['batch_id'] == bid and it['kind'] == kind \
                    and (status is None or it['status'] == status):
                return it
        raise AssertionError('找不到 %s B%s (%s)' % (kind, bid, status))

    def advance_to(self, slot):
        st, r = shift.advance_clock(self.conn, {
            'op_key': self.op('clk'), 'slot': slot})
        self.assertEqual(st, 200)
        return r['clock']

    def report(self, bid, kind, op=None, start=None, **extra):
        it = self.item(bid, kind)
        self.advance_to(it['start'])
        body = {'op_key': op or self.op('rep'), 'batch_id': bid, 'kind': kind}
        if start is not None:
            body['start'] = start
        elif 'start' not in extra:
            body['start'] = it['start']
        body.update(extra)
        st, r = shift.report_work(self.conn, body)
        return st, r, it

    def assert_no_overlap(self, items):
        """同一资源（印机 / 洗车组）区间互不重叠（半开）。"""
        for key in ('press_code',):
            by = {}
            for it in items:
                by.setdefault(it[key], []).append((it['start'], it['end'], it['kind']))
            for code, ivs in by.items():
                ivs.sort()
                for i in range(1, len(ivs)):
                    self.assertLessEqual(ivs[i - 1][1], ivs[i][0],
                                         '印机 %s 区间重叠: %s vs %s' % (code, ivs[i-1], ivs[i]))
        washes = sorted((it['start'], it['end']) for it in items if it['kind'] == 'wash')
        for i in range(1, len(washes)):
            self.assertLessEqual(washes[i - 1][1], washes[i][0],
                                 '洗车组区间重叠: %s' % washes)


class TestOpenAndRegister(ShiftBase):
    def test_open_get_replay_and_mismatch(self):
        body = {'op_key': 'open-1', 'presses': [
            {'press': 'P1', 'initial_color': 'K'}], 'wash_times': WASH_MATRIX}
        st, v = shift.open_shift(self.conn, body)
        self.assertEqual(st, 201)
        self.assertEqual(v['shift']['clock'], 0)
        self.assertEqual([p['code'] for p in v['presses']], ['P1'])
        # 同号同内容重放取原结果
        st2, v2 = shift.open_shift(self.conn, dict(body))
        self.assertEqual(st2, 201)
        self.assertEqual(v2, v)
        # 同号改内容拒绝
        with self.assertRaises(core.Conflict):
            shift.open_shift(self.conn, dict(body, slots=12))
        # 已开班后换号再开拒绝
        with self.assertRaises(core.Conflict):
            shift.open_shift(self.conn, {'op_key': 'open-2', 'presses': [
                {'press': 'P2', 'initial_color': 'K'}]})

    def test_open_validation(self):
        with self.assertRaises(ValueError):
            shift.open_shift(self.conn, {'presses': [
                {'press': 'P1', 'initial_color': 'K'}]})  # 无 op_key
        with self.assertRaises(ValueError):
            shift.open_shift(self.conn, {'op_key': 'o', 'slots': 0, 'presses': [
                {'press': 'P1', 'initial_color': 'K'}]})
        with self.assertRaises(ValueError):
            shift.open_shift(self.conn, {'op_key': 'o', 'presses': []})
        with self.assertRaises(ValueError):
            shift.open_shift(self.conn, {'op_key': 'o', 'presses': [
                {'press': c, 'initial_color': 'K'} for c in ('P1', 'P2', 'P3', 'P4')]})
        with self.assertRaises(ValueError):
            shift.open_shift(self.conn, {'op_key': 'o', 'presses': [
                {'press': 'P1', 'initial_color': 'K'},
                {'press': 'P1', 'initial_color': 'K'}]})
        with self.assertRaises(ValueError):
            shift.open_shift(self.conn, {'op_key': 'o', 'presses': [
                {'press': 'P1', 'initial_color': ''}]})
        with self.assertRaises(ValueError):
            shift.open_shift(self.conn, {'op_key': 'o', 'presses': [
                {'press': 'P1', 'initial_color': 'K'}],
                'wash_times': [{'from_color': 'R', 'to_color': 'R', 'slots': 2}]})
        with self.assertRaises(core.NotFound):
            shift.open_shift(self.conn, {'op_key': 'o', 'presses': [
                {'press': 'P1', 'initial_color': 'K'}],
                'wash_times': [{'press': 'PX', 'from_color': 'K', 'to_color': 'R', 'slots': 2}]})

    def test_batch_registration_rules(self):
        _, t1 = self.shop('P1')
        _, t9 = self.shop('P9')  # 控制网指定 P9，但班次只登记 P1/P2
        _, t2 = self.shop('P2')
        self.open_shift()
        # 印机取控制网已指定印机；P9 未登记为受管印机 -> 冲突
        with self.assertRaises(core.Conflict):
            self.register(t9[0])
        bid, _ = self.register(t1[0], color='R', duration=2, earliest=1, deadline=10, priority=3)
        # 同一目标本班只能一批
        with self.assertRaises(core.Conflict):
            self.register(t1[0])
        # 用量超过未印余量
        with self.assertRaises(ValueError):
            self.register(t2[0], qty=999)
        # 非法时间/优先级
        with self.assertRaises(ValueError):
            self.register(t2[0], duration=0, op='bad-dur')
        with self.assertRaises(ValueError):
            self.register(t2[0], earliest=10, deadline=2, op='bad-win')
        with self.assertRaises(ValueError):
            self.register(t2[0], priority='高', op='bad-prio')
        with self.assertRaises(ValueError):
            self.register(t2[0], qty=-1, op='bad-qty')
        # 批次视图字段与排序
        bv = next(b for b in self.view()['batches'] if b['id'] == bid)
        self.assertEqual(bv['press'], 'P1')
        self.assertEqual(bv['rank'], 1)
        self.assertEqual(bv['priority'], 3)

    def test_eight_batch_cap_and_target_must_be_unfinished(self):
        _, tids = self.shop('P1', n=9)
        self.open_shift(presses=('P1',))
        for i in range(8):
            self.register(tids[i], op='b%d' % i)
        with self.assertRaises(core.Conflict):
            self.register(tids[8], op='b9')
        # 已印完的目标不能登记
        _, tdone = self.shop('P2')
        core.print_target(self.conn, self.conn.execute(
            "SELECT wo_id FROM targets WHERE id=?", (tdone[0],)).fetchone()['wo_id'],
            {'target_id': tdone[0], 'qty': 100})
        with self.assertRaises(core.Conflict):
            self.register(tdone[0], op='bdone')


class TestSchedulerRules(ShiftBase):
    def test_same_color_prints_directly_and_half_open(self):
        _, t = self.shop('P1')
        self.open_shift(presses=('P1',))
        bid, _ = self.register(t[0], color='K', duration=3, earliest=0, deadline=5)
        v = self.view()
        self.assertIsNone(next((i for i in v['items'] if i['key'] == 'wash:%d' % bid), None))
        p = self.item(bid, 'print')
        self.assertEqual((p['start'], p['end']), (0, 3))
        self.assertTrue(p['on_time'])

    def test_directed_wash_and_deadline_boundary(self):
        _, t = self.shop('P1')
        self.open_shift(presses=('P1',))
        # 恰好到期（end == deadline）算按时
        bid, _ = self.register(t[0], color='R', duration=3, earliest=0, deadline=5)
        w = self.item(bid, 'wash')
        p = self.item(bid, 'print')
        self.assertEqual((w['start'], w['end'], w['color_from'], w['color_to']),
                         (0, 2, 'K', 'R'))
        self.assertEqual((p['start'], p['end']), (2, 5))
        self.assertTrue(p['on_time'])
        # 截止早于完工 -> 无法排入
        _, t2 = self.shop('P1', tag='P1b')
        bid2, _ = self.register(t2[0], color='R', duration=3, earliest=0, deadline=4,
                                op='b-tight')
        v = self.view()
        self.assertIn(bid2, [u['batch_id'] for u in v['unplaced']])
        bv2 = next(b for b in v['batches'] if b['id'] == bid2)
        self.assertIsNone(bv2['planned_print'])

    def test_crew_contention_serializes_two_presses(self):
        _, t1 = self.shop('P1')
        _, t2 = self.shop('P2')
        self.open_shift()
        b1, _ = self.register(t1[0], color='R', duration=3, deadline=20, priority=5, op='a')
        b2, _ = self.register(t2[0], color='R', duration=2, deadline=20, priority=5, op='b')
        v = self.view()
        washes = sorted((i['start'], i['end'], i['press_code'])
                        for i in v['items'] if i['kind'] == 'wash')
        # 唯一洗车组：两笔 K->R(2) 串行 [0,2)、[2,4)，分属 P1/P2
        self.assertEqual([(s, e) for s, e, _ in washes], [(0, 2), (2, 4)])
        self.assertEqual({c for _, _, c in washes}, {'P1', 'P2'})
        self.assert_no_overlap(v['items'])
        # 各机印刷紧跟自己的洗车且不与本机其它活重叠
        p1 = self.item(b1, 'print')
        p2 = self.item(b2, 'print')
        self.assertEqual((p1['start'], p1['end']), (2, 5))
        self.assertEqual((p2['start'], p2['end']), (4, 6))

    def test_downtime_is_avoided_by_planned_actions(self):
        _, t = self.shop('P1')
        self.open_shift(presses=('P1',), downtimes=[
            {'press': 'P1', 'start': 1, 'end': 2, 'note': '换版'}])
        bid, _ = self.register(t[0], color='R', duration=1, earliest=0, deadline=12)
        w = self.item(bid, 'wash')  # K->R 2 格，不能压 [1,2)
        self.assertEqual((w['start'], w['end']), (2, 4))
        p = self.item(bid, 'print')
        self.assertEqual(p['start'], 4)
        self.assert_no_overlap(self.view()['items'] + [
            {'kind': 'downtime', 'press_code': 'P1', 'start': 1, 'end': 2}])

    def test_priority_lex_selection_drops_lowest(self):
        _, t1 = self.shop('P1', n=3)
        self.open_shift(presses=('P1',))
        # 登记顺序 B1/B2/B3；优先级使排名为 B2(9) > B3(5) > B1(1)
        b1, _ = self.register(t1[0], color='R', duration=3, deadline=10, priority=1, op='x1')
        b2, _ = self.register(t1[1], color='B', duration=3, deadline=10, priority=9, op='x2')
        b3, _ = self.register(t1[2], color='K', duration=3, deadline=10, priority=5, op='x3')
        v = self.view()
        # 三个批次最少也要 9 印刷 + 至少 5 洗车 > 10；最高优先级两批可排
        self.assertEqual(set(v['placed_batch_ids']), {b2, b3})
        self.assertEqual([u['batch_id'] for u in v['unplaced']], [b1])
        # 纯比较函数：第一项差异在排名最前的未保住批次
        verdict, diff = shift.compare_inclusion(v['ranking'], [b2, b1], [b2, b3])
        self.assertEqual((verdict, diff), (-1, b3))
        verdict, diff = shift.compare_inclusion(v['ranking'], [b2, b3], [b2, b3])
        self.assertEqual((verdict, diff), (0, None))
        # HTTP 工具函数
        st, cmp = shift.compare_arrangements(self.conn, {
            'op_key': self.op('cmp'),
            'plan_a': [b2, b1], 'plan_b': [b2, b3]})
        self.assertEqual(st, 200)
        self.assertEqual(cmp['verdict'], -1)

    def test_cannot_register_wash_time_missing(self):
        _, t = self.shop('P1')
        self.open_shift(presses=('P1',), washes=[
            {'from_color': 'K', 'to_color': 'R', 'slots': 2}])
        bid, _ = self.register(t[0], color='B', duration=1, deadline=24)
        v = self.view()
        self.assertIn(bid, [u['batch_id'] for u in v['unplaced']])
        self.assertIn('有向洗车工时', v['unplaced'][0]['reason'])


class TestReporting(ShiftBase):
    def _one_batch(self, color='R', duration=2, deadline=20, press='P1', n=1):
        wid, tids = self.shop(press, n=n)
        self.open_shift(presses=(press,))
        bid, _ = self.register(tids[0], color=color, duration=duration, deadline=deadline)
        return wid, tids[0], bid

    def test_wash_and_print_reports_facts_and_idempotency(self):
        wid, tid, bid = self._one_batch()
        st, r, witem = self.report(bid, 'wash', op='wash-1')
        self.assertEqual(st, 201)
        self.assertEqual(r['report']['start'], 0)
        self.assertEqual(r['report']['end'], 2)
        self.assertEqual(r['report']['color_to'], 'R')
        # 洗车后现场色组 = 洗成色组（即使尚未开机）
        self.assertEqual(self.view()['presses'][0]['current_color'], 'R')
        # 同办理号重送取同一结果
        st2, r2 = shift.report_work(self.conn, {
            'op_key': 'wash-1', 'batch_id': bid, 'kind': 'wash', 'start': 0})
        self.assertEqual(st2, 201)
        self.assertEqual(r2['report']['report_id'], r['report']['report_id'])
        # 同号改内容拒绝
        with self.assertRaises(core.Conflict):
            shift.report_work(self.conn, {
                'op_key': 'wash-1', 'batch_id': bid, 'kind': 'wash', 'start': 1})
        # 换办理号重复报同一洗车拒绝（重复事实检查先于班表定位）
        with self.assertRaises(core.Conflict):
            shift.report_work(self.conn, {
                'op_key': 'wash-dup', 'batch_id': bid, 'kind': 'wash', 'start': 0})
        # 开机报工：走原开机闸口，写 prints + 墨耗 + 班次实绩回链
        st, r, pitem = self.report(bid, 'print', op='print-1')
        self.assertEqual(st, 200)
        pid = r['report']['print_id']
        self.assertIsNotNone(pid)
        pr = self.conn.execute("SELECT * FROM prints WHERE id=?", (pid,)).fetchone()
        self.assertAlmostEqual(pr['qty'], 5.0)
        self.assertTrue(json.loads(pr['ink_used']))
        rep = self.conn.execute(
            "SELECT * FROM shift_reports WHERE batch_id=? AND kind='print'", (bid,)).fetchone()
        self.assertEqual(rep['print_id'], pid)
        self.assertEqual(self.conn.execute(
            "SELECT state FROM shift_batches WHERE id=?", (bid,)).fetchone()['state'],
            'printed')
        wo = core.get_work_order(self.conn, wid)[1]
        self.assertAlmostEqual(wo['targets'][0]['printed_qty'], 5.0)
        # 重送开机取原回执
        st3, r3 = shift.report_work(self.conn, {
            'op_key': 'print-1', 'batch_id': bid, 'kind': 'print',
            'start': pitem['start']})
        self.assertEqual(r3['report']['print_id'], pid)
        # 报告清单
        reps = shift.list_reports(self.conn)[1]['reports']
        self.assertEqual({(x['kind'], x['batch_id']) for x in reps},
                         {('wash', bid), ('print', bid)})

    def test_clock_gate_and_missed_start(self):
        _, tid = self.shop('P1')
        # 开班带 [1,2) 停用，把 K->R(2) 洗车推到 [2,4)
        self.open_shift(presses=('P1',), downtimes=[
            {'press': 'P1', 'start': 1, 'end': 2}])
        bid, _ = self.register(tid[0], color='R', duration=1, deadline=20)
        w = self.item(bid, 'wash')
        self.assertEqual(w['start'], 2)
        # 时钟还在 0：不能报开始格 2 的动作
        with self.assertRaises(core.Conflict):
            shift.report_work(self.conn, {
                'op_key': self.op('rw'), 'batch_id': bid, 'kind': 'wash',
                'start': 2})
        # 推进到开始格后可报
        self.advance_to(2)
        st, r = shift.report_work(self.conn, {
            'op_key': 'rw-ok', 'batch_id': bid, 'kind': 'wash', 'start': 2})
        self.assertEqual(st, 201)
        # 陈旧开始格（照旧班表）在班表更新后被拒
        with self.assertRaises(core.Conflict):
            shift.report_work(self.conn, {
                'op_key': self.op('rw-stale'), 'batch_id': bid, 'kind': 'wash',
                'start': 0})

    def test_print_without_recipe_fails_and_leaves_no_fact(self):
        wid, tids = self.shop('P1', sign=False)  # 建了目标但不签配方
        self.open_shift(presses=('P1',))
        bid, _ = self.register(tids[0], color='K', duration=1, deadline=20, qty=2)
        # 同色无洗车；时钟 0 直接报开机 -> 配方闸口失败
        with self.assertRaises(core.Conflict):
            self.report(bid, 'print', op='p-no-recipe')
        self.assertIsNone(self.conn.execute(
            "SELECT id FROM shift_reports WHERE batch_id=? AND kind='print'",
            (bid,)).fetchone())
        self.assertEqual(self.view()['batches'][0]['state'], 'registered')
        # 补签后同一批次可按班表开机
        core.sign_work_order(self.conn, wid, {})
        st, r, _ = self.report(bid, 'print', op='p-after-sign')
        self.assertEqual(st, 200)
        self.assertIsNotNone(r['report']['print_id'])

    def test_same_slot_multiple_nonconflicting_prints(self):
        _, t1 = self.shop('P1')
        _, t2 = self.shop('P2')
        self.open_shift()  # 两机初始 K
        b1, _ = self.register(t1[0], color='K', duration=1, deadline=10, op='k1')
        b2, _ = self.register(t2[0], color='K', duration=1, deadline=10, op='k2')
        # 时钟保持 0，同一格办理两机互不冲突的开机
        st1, r1, _ = self.report(b1, 'print', op='p-slot-1')
        st2, r2, _ = self.report(b2, 'print', op='p-slot-2')
        self.assertEqual(st1, 200)
        self.assertEqual(st2, 200)
        self.assertNotEqual(r1['report']['print_id'], r2['report']['print_id'])

    def test_legacy_print_blocked_for_managed_press_but_other_press_free(self):
        _, t1 = self.shop('P1')
        _, t3 = self.shop('P3')  # P3 不在班次登记中
        self.open_shift(presses=('P1', 'P2'))
        self.register(t1[0], color='K', duration=1, deadline=20)
        wid1 = self.conn.execute(
            "SELECT wo_id FROM targets WHERE id=?", (t1[0],)).fetchone()['wo_id']
        wid3 = self.conn.execute(
            "SELECT wo_id FROM targets WHERE id=?", (t3[0],)).fetchone()['wo_id']
        # 受管印机 P1 的原入口被守卫拒绝
        with self.assertRaises(core.Conflict):
            core.print_target(self.conn, wid1, {'target_id': t1[0], 'qty': 1})
        # 未受管印机 P3 继续按原方式开机
        st = core.print_target(self.conn, wid3, {'target_id': t3[0], 'qty': 1})
        self.assertIn('print_id', st[1])


class TestCancelAndDowntime(ShiftBase):
    def test_cancel_unstarted_batch(self):
        _, t = self.shop('P1')
        self.open_shift(presses=('P1',))
        bid, _ = self.register(t[0], color='R', duration=2, deadline=20)
        st, r = shift.cancel_batch(self.conn, bid, {'op_key': 'cancel-1'})
        self.assertEqual(st, 200)
        self.assertEqual(r['state'], 'cancelled')
        v = self.view()
        self.assertFalse(any(i['batch_id'] == bid and i['status'] == 'planned'
                            for i in v['items']))
        # 重放
        st2, r2 = shift.cancel_batch(self.conn, bid, {'op_key': 'cancel-1'})
        self.assertEqual(r2['batch_id'], bid)
        # 再取消拒绝
        with self.assertRaises(core.Conflict):
            shift.cancel_batch(self.conn, bid, {'op_key': 'cancel-2'})

    def test_cancel_after_reported_wash_keeps_color_and_benefits_same_color_batch(self):
        _, ta = self.shop('P1', n=2)
        self.open_shift(presses=('P1',), washes=[
            {'from_color': 'K', 'to_color': 'B', 'slots': 3}])
        # 优先级使带洗车的是后登记的高优先级批次 c2（与演示剧情同构）
        c1, _ = self.register(ta[0], color='B', duration=2, deadline=20,
                              priority=1, op='c1')
        c2, _ = self.register(ta[1], color='B', duration=2, deadline=20,
                              priority=2, op='c2')
        v = self.view()
        wash_bid = next(i['batch_id'] for i in v['items'] if i['kind'] == 'wash')
        self.assertEqual(wash_bid, c2)
        # 报洗车（开始格 0）
        st, r, witem = self.report(wash_bid, 'wash', op='wash-c2')
        self.assertEqual(r['report']['end'], 3)
        # 洗车期间/之后取消原定批次（尚未开机）——允许
        st, cr = shift.cancel_batch(self.conn, wash_bid, {'op_key': 'cancel-c2'})
        self.assertEqual(cr['state'], 'cancelled')
        v = self.view()
        # 已报洗车作为实绩保留，印机处于洗成的 B 色组
        self.assertEqual(v['presses'][0]['current_color'], 'B')
        actual_wash = [i for i in v['items']
                       if i['key'] == 'wash:%d' % wash_bid][0]
        self.assertEqual(actual_wash['status'], 'reported')
        self.assertEqual(actual_wash['end'], 3)
        # 后来的同色组批次 c1 无需洗车，印刷按更新后的班表开机成功
        self.assertIsNone(next((i for i in v['items']
                                if i['key'] == 'wash:%d' % c1 and i['status'] == 'planned'), None))
        p = self.item(c1, 'print')
        self.assertEqual(p['start'], 3)  # 紧接已报洗车 [0,3)
        st, r, _ = self.report(c1, 'print', op='print-c1')
        self.assertEqual(st, 200)
        self.assertIsNotNone(r['report']['print_id'])
        # 被取消批次没有任何印刷事实
        self.assertIsNone(self.conn.execute(
            "SELECT id FROM shift_reports WHERE batch_id=? AND kind='print'",
            (wash_bid,)).fetchone())

    def test_cancel_after_print_rejected(self):
        _, t = self.shop('P1')
        self.open_shift(presses=('P1',))
        bid, _ = self.register(t[0], color='K', duration=1, deadline=10)
        self.report(bid, 'print', op='p-done')
        with self.assertRaises(core.Conflict):
            shift.cancel_batch(self.conn, bid, {'op_key': 'cancel-done'})

    def test_downtime_guard_against_reported_actuals_and_past(self):
        _, t = self.shop('P1')
        self.open_shift(presses=('P1',))
        bid, _ = self.register(t[0], color='R', duration=1, deadline=20)
        self.report(bid, 'wash', op='w-dt')  # [0,2) 已报实际占用
        # 与已报占用重叠的停用拒绝
        with self.assertRaises(core.Conflict):
            shift.add_downtime(self.conn, {
                'op_key': self.op('dt'), 'press': 'P1', 'start': 1, 'end': 3})
        with self.assertRaises(core.Conflict):
            shift.add_downtime(self.conn, {
                'op_key': self.op('dt'), 'press': 'P1', 'start': 0, 'end': 1})
        # 相邻不重叠（[2,4) 接 [0,2)）允许
        st, d = shift.add_downtime(self.conn, {
            'op_key': 'dt-adj', 'press': 'P1', 'start': 2, 'end': 4})
        self.assertEqual(st, 201)
        # 时钟推进后补登过去停用拒绝
        self.advance_to(6)
        with self.assertRaises(core.Conflict):
            shift.add_downtime(self.conn, {
                'op_key': self.op('dt'), 'press': 'P1', 'start': 3, 'end': 5})
        # 同号幂等
        st2, d2 = shift.add_downtime(self.conn, {
            'op_key': 'dt-adj', 'press': 'P1', 'start': 2, 'end': 4})
        self.assertEqual(d2['downtime_id'], d['downtime_id'])


class TestCommissionThroughShift(ShiftBase):
    def setUp(self):
        _NODE_CTX.clear()
        super().setUp()
        self.book = KeyBook({'f1': 'k-f1'}, 'f1')
        cf.init_node(self.conn, self.book)
        _, tids = self.shop('P1')
        self.tid = tids[0]
        self.open_shift(presses=('P1',))
        self.conn.execute(
            "INSERT INTO comm_orders(order_id,box_lo,box_hi,total_grams,created)"
            " VALUES(1,?,?,1000,?)",
            (json.dumps(BOX[0]), json.dumps(BOX[1]), shift._now()))
        self.conn.execute(
            "INSERT INTO comm_grants(order_id,cred_id,kind,from_node,grams,"
            "used_grams,sent_grams,basis,envelope,received)"
            " VALUES(1,'cred-1','allocation','hq',500,0,0,NULL,'{}',?)",
            (shift._now(),))
        cf.bind_target(self.conn, {'op_key': 'bind-1', 'order_id': 1,
                                   'target_id': self.tid})

    def tearDown(self):
        _NODE_CTX.clear()
        super().tearDown()

    def test_shift_print_deducts_commission_share(self):
        bid, _ = self.register(self.tid, color='K', duration=1, deadline=20,
                               qty=0.2)  # -> grams 自动 200
        st, r, _ = self.report(bid, 'print', op='shift-comm-print')
        self.assertEqual(st, 200)
        self.assertEqual(r['print']['commission']['grams'], 200)
        g = self.conn.execute("SELECT used_grams FROM comm_grants WHERE cred_id='cred-1'").fetchone()
        self.assertEqual(g['used_grams'], 200)
        cp = self.conn.execute("SELECT * FROM comm_prints WHERE op_key='shift-comm-print'").fetchone()
        self.assertIsNotNone(cp)
        self.assertEqual(cp['grams'], 200)
        # 本地印刷实绩与班次回执一致
        self.assertEqual(r['report']['print_id'], cp['print_id'])

    def test_insufficient_share_blocks_shift_print(self):
        # 份额只有 100g，批次要 200g
        self.conn.execute("UPDATE comm_grants SET grams=100 WHERE cred_id='cred-1'")
        bid, _ = self.register(self.tid, color='K', duration=1, deadline=20, qty=0.2,
                               op='b-short')
        with self.assertRaises(core.Conflict):
            self.report(bid, 'print', op='shift-short')
        self.assertIsNone(self.conn.execute(
            "SELECT id FROM shift_reports WHERE batch_id=? AND kind='print'",
            (bid,)).fetchone())
        g = self.conn.execute("SELECT used_grams FROM comm_grants WHERE cred_id='cred-1'").fetchone()
        self.assertEqual(g['used_grams'], 0)


class TestRestartPersistence(unittest.TestCase):
    def test_restart_continues_schedule_and_idempotency(self):
        workdir = tempfile.mkdtemp(prefix='shift-test-')
        db = os.path.join(workdir, 'shift.db')
        conn = connect(db)
        conn.isolation_level = None
        _, tids = _shop_file(conn)
        shift.open_shift(conn, {'op_key': 'open', 'presses': [
            {'press': 'P1', 'initial_color': 'K'}], 'wash_times': WASH_MATRIX})
        _, breg = shift.register_batch(conn, {'op_key': 'b1', 'target_id': tids[0],
            'qty': 3, 'color': 'R', 'duration': 2, 'earliest': 0, 'deadline': 20,
            'priority': 1})
        bid = breg['batch_id']
        shift.advance_clock(conn, {'op_key': 'clk0', 'slot': 0})
        st, r = shift.report_work(conn, {'op_key': 'wash-1', 'batch_id': bid,
                                         'kind': 'wash', 'start': 0})
        self.assertEqual(st, 201)
        conn.close()

        # 重启：新连接打开同一库，事实/班表/办理号都在
        conn2 = connect(db)
        conn2.isolation_level = None
        v = shift.get_shift(conn2)[1]
        self.assertEqual(v['shift']['clock'], 0)
        self.assertEqual(v['presses'][0]['current_color'], 'R')
        self.assertEqual(v['summary']['reported_ops'], 1)
        # 旧办理号重放仍取原结果
        st2, r2 = shift.report_work(conn2, {'op_key': 'wash-1', 'batch_id': bid,
                                            'kind': 'wash', 'start': 0})
        self.assertEqual(r2['report']['report_id'], r['report']['report_id'])
        # 按当前班表继续开机（洗车 [0,2)，印刷 [2,4)）
        p = next(i for i in shift.get_shift(conn2)[1]['items']
                 if i['key'] == 'print:%d' % bid and i['status'] == 'planned')
        self.assertEqual((p['start'], p['end']), (2, 4))
        shift.advance_clock(conn2, {'op_key': 'clk2', 'slot': 2})
        st3, r3 = shift.report_work(conn2, {'op_key': 'print-1', 'batch_id': bid,
                                           'kind': 'print', 'start': 2})
        self.assertEqual(st3, 200)
        self.assertIsNotNone(r3['report']['print_id'])
        conn2.close()


def _shop_file(conn):
    build_net(conn, 'P1', 'file')
    _, wo = core.create_work_order(conn, {'name': 'WO-file', 'net_id': core.one(
        conn, "SELECT id FROM nets WHERE press='P1'")['id'], 'targets': [
        {'name': 'file-色', 'box_lo': BOX[0], 'box_hi': BOX[1], 'qty': 100}]})
    core.sign_work_order(conn, wo['work_order_id'], {})
    return wo['work_order_id'], wo['target_ids']


class TestHTTPLayer(unittest.TestCase):
    def setUp(self):
        self.workdir = tempfile.mkdtemp(prefix='shift-http-')
        self.db = os.path.join(self.workdir, 'http.db')
        self.conn = connect(self.db)
        self.httpd = ThreadingHTTPServer(
            ('127.0.0.1', 0), make_handler(self.conn, 'factory'))
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = 'http://127.0.0.1:%d' % self.port

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        self.conn.close()

    def call(self, method, path, body=None, expect=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                st, obj = resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            st, obj = e.code, json.loads(e.read().decode())
        if expect is not None:
            self.assertEqual(st, expect, '%s %s -> %d: %s' % (method, path, st, obj))
        return st, obj

    def test_http_story_routes_idempotency_and_guard(self):
        # 未开班查班表 -> 404
        self.call('GET', '/shift', expect=404)
        # 搭车间（直接走原 HTTP 接口建网/供料/工单/签出）
        _, net = self.call('POST', '/nets', {
            'name': 'http网', 'paper': '纸', 'press': 'P1', 'inks': INK_NAMES}, expect=201)
        nid = net['id']
        _, pr = self.call('POST', '/nets/%d/points' % nid, {'points': [
            {'weights': [1, 0, 0], 'lab': [95, 0, 2], 'err': 0.2},
            {'weights': [0, 1, 0], 'lab': [48, 62, 6], 'err': 0.4},
            {'weights': [0, 0, 1], 'lab': [88, -6, 92], 'err': 0.4},
            {'weights': [0.5, 0.5, 0], 'lab': [70, 33, 4], 'err': 0.4},
            {'weights': [0.5, 0, 0.5], 'lab': [91, -3, 47], 'err': 0.4},
            {'weights': [0, 0.5, 0.5], 'lab': [66, 29, 50], 'err': 0.4}]}, expect=201)
        pids = pr['point_ids']
        self.call('POST', '/nets/%d/triangles' % nid,
                  {'triangles': [[pids[0], pids[3], pids[4]]]}, expect=201)
        self.call('POST', '/supply', {'batches': [
            {'ink': k, 'qty': 999} for k in INK_NAMES]}, expect=201)
        _, wo = self.call('POST', '/workorders', {'name': 'HTTP-WO', 'net_id': nid,
            'targets': [{'name': 'HTTP专色', 'box_lo': BOX[0], 'box_hi': BOX[1],
                         'qty': 10}]}, expect=201)
        wid, tid = wo['work_order_id'], wo['target_ids'][0]
        self.call('POST', '/workorders/%d/sign' % wid, {}, expect=200)
        # 开班 + 登记批次
        self.call('POST', '/shift', {'op_key': 'http-open', 'presses': [
            {'press': 'P1', 'initial_color': 'K'}], 'wash_times': [
            {'from_color': 'K', 'to_color': 'R', 'slots': 2}]}, expect=201)
        _, br = self.call('POST', '/shift/batches', {
            'op_key': 'http-b1', 'target_id': tid, 'qty': 3, 'color': 'R',
            'duration': 2, 'earliest': 0, 'deadline': 20, 'priority': 1}, expect=201)
        bid = br['batch_id']
        sch = self.call('GET', '/shift', expect=200)[1]
        w = next(i for i in sch['items'] if i['key'] == 'wash:%d' % bid)
        self.assertEqual((w['start'], w['end']), (0, 2))
        # 时钟 0 报洗车
        _, wr = self.call('POST', '/shift/report', {
            'op_key': 'http-wash', 'batch_id': bid, 'kind': 'wash',
            'start': 0}, expect=201)
        self.assertEqual(wr['report']['color_to'], 'R')
        # 重送
        self.call('POST', '/shift/report', {
            'op_key': 'http-wash', 'batch_id': bid, 'kind': 'wash',
            'start': 0}, expect=201)
        # 原开机入口被守卫 409
        st, err = self.call('POST', '/workorders/%d/print' % wid,
                            {'target_id': tid, 'qty': 1})
        self.assertEqual(st, 409)
        self.assertIn('班表', err['error'])
        # 推进到印刷开始格 2 并开机报工
        self.call('POST', '/shift/clock', {'op_key': 'http-clk', 'slot': 2}, expect=200)
        _, pr2 = self.call('POST', '/shift/report', {
            'op_key': 'http-print', 'batch_id': bid, 'kind': 'print',
            'start': 2}, expect=200)
        self.assertIsNotNone(pr2['report']['print_id'])
        # 班表查询含实绩与汇总
        final = self.call('GET', '/shift', expect=200)[1]
        self.assertEqual(final['summary']['printed'], 1)
        self.assertEqual(final['batches'][0]['state'], 'printed')


if __name__ == '__main__':
    unittest.main(verbosity=2)
