#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""成品隔离与出货召回 —— 本地可复跑的 HTTP 剧情。

默认自动起一个印厂服务（临时 SQLite 库，端口 8093），跑完自动收掉；
也可先手动起服务再让本脚本只发请求：

  python3 run_server.py --db /tmp/fg_demo.db --port 8093
  python3 demo_finished_goods.py http://127.0.0.1:8093

剧情（对应需求逐条，全部为真实 HTTP 调用）：
  1. 工单专色签出、开机两次（各自本地回执），库房按回执号 + 实点张数入库；
     每张回执只能入库一次，包内张号按出机顺序从 1 编号。
  2. 把两包按实际叠放顺序重装成三包：混合取纸段、段内顺序保持；
     一次重装用完所有旧包、每张恰好一次，旧包退出库存、新包用新包号。
     查询包件能按连续段看出它对应哪次开机的哪些原始张号。
  3. 一包正常占包并确认出货（历史事实，后续召回仍要能追到收件方）。
  4. 另两包先占住一张待发单（不确认）。
  5. 质检按开机回执 + 原始张号范围登记问题（中间一段蹭脏）：
     当前纸包整包扣住；命中待发单则整单作废并释放整单所占的包；
     已确认发货保留。
  6. 把被扣住的未发货包拆开：问题段单独成包继续扣住，干净段单独成包，
     干净段随即可重新占包并确认发货。
  7. 再补登一条重叠问题，按多条问题查询召回：列出当前受影响包、
     包内问题张号段，以及历史出货单/收件方/受影响包与张数；同一张只计一次。
  8. 重启服务后再查：出货与隔离事实仍在；办理号重送取原结果、改内容拒绝。
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
PORT = 8093


def call(base, method, path, body=None, expect=None):
    data = json.dumps(body).encode('utf-8') if body is not None else None
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req) as resp:
            st, obj = resp.status, json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        st, obj = e.code, json.loads(e.read().decode('utf-8'))
    if expect is not None and st != expect:
        raise AssertionError('%s %s -> %d（期望 %d）: %s'
                             % (method, path, st, expect, obj))
    return st, obj


