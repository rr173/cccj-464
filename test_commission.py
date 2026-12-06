# -*- coding: utf-8 -*-
"""委印份额办理单元测试：印厂/总部双库、凭据链、离线接收、乱序核账、
幂等、并发互斥与重启续办。"""
import json
import os
import tempfile
import threading
import unittest

from spotink import core
from spotink.comm import factory as cf
from spotink.comm import hq as ch
from spotink.comm.crypto import KeyBook, seal
from spotink.store import connect, _NODE_CTX

BOX = ([70.0, 20.0, 5.0], [80.0, 30.0, 15.0])


def book(self_id):
    return KeyBook({'hq': 'k-hq', 'f1': 'k-f1', 'f2': 'k-f2'}, self_id)


def local_shop(conn, node):
    """搭一个最小可用本地印厂：网 + 供料 + 一张带可签目标的工单。"""
    cf.init_node(conn, book(node))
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
        {'ink': '白墨', 'qty': 6000}, {'ink': '品红墨', 'qty': 6000},
        {'ink': '黄墨', 'qty': 6000}]})
    _, r = core.create_work_order(conn, {
        'name': 'wo', 'net_id': nid, 'targets': [
            {'name': '专色A', 'box_lo': BOX[0], 'box_hi': BOX[1], 'qty': 1000}]})
    wo, tid = r['work_order_id'], r['target_ids'][0]
    core.sign_work_order(conn, wo, {})
    return wo, tid


class CommTestBase(unittest.TestCase):
    def setUp(self):
        # 同一进程跑多套内存库：清掉上一套连接的节点身份注册
        _NODE_CTX.clear()
        # isolation_level=None → autocommit：直接调核心函数（绕过 HTTP 事务
        # 包装）时改动也立即落库，便于模拟“重启后状态仍在”。
        self.hq = connect(':memory:')
        self.f1 = connect(':memory:')
        self.f2 = connect(':memory:')
        for c in (self.hq, self.f1, self.f2):
            c.isolation_level = None
        ch.init_node(self.hq, book('hq'))
        self.wo1, self.t1 = local_shop(self.f1, 'f1')
        self.wo2, self.t2 = local_shop(self.f2, 'f2')

    def hq_order(self, total=1000):
        _, o = ch.create_order(self.hq, {
            'op_key': 'op-order-1', 'name': '单色委印单',
            'box_lo': BOX[0], 'box_hi': BOX[1], 'total_grams': total})
        return o['order_id']

    def hq_allocate(self, oid, factory, grams, op):
        _, a = ch.allocate(self.hq, {
            'op_key': op, 'order_id': oid, 'factory': factory, 'grams': grams})
        return a


