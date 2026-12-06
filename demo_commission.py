#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""专色委印份额 —— 三节点真实 HTTP 可复跑剧情。

节点（各用独立 SQLite 库、独立进程、共享一份可信节点密钥簿）：
  hq  总部核账节点          :8090
  f1  甲厂（本地配色/工单）  :8091
  f2  乙厂（本地配色/工单）  :8092

剧情（对应需求逐条）：
  1. 总部登记单色委印单（固定允许盒、总量 1000 正整数克），拨甲厂 700 克；
  2. 甲厂把委印单绑定到本地一项未开机、允许盒相同的工单专色，开机 200 克
     （实印回执、墨耗、份额扣减同一事务）；
  3. 甲厂把 500 克转给乙厂——凭据自包含来源链，人工递送（写文件）；
  4. 停掉总部与甲厂（离线）：乙厂仅凭密钥簿离线核验凭据、接收一次并开机
     120 克，再把余量 180 克回交总部；
  5. 重启总部：先收到回交（转交依据未到）→ 待核查，不能把这 180 克再拨；
     转交依据补到后自动续办，回交核实、份额进入可再拨池；
  6. 重送实印/回交记录：同内容返回原结论，改内容拒绝；核对实印与余额；
  7. 演示开机/转出竞争不能共用一份额度，以及办理号改内容拒绝。

用法：
  python3 demo_commission.py            # 自动起三个服务、跑完、收掉
  （也可手动用 run_server.py 起三个服务后，本脚本只发 HTTP 请求）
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

PORTS = {'hq': 8090, 'f1': 8091, 'f2': 8092}
BOX = {'box_lo': [70.0, 20.0, 5.0], 'box_hi': [80.0, 30.0, 15.0]}


# ---------------------------------------------------------------------------
# HTTP 小工具
# ---------------------------------------------------------------------------

def call(node, method, path, body=None, expect=None):
    url = 'http://127.0.0.1:%d%s' % (PORTS[node], path)
    data = json.dumps(body).encode('utf-8') if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req) as resp:
            st, obj = resp.status, json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        st, obj = e.code, json.loads(e.read().decode('utf-8'))
    if expect is not None and st != expect:
        raise AssertionError('%s %s -> %d（期望 %d）: %s'
                             % (node, path, st, expect, obj))
    return st, obj