def show(title, obj):
    print('\n--- %s ---' % title)
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def wait_up(base, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            call(base, 'GET', '/fg/packages')
            return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError('服务未在 %ds 内就绪: %s' % (timeout, base))


def start_server(db, logfile):
    log = open(logfile, 'w')
    env = dict(os.environ, PYTHONPATH=HERE)
    proc = subprocess.Popen(
        [PY, os.path.join(HERE, 'run_server.py'),
         '--db', db, '--port', str(PORT)],
        cwd=HERE, env=env, stdout=log, stderr=subprocess.STDOUT)
    wait_up('http://127.0.0.1:%d' % PORT)
    return proc


def stop_server(proc):
    proc.send_signal(signal.SIGINT)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def setup_shop(base):
    """控制网 + 供料 + 一张可签的工单，返回 (wo_id, target_id)。"""
    _, net = call(base, 'POST', '/nets', {
        'name': '成品隔离样例网', 'paper': '铜版纸157g', 'press': 'CD102',
        'inks': ['白墨', '品红墨', '黄墨']}, expect=201)
    nid = net['id']
    _, r = call(base, 'POST', '/nets/%d/points' % nid, {'points': [
        {'weights': [1, 0, 0], 'lab': [95, 0, 2], 'err': 0.2},
        {'weights': [0, 1, 0], 'lab': [48, 62, 6], 'err': 0.4},
        {'weights': [0, 0, 1], 'lab': [88, -6, 92], 'err': 0.4},
        {'weights': [0.5, 0.5, 0], 'lab': [70, 33, 4], 'err': 0.4},
        {'weights': [0.5, 0, 0.5], 'lab': [91, -3, 47], 'err': 0.4},
        {'weights': [0, 0.5, 0.5], 'lab': [66, 29, 50], 'err': 0.4},
    ]}, expect=201)
    p = r['point_ids']
    call(base, 'POST', '/nets/%d/triangles' % nid,
         {'triangles': [[p[0], p[3], p[4]]]}, expect=201)
    call(base, 'POST', '/supply', {'batches': [
        {'ink': '白墨', 'qty': 60}, {'ink': '品红墨', 'qty': 60},
        {'ink': '黄墨', 'qty': 60}]}, expect=201)
    _, wo = call(base, 'POST', '/workorders', {
        'name': '专色工单', 'net_id': nid, 'targets': [
            {'name': '专色A', 'box_lo': [70, 20, 5], 'box_hi': [80, 30, 15],
             'qty': 20}]}, expect=201)
    wid, tid = wo['work_order_id'], wo['target_ids'][0]
    call(base, 'POST', '/workorders/%d/sign' % wid, {}, expect=200)
    return wid, tid


def pkg_map(base):
    return {p['package_no']: p for p in
            call(base, 'GET', '/fg/packages', expect=200)[1]['packages']}


def main():
    base = sys.argv[1] if len(sys.argv) > 1 else None
    workdir = tempfile.mkdtemp(prefix='spotink_fg_')
    proc = None
    own_server = base is None
    if own_server:
        base = 'http://127.0.0.1:%d' % PORT
        proc = start_server(os.path.join(workdir, 'fg.db'),
                            os.path.join(workdir, 'server.log'))
        print('服务已启动: %s  (db=%s)' % (base, workdir))
    try:
        # 1. 开机两次、按回执入库 --------------------------------------------
        wo, tid = setup_shop(base)
        _, pr1 = call(base, 'POST', '/workorders/%d/print' % wo,
                      {'target_id': tid, 'qty': 10}, expect=200)
        # 第二刀沿用同一配方按出机顺序继续开（避免重复签出重算配方的浮点尾差）
        st, pr2 = call(base, 'POST', '/workorders/%d/print' % wo,
                       {'target_id': tid, 'qty': 9.99999}, expect=200)
        pa = call(base, 'POST', '/fg/intakes', {
            'op_key': 'fg-intake-A', 'print_id': pr1['print_id'],
            'counted_sheets': 12000}, expect=201)[1]
        pb = call(base, 'POST', '/fg/intakes', {
            'op_key': 'fg-intake-B', 'print_id': pr2['print_id'],
            'counted_sheets': 8000}, expect=201)[1]
        show('两次开机入库（包号唯一、张号 1..N、对应原始张号段）', {
            'A': pa['package'], 'B': pb['package']})
        # 同一回执重复入库 -> 409
        st, dup = call(base, 'POST', '/fg/intakes', {
            'op_key': 'fg-intake-A2', 'print_id': pr1['print_id'],
            'counted_sheets': 12000})
        print('同一开机回执重复入库 -> %d: %s' % (st, dup['error']))

        # 2. 重装：两个旧包按实际叠放顺序码成三个新包 -----------------------
        _, rp = call(base, 'POST', '/fg/repacks', {
            'op_key': 'fg-repack-1',
            'package_ids': [pa['package']['package_id'],
                            pb['package']['package_id']],
            'outputs': [
                {'segments': [   # P1 = A 的 1..4000（出机顺序）
                    {'package_id': pa['package']['package_id'],
                     'start': 1, 'end': 4000}]},
                {'segments': [   # P2 = 先放 B 的 7000..8000，再放 A 的 9000..12000
                    {'package_id': pb['package']['package_id'],
                     'start': 7000, 'end': 8000},
                    {'package_id': pa['package']['package_id'],
                     'start': 9000, 'end': 12000}]},
                {'segments': [   # P3 = A 的 4001..8999，再放 B 的 1..6999
                    {'package_id': pa['package']['package_id'],
                     'start': 4001, 'end': 8999},
                    {'package_id': pb['package']['package_id'],
                     'start': 1, 'end': 6999}]},
            ]}, expect=201)
        P1, P2, P3 = rp['new_packages']
        show('一次重装后的新包（旧包退出库存）', {
            '输入旧包': [(x['package_no'], x['state'])
                        for x in rp['input_packages']],
            '新包': [{'包号': p['package_no'], '张数': p['sheets'],
                     '取纸段': [{'包内': '%d..%d' % (s['local_start'],
                                                    s['local_end']),
                                '回执': s['print_id'],
                                '原始张号': '%d..%d' % (s['origin_start'],
                                                      s['origin_end'])}
                               for s in p['segments']]}
                    for p in (P1, P2, P3)],
            '旧包总数': sum(p['sheets'] for p in (P1, P2, P3))})
        assert P1['sheets'] == 4000 and P2['sheets'] == 4002 \
            and P3['sheets'] == 11998
        assert P1['segments'][0]['origin_start'] == 1
        assert P2['segments'][0]['local_start'] == 1
        assert P2['segments'][0]['origin_start'] == 7000
        assert P2['segments'][1]['local_start'] == 1002
        # 按连续段查包件：任意包可看出对应哪次开机哪些原始张号
        show('按连续段查包 P3', call(
            base, 'GET', '/fg/packages/%d' % P3['package_id'], expect=200)[1])

        # 3. 一包正常占包并确认出货 -----------------------------------------
        _, s1 = call(base, 'POST', '/fg/shipments', {
            'op_key': 'fg-ship-1', 'recipient': '客户甲',
            'package_ids': [P1['package_id']]}, expect=201)
        sid1 = s1['shipment']['shipment_id']
        call(base, 'POST', '/fg/shipments/%d/confirm' % sid1,
             {'op_key': 'fg-ship-1-confirm'}, expect=200)
        print('客户甲出货单 %d 已确认：包 %s（%d 张）'
              % (sid1, P1['package_no'], P1['sheets']))

        # 4. 两包占住待发单（未确认） ---------------------------------------
        _, s2 = call(base, 'POST', '/fg/shipments', {
            'op_key': 'fg-ship-2', 'recipient': '客户乙',
            'package_ids': [P2['package_id'], P3['package_id']]}, expect=201)
        sid2 = s2['shipment']['shipment_id']
        print('客户乙待发单 %d 占住 %s、%s（尚未确认）'
              % (sid2, P2['package_no'], P3['package_no']))

        # 5. 质检登记问题：回执 A 的原始张号 3500..6500 蹭脏 -----------------
        _, q1 = call(base, 'POST', '/fg/problems', {
            'op_key': 'fg-problem-1', 'print_id': pr1['print_id'],
            'start': 3500, 'end': 6500,
            'note': '开机中间一段蹭脏'}, expect=201)
        show('问题登记后的整包扣住与待发单作废', {
            '问题': q1['problem'],
            '扣住的当前包': [{'包号': p['package_no'],
                           '受影响张数': p['affected_sheets'],
                           '包内张号段': p['problem_local_ranges']}
                          for p in q1['held_packages']],
            '作废的待发单': [(s['shipment_id'], s['recipient'], s['state'])
                          for s in q1['voided_shipments']]})
        # P1 已发货，保留；P3 命中客户乙待发单 -> 整单作废并释放 P2、P3
        assert [s['shipment_id'] for s in q1['voided_shipments']] == [sid2]
        assert pkg_map(base)[P1['package_no']]['state'] == 'shipped'
        assert pkg_map(base)[P2['package_no']]['state'] == 'in_stock'
        # 作废单不能确认
        st, e = call(base, 'POST', '/fg/shipments/%d/confirm' % sid2,
                     {'op_key': 'fg-ship-2-confirm'})
        print('作废单再确认 -> %d: %s' % (st, e['error']))
        # 含问题纸的包不能占包
        st, e = call(base, 'POST', '/fg/shipments', {
            'op_key': 'fg-ship-bad', 'recipient': '客户丁',
            'package_ids': [P3['package_id']]})
        print('问题包直接占包 -> %d: %s' % (st, e['error']))

        # 6. 拆开未发货的问题包：问题段单独扣住，干净段成包并可发货 ----------
        # P3 的包内张号 1..2500 对应回执 A 的原始 4001..6500（整段蹭脏），
        # 2501..4999 对应 A 的 6501..8999（干净），5000..11998 对应 B。
        _, rp2 = call(base, 'POST', '/fg/repacks', {
            'op_key': 'fg-repack-2',
            'package_ids': [P3['package_id']],
            'outputs': [
                {'segments': [  # 问题段单独成包（继续扣住）
                    {'package_id': P3['package_id'],
                     'start': 1, 'end': 2500}]},
                {'segments': [  # 干净：A 6501..8999
                    {'package_id': P3['package_id'],
                     'start': 2501, 'end': 4999}]},
                {'segments': [  # 干净：B 1..6999
                    {'package_id': P3['package_id'],
                     'start': 5000, 'end': 11998}]},
            ]}, expect=201)
        DIRTY, C1, C3 = rp2['new_packages']
        show('拆开后的三包（问题段单独扣住）', [
            {'包号': p['package_no'], '张数': p['sheets'],
             '当前在库': p['current'], '含问题纸': p['held'],
             '受影响张数': p['affected_sheets'],
             '对应原始张号': [(s['print_id'], s['origin_start'], s['origin_end'])
                         for s in p['segments']]}
            for p in (DIRTY, C1, C3)])
        assert C1['held'] is False and C3['held'] is False \
            and DIRTY['held'] is True
        # 干净段重新占包并确认发货
        _, s3 = call(base, 'POST', '/fg/shipments', {
            'op_key': 'fg-ship-3', 'recipient': '客户丙',
            'package_ids': [C1['package_id'], C3['package_id']]}, expect=201)
        sid3 = s3['shipment']['shipment_id']
        call(base, 'POST', '/fg/shipments/%d/confirm' % sid3,
             {'op_key': 'fg-ship-3-confirm'}, expect=200)
        print('问题包拆出的干净段已重新占包并发货：单 %d -> 客户丙（%d 张）'
              % (sid3, s3['total_sheets']))

        # 7. 再补一条重叠问题，按多条问题查召回 -----------------------------
        _, q2 = call(base, 'POST', '/fg/problems', {
            'op_key': 'fg-problem-2', 'print_id': pr1['print_id'],
            'start': 6000, 'end': 7000,
            'note': '复查又发现相邻一段'}, expect=201)
        _, rec = call(base, 'GET', '/fg/recall?problem_ids=%d,%d'
                     % (q1['problem']['problem_id'],
                        q2['problem']['problem_id']), expect=200)
        show('多条重叠问题后的召回（同一张只计一次）', {
            '当前受影响的纸包': [{
                '包号': p['package_no'], '包内问题张号段': p['problem_local_ranges'],
                '对应原始张号段': p['problem_origin_ranges'],
                '受影响张数': p['affected_sheets']} for p in rec[
                    'current_packages']],
            '历史出货单与收件方': [{
                '出货单': s['shipment_id'], '收件方': s['recipient'],
                '受影响包': [{'包号': p['package_no'],
                           '受影响张数': p['affected_sheets']}
                          for p in s['packages']],
                '受影响张数': s['affected_sheets']} for s in rec['shipments']],
            '合计': rec['totals']})
        # 问题并集 3500..7000 共 3501 张（两条记录重叠只算一次）：
        # 当前扣住脏包 2500 张；客户甲已出货 501 张；
        # 客户丙从问题包拆出后已发货的干净段中 A 6501..7000 再被补登问题命中 500 张
        assert rec['totals']['distinct_affected_sheets'] == 3501
        assert {s['recipient'] for s in rec['shipments']} == {'客户甲', '客户丙'}
        assert [p['package_no'] for p in rec['current_packages']] == [
            DIRTY['package_no']]

        # 8. 幂等：同号重送取原结果，改内容拒绝 ------------------------------
        body = {'op_key': 'fg-problem-1', 'print_id': pr1['print_id'],
                'start': 3500, 'end': 6500, 'note': '开机中间一段蹭脏'}
        _, replay = call(base, 'POST', '/fg/problems', body, expect=201)
        print('同办理号同内容重送 -> 原问题号 %d'
              % replay['problem']['problem_id'])
        st, e = call(base, 'POST', '/fg/problems', dict(
            body, start=3499, end=6500))
        print('同办理号改内容 -> %d: %s' % (st, e['error']))
        assert st == 409

        # 重启后仍可查出货与隔离事实 -------------------------------------
        if own_server:
            stop_server(proc)
            proc = start_server(os.path.join(workdir, 'fg.db'),
                                os.path.join(workdir, 'server.log'))
            _, rec2 = call(base, 'GET', '/fg/recall?problem_ids=%d,%d'
                           % (q1['problem']['problem_id'],
                              q2['problem']['problem_id']), expect=200)
            shipped = [s['shipment_id'] for s in rec2['shipments']]
            pk = pkg_map(base)
            print('\n重启后核对: 召回历史单=%s，问题包 %s 仍扣住，已出货单 %d 保留'
                  % (shipped, DIRTY['package_no'],
                     sum(1 for p in pk.values() if p['state'] == 'shipped')))
            assert rec2['totals']['distinct_affected_sheets'] == 3501
            assert pk[DIRTY['package_no']]['held'] is True
            assert pkg_map(base)[P1['package_no']]['state'] == 'shipped'

        print('\n全部断言通过 ✔  （工作目录: %s）' % workdir)
    finally:
        if own_server and proc is not None and proc.poll() is None:
            stop_server(proc)
        if os.environ.get('SPOTINK_KEEP_WORKDIR') is None:
            shutil.rmtree(workdir, ignore_errors=True)


if __name__ == '__main__':
    main()