class TestFactoryBasics(CommTestBase):
    def test_allocate_bind_print_and_share_deduction(self):
        oid = self.hq_order()
        a = self.hq_allocate(oid, 'f1', 500, 'op-alloc-1')
        _, imp = cf.import_allocation(self.f1, {'credential': a['credential']})
        self.assertEqual(imp['available_grams'], 500)
        # 重送同一拨付凭据被拒
        with self.assertRaises(core.Conflict):
            cf.import_allocation(self.f1, {'credential': a['credential']})
        # 绑定：盒相同、未开机
        _, b = cf.bind_target(self.f1, {
            'op_key': 'op-bind-1', 'order_id': oid, 'target_id': self.t1})
        self.assertEqual(b['target_id'], self.t1)
        # 一项本地专色只能绑一张委印单
        with self.assertRaises(core.Conflict):
            cf.bind_target(self.f1, {
                'op_key': 'op-bind-2', 'order_id': oid, 'target_id': self.t1})
        # 开机 200g（受管入口：正整数克 + 办理号）
        _, pr = core.print_target(self.f1, self.wo1, {
            'op_key': 'op-print-1', 'target_id': self.t1, 'grams': 200})
        self.assertEqual(pr['commission']['grams'], 200)
        self.assertEqual(pr['commission']['available_grams'], 300)
        # 本地事实：墨耗与 prints 已落库
        wo = core.get_work_order(self.f1, self.wo1)[1]
        self.assertAlmostEqual(wo['targets'][0]['printed_qty'], 0.2)
        # 超额开机拒绝
        with self.assertRaises(core.Conflict):
            core.print_target(self.f1, self.wo1, {
                'op_key': 'op-print-2', 'target_id': self.t1, 'grams': 400})
        # 非正整数克拒绝
        with self.assertRaises(ValueError):
            core.print_target(self.f1, self.wo1, {
                'op_key': 'op-print-3', 'target_id': self.t1, 'grams': 1.5})

    def test_binding_box_mismatch_and_already_printed(self):
        oid = self.hq_order()
        a = self.hq_allocate(oid, 'f1', 100, 'op-alloc-x')
        cf.import_allocation(self.f1, {'credential': a['credential']})
        # 盒不同的委印单
        _, o2 = ch.create_order(self.hq, {
            'op_key': 'op-order-2', 'name': '另一盒',
            'box_lo': [0, 0, 0], 'box_hi': [1, 1, 1], 'total_grams': 100})
        a2 = self.hq_allocate(o2['order_id'], 'f1', 100, 'op-alloc-y')
        cf.import_allocation(self.f1, {'credential': a2['credential']})
        with self.assertRaises(core.Conflict):
            cf.bind_target(self.f1, {
                'op_key': 'op-bind-x', 'order_id': o2['order_id'],
                'target_id': self.t1})
        # 已开机的本地专色不能绑定（未绑定委印单，走本地原开机口径）
        core.print_target(self.f1, self.wo1, {
            'target_id': self.t1, 'qty': 1})
        with self.assertRaises(core.Conflict):
            cf.bind_target(self.f1, {
                'op_key': 'op-bind-y', 'order_id': oid, 'target_id': self.t1})

    def test_idempotent_replay_same_content_changed_rejected(self):
        oid = self.hq_order()
        a = self.hq_allocate(oid, 'f1', 300, 'op-alloc-i')
        cf.import_allocation(self.f1, {'credential': a['credential']})
        body = {'op_key': 'op-hand-1', 'order_id': oid, 'kind': 'transfer',
                'to_node': 'f2', 'grams': 100}
        _, h1 = cf.issue_handoff(self.f1, body)
        _, h2 = cf.issue_handoff(self.f1, body)      # 同内容重放
        self.assertEqual(h1['cred_id'], h2['cred_id'])
        changed = dict(body, grams=120)
        with self.assertRaises(core.Conflict):
            cf.issue_handoff(self.f1, changed)      # 改内容拒绝