def show(title, obj, keys=None):
    print('\n--- %s ---' % title)
    if keys and isinstance(obj, dict):
        obj = {k: obj[k] for k in keys if k in obj}
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def wait_up(node, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            call(node, 'GET', '/comm/shares' if node != 'hq' else '/hq/orders')
            return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError('节点 %s 未在 %ds 内就绪' % (node, timeout))


# ---------------------------------------------------------------------------
# 三节点进程管理
# ---------------------------------------------------------------------------

def start_node(workdir, node, role):
    db = os.path.join(workdir, '%s.db' % node)
    log = open(os.path.join(workdir, '%s.log' % node), 'w')
    env = dict(os.environ, PYTHONPATH=HERE)
    proc = subprocess.Popen(
        [PY, os.path.join(HERE, 'run_server.py'),
         '--db', db, '--port', str(PORTS[node]),
         '--role', role, '--node-id', node,
         '--keybook', os.path.join(workdir, 'keys.json')],
        cwd=HERE, env=env, stdout=log, stderr=subprocess.STDOUT)
    wait_up(node)
    return proc


def stop_node(proc):
    proc.send_signal(signal.SIGINT)
    proc.wait(timeout=10)


# ---------------------------------------------------------------------------
# 本地印厂准备：控制网 + 供料 + 可签的工单专色（盒与委印单一致）
# ---------------------------------------------------------------------------

def setup_local_shop(node):
    _, net = call(node, 'POST', '/nets', {
        'name': '网-%s' % node, 'paper': '铜版纸157g', 'press': 'CD102',
        'inks': ['白墨', '品红墨', '黄墨']}, expect=201)
    nid = net['id']
    _, r = call(node, 'POST', '/nets/%d/points' % nid, {'points': [
        {'weights': [1, 0, 0], 'lab': [95, 0, 2], 'err': 0.2},
        {'weights': [0, 1, 0], 'lab': [48, 62, 6], 'err': 0.4},
        {'weights': [0, 0, 1], 'lab': [88, -6, 92], 'err': 0.4},
        {'weights': [0.5, 0.5, 0], 'lab': [70, 33, 4], 'err': 0.4},
        {'weights': [0.5, 0, 0.5], 'lab': [91, -3, 47], 'err': 0.4},
        {'weights': [0, 0.5, 0.5], 'lab': [66, 29, 50], 'err': 0.4},
    ]}, expect=201)
    p = r['point_ids']
    call(node, 'POST', '/nets/%d/triangles' % nid,
         {'triangles': [[p[0], p[3], p[4]]]}, expect=201)
    call(node, 'POST', '/supply', {'batches': [
        {'ink': '白墨', 'qty': 6000}, {'ink': '品红墨', 'qty': 6000},
        {'ink': '黄墨', 'qty': 6000}]}, expect=201)
    _, wo = call(node, 'POST', '/workorders', {
        'name': '本地工单-%s' % node, 'net_id': nid, 'targets': [
            {'name': '委印专色', 'box_lo': BOX['box_lo'],
             'box_hi': BOX['box_hi'], 'qty': 1000}]}, expect=201)
    call(node, 'POST', '/workorders/%d/sign' % wo['work_order_id'],
         {}, expect=200)
    return wo['work_order_id'], wo['target_ids'][0]


def main():
    workdir = tempfile.mkdtemp(prefix='spotink_comm_')
    courier = os.path.join(workdir, 'courier')
    os.makedirs(courier)
    with open(os.path.join(workdir, 'keys.json'), 'w', encoding='utf-8') as f:
        json.dump({'hq': 'secret-hq', 'f1': 'secret-f1', 'f2': 'secret-f2'},
                  f, ensure_ascii=False)
    print('工作目录: %s' % workdir)

    procs = {}
    try:
        # 启动三节点 ------------------------------------------------------
        for node, role in (('hq', 'hq'), ('f1', 'factory'), ('f2', 'factory')):
            procs[node] = start_node(workdir, node, role)
            print('节点 %s 已启动 :%d' % (node, PORTS[node]))

        # 1. 总部登记委印单并拨付甲厂 700 克 ------------------------------
        _, order = call('hq', 'POST', '/hq/orders', {
            'op_key': 'hq-order-1', 'name': 'PANTONE 专色委印单',
            'box_lo': BOX['box_lo'], 'box_hi': BOX['box_hi'],
            'total_grams': 1000}, expect=201)
        oid = order['order_id']
        _, alloc = call('hq', 'POST', '/hq/allocations', {
            'op_key': 'hq-alloc-1', 'order_id': oid,
            'factory': 'f1', 'grams': 700}, expect=201)
        show('总部拨付 700g 给甲厂（凭据）',
             {'cred_id': alloc['cred_id'],
              'reallocatable_grams': alloc['reallocatable_grams']})

        # 甲厂人工拿到拨付凭据并导入
        call('f1', 'POST', '/comm/allocations/import',
             {'credential': alloc['credential']}, expect=201)
        # 重送同一凭据 -> 409
        st, dup = call('f1', 'POST', '/comm/allocations/import',
                       {'credential': alloc['credential']})
        print('\n重送拨付凭据 -> %d: %s' % (st, dup['error']))

        # 2. 甲厂绑定本地专色并开机 200g ----------------------------------
        wo1, t1 = setup_local_shop('f1')
        call('f1', 'POST', '/comm/bindings', {
            'op_key': 'f1-bind-1', 'order_id': oid,
            'target_id': t1}, expect=201)
        _, pr1 = call('f1', 'POST', '/workorders/%d/print' % wo1, {
            'op_key': 'f1-print-1', 'target_id': t1,
            'grams': 200}, expect=200)
        show('甲厂开机 200g（回执+份额余额）', {
            'receipt_id': pr1['commission']['receipt_id'],
            '本地print_id': pr1['print_id'],
            '墨耗': pr1['ink_used'],
            '可用份额': pr1['commission']['available_grams']})
        # 同办理号改内容 -> 拒绝
        st, changed = call('f1', 'POST', '/workorders/%d/print' % wo1, {
            'op_key': 'f1-print-1', 'target_id': t1, 'grams': 201})
        print('同办理号改内容(200→201) -> %d: %s' % (st, changed['error']))
        # 同办理号同内容重送 -> 原结果
        _, replay = call('f1', 'POST', '/workorders/%d/print' % wo1, {
            'op_key': 'f1-print-1', 'target_id': t1, 'grams': 200})
        print('同办理号同内容重送 -> 原回执 %s，余额仍为 %d'
              % (replay['receipt_id'], replay['available_grams']))

        # 3. 甲厂转出 500g 给乙厂，凭据人工递送 ----------------------------
        _, handoff = call('f1', 'POST', '/comm/handoffs', {
            'op_key': 'f1-hand-1', 'order_id': oid, 'kind': 'transfer',
            'to_node': 'f2', 'grams': 500}, expect=201)
        cred_path = os.path.join(courier, 'f1-to-f2-500.json')
        with open(cred_path, 'w', encoding='utf-8') as f:
            json.dump(handoff['credential'], f, ensure_ascii=False)
        show('甲厂转出即冻结（500g），凭据写入人工递送通道', {
            'cred_id': handoff['cred_id'],
            '甲厂剩余可用': handoff['available_grams'],
            '凭据文件': cred_path})
        # 转出后甲厂可用已归零（700-200印-500转），再印任意正数都拒绝
        st, over = call('f1', 'POST', '/workorders/%d/print' % wo1, {
            'op_key': 'f1-print-over', 'target_id': t1, 'grams': 1})
        print('甲厂转出后已无可用份额，再开机1g -> %d: %s'
              % (st, over['error']))

        # 4. 总部、甲厂离线；乙厂离线接收并开机、回交 ----------------------
        stop_node(procs['hq'])
        stop_node(procs['f1'])
        print('\n=== 总部与甲厂已停机（离线），仅乙厂在线 ===')
        wo2, t2 = setup_local_shop('f2')
        with open(cred_path, encoding='utf-8') as f:
            transfer_cred = json.load(f)
        _, redeemed = call('f2', 'POST', '/comm/transfers/redeem', {
            'op_key': 'f2-redeem-1',
            'credential': transfer_cred}, expect=201)
        print('乙厂离线核验来源链并接收: %d 克，凭据 %s'
              % (redeemed['grams'], redeemed['cred_id']))
        # 一次性：再接收 -> 409
        st, once = call('f2', 'POST', '/comm/transfers/redeem', {
            'op_key': 'f2-redeem-2', 'credential': transfer_cred})
        print('乙厂重复接收同一凭据 -> %d: %s' % (st, once['error']))
        call('f2', 'POST', '/comm/bindings', {
            'op_key': 'f2-bind-1', 'order_id': oid,
            'target_id': t2}, expect=201)
        _, pr2 = call('f2', 'POST', '/workorders/%d/print' % wo2, {
            'op_key': 'f2-print-1', 'target_id': t2,
            'grams': 120}, expect=200)
        print('乙厂离线开机 120g，回执 %s，剩余 %d 克'
              % (pr2['commission']['receipt_id'],
                 pr2['commission']['available_grams']))
        _, ret = call('f2', 'POST', '/comm/handoffs', {
            'op_key': 'f2-return-1', 'order_id': oid, 'kind': 'return',
            'to_node': 'hq', 'grams': 180}, expect=201)
        ret_path = os.path.join(courier, 'f2-to-hq-return-180.json')
        with open(ret_path, 'w', encoding='utf-8') as f:
            json.dump(ret['credential'], f, ensure_ascii=False)
        print('乙厂把余量 180g 回交总部（凭据人工带回）: %s' % ret['cred_id'])

        # 5. 总部重启：回交先于转交依据到达 → 待核查 -----------------------
        procs['hq'] = start_node(workdir, 'hq', 'hq')
        print('\n=== 总部重新上线 ===')
        with open(ret_path, encoding='utf-8') as f:
            return_cred = json.load(f)
        _, ing1 = call('hq', 'POST', '/hq/intake', {
            'records': [{'event_uid': 'evt-return-180',
                         'credential': return_cred}]}, expect=200)
        show('回交先到，依据未齐', ing1)
        view0 = call('hq', 'GET', '/hq/orders/%d' % oid, expect=200)[1]
        print('此时可再拨 %d 克（回交未核实，不计入）'
              % view0['reallocatable_grams'])
        # 想把这 180g 提前再拨：池里只有未拨出的 300g，拨 301 应拒绝
        st, nofund = call('hq', 'POST', '/hq/allocations', {
            'op_key': 'hq-alloc-early', 'order_id': oid,
            'factory': 'f2', 'grams': 301})
        print('依据未齐时申请再拨301g -> %d: %s' % (st, nofund['error']))

        # 各厂开机记录也送到总部
        _, ing2 = call('hq', 'POST', '/hq/intake', {'records': [
            {'credential': pr1['commission']['credential']},
            {'credential': pr2['commission']['credential']}]}, expect=200)
        show('两笔实印送达（甲厂依据在账即确认，乙厂待核查）',
             [{'cred_id': x['cred_id'], 'status': x['status']}
              for x in ing2['results']])

        # 6. 转交依据补到 → 级联续办，回交核实、可再拨 ---------------------
        _, ing3 = call('hq', 'POST', '/hq/intake', {
            'records': [{'event_uid': 'evt-transfer-500',
                         'credential': transfer_cred}]}, expect=200)
        show('转交依据到达后自动续办',
             [{'cred_id': x['cred_id'], 'note': x['note']}
              for x in ing3['reprocessed']])
        view = call('hq', 'GET', '/hq/orders/%d' % oid, expect=200)[1]
        show('总部按单核账', {
            '总量': view['total_grams'],
            '已确认实印': view['confirmed_printed_grams'],
            '在途(已拨未印未收)': view['outstanding_grams'],
            '可再拨': view['reallocatable_grams'],
            '待核查': len(view['pending_records']),
            '已确认实印明细': [
                {'厂': x['factory'], '克': x['grams'],
                 '本地回执': x['local_print_id']}
                for x in view['confirmed_prints']]})

        # 7. 重送：同内容原结论、改内容拒绝；再拨与余额核对 ----------------
        _, redeliver = call('hq', 'POST', '/hq/intake', {
            'records': [{'event_uid': 'evt-return-180',
                         'credential': return_cred}]}, expect=200)
        print('重送回交 -> %s' % redeliver['results'][0]['status'])
        st_t, tampered = call('hq', 'POST', '/hq/intake', {
            'records': [{'event_uid': 'evt-return-180',
                         'credential': transfer_cred}]})
        # HTTP 整体仍 200（批量逐笔结论），该笔记录被标记 rejected
        print('同事件号换内容 -> HTTP %d，该笔结论: %s'
              % (st_t, tampered['results'][0]['status']))
        assert tampered['results'][0]['status'] == 'rejected'
        # 可再拨池 = 未拨出 300 + 回收 180 = 480；拨 400 后剩 80
        _, a2 = call('hq', 'POST', '/hq/allocations', {
            'op_key': 'hq-alloc-2', 'order_id': oid,
            'factory': 'f1', 'grams': 400}, expect=201)
        print('再拨 400g 后可再拨余额: %d' % a2['reallocatable_grams'])
        st, pool = call('hq', 'POST', '/hq/allocations', {
            'op_key': 'hq-alloc-3', 'order_id': oid,
            'factory': 'f1', 'grams': 81})
        print('超出可再拨池再拨81g -> %d: %s' % (st, pool['error']))

        # 甲厂重启后份额/交接结果仍可查
        procs['f1'] = start_node(workdir, 'f1', 'factory')
        shares = call('f1', 'GET', '/comm/shares', expect=200)[1]
        show('甲厂重启后厂内份额查询', {
            'node': shares['node'],
            'orders': [{'order_id': o['order_id'],
                        '可用份额': o['available_grams'],
                        '绑定本地专色': o['bound_target_id']}
                       for o in shares['orders']]})
        handoffs = call('f1', 'GET', '/comm/handoffs', expect=200)[1]
        print('甲厂交接记录笔数: %d（转出冻结在重启后依旧生效）'
              % len(handoffs['handoffs']))

        # 8. 竞争：开机与转出不能共用一份额度（乙厂剩 200g）---------------
        # 乙厂当前持有 200g（500-120印-180回）。两笔各要 200g，只许一成。
        r1 = call('f2', 'POST', '/comm/handoffs', {
            'op_key': 'f2-race-transfer', 'order_id': oid,
            'kind': 'return', 'to_node': 'hq', 'grams': 200})
        r2 = call('f2', 'POST', '/workorders/%d/print' % wo2, {
            'op_key': 'f2-race-print', 'target_id': t2, 'grams': 200})
        print('\n竞争办理（同一池200g，各申请200g）: 转出=%d, 开机=%d'
              % (r1[0], r2[0]))
        assert r1[0] == 201 and r2[0] == 409, '竞争下必须恰有一笔成功'
        print('  -> 转出成功、开机被份额检查拒绝，一份额度未被两用')

        print('\n全部剧情完成。')
        print('工作目录保留以便检查: %s' % workdir)
    finally:
        for node, proc in procs.items():
            if proc.poll() is None:
                stop_node(proc)
        if os.environ.get('SPOTINK_KEEP_WORKDIR') is None:
            shutil.rmtree(workdir, ignore_errors=True)


if __name__ == '__main__':
    main()