class TestHandoffChain(CommTestBase):
    def _f1_grant(self, grams=500, op='op-alloc-1'):
        oid = self.hq_order()
        a = self.hq_allocate(oid, 'f1', grams, op)
        cf.import_allocation(self.f1, {'credential': a['credential']})
        return oid, a

    def test_transfer_freeze_and_offline_redeem(self):
        oid, _ = self._f1_grant()
        cf.bind_target(self.f1, {
            'op_key': 'op-bind-1', 'order_id': oid, 'target_id': self.t1})
        # f1 先印 200
        core.print_target(self.f1, self.wo1, {
            'op_key': 'op-print-1', 'target_id': self.t1, 'grams': 200})
        # 转出 250 给 f2（总部与 f1 之后可离线，凭据自包含）
        _, h = cf.issue_handoff(self.f1, {
            'op_key': 'op-hand-1', 'order_id': oid, 'kind': 'transfer',
            'to_node': 'f2', 'grams': 250})
        # 转出即冻结：f1 只剩 50
        self.assertEqual(cf.get_shares(self.f1)[1]['orders'][0]
                         ['available_grams'], 50)
        # f2 在离线状态凭凭据接收（不访问 hq/f1 的库）
        _, rd = cf.redeem_transfer(self.f2, {
            'op_key': 'op-redeem-1', 'credential': h['credential']})
        self.assertEqual(rd['available_grams'], 250)
        # 一次性：重复接收拒绝
        with self.assertRaises(core.Conflict):
            cf.redeem_transfer(self.f2, {
                'op_key': 'op-redeem-2', 'credential': h['credential']})
        # 篡改凭据签名失败
        bad = json.loads(json.dumps(h['credential']))
        bad['sig'] = 'deadbeef'
        with self.assertRaises(Exception):
            cf.redeem_transfer(self.f2, {
                'op_key': 'op-redeem-3', 'credential': bad})
        # 收方限定：f1 不能接收发给 f2 的凭据
        with self.assertRaises(Exception):
            cf.redeem_transfer(self.f1, {
                'op_key': 'op-redeem-4', 'credential': h['credential']})
        # f2 再转出 100 给 f1（多跳链）
        _, h2 = cf.issue_handoff(self.f2, {
            'op_key': 'op-hand-2', 'order_id': oid, 'kind': 'transfer',
            'to_node': 'f1', 'grams': 100})
        _, rd2 = cf.redeem_transfer(self.f1, {
            'op_key': 'op-redeem-5', 'credential': h2['credential']})
        self.assertEqual(rd2['available_grams'], 150)  # 原剩 50 + 100

    def test_return_credential_and_overdraft(self):
        oid, _ = self._f1_grant(300)
        with self.assertRaises(core.Conflict):
            cf.issue_handoff(self.f1, {
                'op_key': 'op-hand-x', 'order_id': oid, 'kind': 'return',
                'to_node': 'hq', 'grams': 301})
        _, h = cf.issue_handoff(self.f1, {
            'op_key': 'op-hand-r', 'order_id': oid, 'kind': 'return',
            'to_node': 'hq', 'grams': 300})
        self.assertEqual(cf.get_shares(self.f1)[1]['orders'][0]
                         ['available_grams'], 0)
        # 回交后 f1 再开机无份额
        cf.bind_target(self.f1, {
            'op_key': 'op-bind-r', 'order_id': oid, 'target_id': self.t1})
        with self.assertRaises(core.Conflict):
            core.print_target(self.f1, self.wo1, {
                'op_key': 'op-print-r', 'target_id': self.t1, 'grams': 1})


class TestHQReconcile(CommTestBase):
    def _full_flow_credentials(self):
        """f1 拨 700、印 200、转 500 给 f2；f2 印 120、回交 180。"""
        oid = self.hq_order(1000)
        a = self.hq_allocate(oid, 'f1', 700, 'op-alloc-1')
        cf.import_allocation(self.f1, {'credential': a['credential']})
        cf.bind_target(self.f1, {
            'op_key': 'op-bind-1', 'order_id': oid, 'target_id': self.t1})
        _, p1 = core.print_target(self.f1, self.wo1, {
            'op_key': 'op-print-1', 'target_id': self.t1, 'grams': 200})
        _, h1 = cf.issue_handoff(self.f1, {
            'op_key': 'op-hand-1', 'order_id': oid, 'kind': 'transfer',
            'to_node': 'f2', 'grams': 500})
        cf.redeem_transfer(self.f2, {
            'op_key': 'op-redeem-1', 'credential': h1['credential']})
        cf.bind_target(self.f2, {
            'op_key': 'op-bind-2', 'order_id': oid, 'target_id': self.t2})
        _, p2 = core.print_target(self.f2, self.wo2, {
            'op_key': 'op-print-2', 'target_id': self.t2, 'grams': 120})
        _, ret = cf.issue_handoff(self.f2, {
            'op_key': 'op-hand-2', 'order_id': oid, 'kind': 'return',
            'to_node': 'hq', 'grams': 180})
        return oid, a, h1, p1, p2, ret

    def test_out_of_order_intake_pending_then_resolve(self):
        oid, a, h1, p1, p2, ret = self._full_flow_credentials()
        # 1) 回交先到：其依据链（f2 的转交）总部尚未收到 → 挂起
        _, r = ch.ingest(self.hq, {'records': [
            {'event_uid': 'e-return', 'credential': ret['credential']}]})
        self.assertEqual(r['results'][0]['status'], 'pending')
        # 此时回收未核实，可再拨只有订单里尚未拨出的 300；要再拨 301 拒绝
        with self.assertRaises(core.Conflict):
            ch.allocate(self.hq, {
                'op_key': 'op-alloc-2', 'order_id': oid,
                'factory': 'f2', 'grams': 301})
        # 2) 两笔实印到达：f1 的拨付总部签发时即在账，可立即确认；
        #    f2 的实印依据（f1→f2 转交）未到 → 挂起
        _, r = ch.ingest(self.hq, {'records': [
            {'credential': p1['commission']['credential']},
            {'credential': p2['commission']['credential']}]})
        got = {x['cred_id']: x['status'] for x in r['results']}
        self.assertEqual(got[p1['commission']['receipt_id']], 'verified')
        self.assertEqual(got[p2['commission']['receipt_id']], 'pending')
        view = ch.get_order(self.hq, oid)[1]
        self.assertEqual(view['confirmed_printed_grams'], 200)
        # 3) 转交依据到达 → 级联续办：f2 实印与回交全部核实
        _, r = ch.ingest(self.hq, {'records': [
            {'event_uid': 'e-transfer', 'credential': h1['credential']}]})
        # 级联续办：f2 实印与回交都从 pending 转为已核实
        reprocessed_ids = {x['cred_id'] for x in r['reprocessed']}
        self.assertIn(p2['commission']['receipt_id'], reprocessed_ids)
        self.assertIn(ret['cred_id'], reprocessed_ids)
        view = ch.get_order(self.hq, oid)[1]
        self.assertEqual(view['confirmed_printed_grams'], 320)   # 200+120
        self.assertEqual(view['reallocatable_grams'], 480)       # 未拨300+回收180
        # 在途：f1 未印 0（700-200印-500转），f2 持 200（500-120印-180回）
        self.assertEqual(view['outstanding_grams'], 200)
        self.assertEqual(view['pending_records'], [])
        # 各笔已确认实印的厂与本地回执
        facts = {(x['factory'], x['grams'], x['local_print_id'])
                 for x in view['confirmed_prints']}
        self.assertIn(('f1', 200, p1['print_id']), facts)
        self.assertIn(('f2', 120, p2['print_id']), facts)

    def test_redelivery_idempotent_and_reallocatable_pool(self):
        oid, a, h1, p1, p2, ret = self._full_flow_credentials()
        for env in (a['credential'], h1['credential'], ret['credential'],
                    p1['commission']['credential'],
                    p2['commission']['credential']):
            ch.ingest(self.hq, {'records': [{'credential': env}]})
        view = ch.get_order(self.hq, oid)[1]
        self.assertEqual(view['reallocatable_grams'], 480)
        # 重送：沿用原结论
        _, r = ch.ingest(self.hq, {'records': [
            {'credential': ret['credential']}]})
        self.assertEqual(r['results'][0]['status'], 'verified')
        # 同事件号换内容拒绝
        _, r = ch.ingest(self.hq, {'records': [
            {'event_uid': 'e-return', 'credential': h1['credential']}]})
        self.assertEqual(r['results'][0]['status'], 'rejected')
        # 可再拨池（未拨 300 + 回收 180 = 480）：拨 400 后剩 80，再要 81 拒绝
        _, a2 = ch.allocate(self.hq, {
            'op_key': 'op-alloc-3', 'order_id': oid,
            'factory': 'f1', 'grams': 400})
        self.assertEqual(a2['reallocatable_grams'], 80)
        with self.assertRaises(core.Conflict):
            ch.allocate(self.hq, {
                'op_key': 'op-alloc-4', 'order_id': oid,
                'factory': 'f1', 'grams': 81})
        # 把剩余 80 拨空
        ch.allocate(self.hq, {
            'op_key': 'op-alloc-5', 'order_id': oid,
            'factory': 'f2', 'grams': 80})
        self.assertEqual(ch.get_order(self.hq, oid)[1]
                         ['reallocatable_grams'], 0)
        # 实印永久：已确认 320 不随任何操作回退
        self.assertEqual(ch.get_order(self.hq, oid)[1]
                         ['confirmed_printed_grams'], 320)

    def test_double_spend_rejected_at_hq(self):
        oid = self.hq_order(1000)
        a = self.hq_allocate(oid, 'f1', 100, 'op-alloc-d')
        cf.import_allocation(self.f1, {'credential': a['credential']})
        _, h = cf.issue_handoff(self.f1, {
            'op_key': 'op-hand-d', 'order_id': oid, 'kind': 'transfer',
            'to_node': 'f2', 'grams': 100})
        ch.ingest(self.hq, {'records': [
            {'credential': a['credential']},
            {'credential': h['credential']}]})
        # 合法签名的第二封转交：同样吃光那份已无余量的拨付（双花）
        slice_env = seal(book('f1'), {
            'type': 'slice', 'cred_id': 'slice-f1-fake-1', 'order_id': oid,
            'parent_cred_id': a['cred_id'],
            'parent': a['credential'], 'grams': 100, 'signer': 'f1',
            'issued_at': '2026-12-06T00:00:00+00:00'})
        payload = {
            'type': 'transfer', 'cred_id': 'transfer-f1-fake', 'order_id': oid,
            'box_lo': BOX[0], 'box_hi': BOX[1], 'from': 'f1', 'to_node': 'f2',
            'grams': 100, 'is_return': False,
            'basis': [slice_env], 'issued_at': '2026-12-06T00:00:01+00:00'}
        fake = seal(book('f1'), payload)
        _, r = ch.ingest(self.hq, {'records': [{'credential': fake}]})
        self.assertEqual(r['results'][0]['status'], 'rejected')
        self.assertIn('余量不足', r['results'][0]['note'])


class TestRestartAndConcurrency(CommTestBase):
    def test_restart_keeps_frozen_and_pending_state(self):
        # 用文件库模拟重启：断开后重连、重新 init_node
        d = tempfile.mkdtemp()
        f1path, hqpath = os.path.join(d, 'f1.db'), os.path.join(d, 'hq.db')
        f1c = connect(f1path)
        hqc = connect(hqpath)
        f1c.isolation_level = None
        hqc.isolation_level = None
        cf.init_node(f1c, book('f1'))
        ch.init_node(hqc, book('hq'))
        _, o = ch.create_order(hqc, {
            'op_key': 'op-o', 'box_lo': BOX[0], 'box_hi': BOX[1],
            'total_grams': 400})
        _, a = ch.allocate(hqc, {
            'op_key': 'op-a', 'order_id': o['order_id'],
            'factory': 'f1', 'grams': 400})
        cf.import_allocation(f1c, {'credential': a['credential']})
        _, h = cf.issue_handoff(f1c, {
            'op_key': 'op-h', 'order_id': o['order_id'], 'kind': 'return',
            'to_node': 'hq', 'grams': 250})
        # 总部先删掉自己的拨付台账行，模拟“依据尚未送达”的待核查场景
        hqc.execute("DELETE FROM hq_grants WHERE cred_id=?",
                    (a['cred_id'],))
        ch.ingest(hqc, {'records': [{'credential': h['credential']}]})  # 挂起
        f1c.close()
        hqc.close()
        # “重启”
        f1c = connect(f1path)
        hqc = connect(hqpath)
        f1c.isolation_level = None
        hqc.isolation_level = None
        cf.init_node(f1c, book('f1'))
        ch.init_node(hqc, book('hq'))
        # 转出冻结在重启后依旧：只剩 150，办理号重放取原结果
        self.assertEqual(cf.get_shares(f1c)[1]['orders'][0]
                         ['available_grams'], 150)
        _, again = cf.issue_handoff(f1c, {
            'op_key': 'op-h', 'order_id': o['order_id'], 'kind': 'return',
            'to_node': 'hq', 'grams': 250})
        self.assertEqual(again['cred_id'], h['cred_id'])
        # 总部待核查记录仍在；补齐拨付依据后自动续办
        self.assertEqual(len(ch.list_pending(hqc)[1]['records']), 1)
        ch.ingest(hqc, {'records': [{'credential': a['credential']}]})
        self.assertEqual(ch.get_order(hqc, o['order_id'])[1]
                         ['reallocatable_grams'], 250)

    def test_concurrent_print_and_transfer_share_one_pool(self):
        # 文件库 + 每线程独立连接，贴近真实多进程/多连接竞争
        d = tempfile.mkdtemp()
        path = os.path.join(d, 'f1c.db')
        setup = connect(path)
        cf.init_node(setup, book('f1'))
        wo, tid = local_shop(setup, 'f1')
        # local_shop 会再注册一次身份（同一密钥簿），不影响
        hqc = connect(':memory:')
        ch.init_node(hqc, book('hq'))
        _, o = ch.create_order(hqc, {
            'op_key': 'op-o-c', 'box_lo': BOX[0], 'box_hi': BOX[1],
            'total_grams': 500})
        _, a = ch.allocate(hqc, {
            'op_key': 'op-a-c', 'order_id': o['order_id'],
            'factory': 'f1', 'grams': 500})
        cf.import_allocation(setup, {'credential': a['credential']})
        cf.bind_target(setup, {
            'op_key': 'op-bind-c', 'order_id': o['order_id'],
            'target_id': tid})
        setup.commit()
        setup.close()
        barrier = threading.Barrier(2)
        outcomes = []

        def open_conn():
            c = connect(path)
            c.execute("PRAGMA busy_timeout=10000")
            cf.init_node(c, book('f1'))
            return c

        def do_print():
            c = open_conn()
            barrier.wait()
            try:
                c.execute('BEGIN IMMEDIATE')
                core.print_target(c, wo, {
                    'op_key': 'op-print-c', 'target_id': tid, 'grams': 500})
                c.commit()
                outcomes.append(('print', 'ok'))
            except Exception as e:
                c.rollback()
                outcomes.append(('print', type(e).__name__))
            finally:
                c.close()

        def do_transfer():
            c = open_conn()
            barrier.wait()
            try:
                c.execute('BEGIN IMMEDIATE')
                cf.issue_handoff(c, {
                    'op_key': 'op-hand-c', 'order_id': o['order_id'],
                    'kind': 'transfer', 'to_node': 'f2', 'grams': 500})
                c.commit()
                outcomes.append(('transfer', 'ok'))
            except Exception as e:
                c.rollback()
                outcomes.append(('transfer', type(e).__name__))
            finally:
                c.close()

        t1 = threading.Thread(target=do_print)
        t2 = threading.Thread(target=do_transfer)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        oks = [k for k, v in outcomes if v == 'ok']
        # 恰好一个成功，另一个因份额不足失败——不能共用一份额度
        self.assertEqual(len(oks), 1, outcomes)
        check = connect(path)
        cf.init_node(check, book('f1'))
        view = cf.get_shares(check)[1]['orders'][0]
        self.assertEqual(view['available_grams'], 0)
        check.close()


if __name__ == '__main__':
    unittest.main()
