#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""班次排产与报工 —— 本地可复跑的真实 HTTP 剧情。

默认自动起一个印厂服务（临时 SQLite 库，端口 8094），跑完（含重启复查）
自动收掉；也可先手动起服务再让本脚本只发请求：

  python3 run_server.py --db /tmp/shift_demo.db --port 8094
  python3 demo_shift.py http://127.0.0.1:8094

剧情对应需求：
  场景一（两台机争用洗车组）：P1/P2 初始都是 K 组，两批都要洗到 R 组
    （有向工时 K→R=2）。唯一一组洗车工把两笔洗车串行成 [0,2) 与 [2,4)，
    各机印刷紧随其后；按班表在开始格推进时钟并报工，重送同结果、改内容
    拒绝；受管印机的原 /workorders/.../print 入口被 409 守卫挡住。
  场景二（已报洗车批次取消，同色后批照班表开机）：P1 上 C1 批要洗到 B
    组，洗车 [5,7) 报工后 C1 取消；已报洗车作为实绩保留、印机处于 B 组；
    后来的 C2 批同为 B 组，班表不再安排洗车，印刷 [7,9) 直接报工成功，
    底层 prints/墨耗/（若有）委印扣量一起生效。
  附加：补登停用与已报占用重叠被 409 拒绝；时钟推进后陈旧开始格不能补报；
    重启后班表、实绩、色组与办理号幂等缓存都在，可继续按当前班表办理。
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
PORT = 8094
INK_NAMES = ['白墨', '品红墨', '黄墨']
BOX = [70.0, 20.0, 5.0], [80.0, 30.0, 15.0]


def call(base, method, path, body=None, expect=None):
    data = json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else None
    req = urllib.request.Request(
        base + path, data=data, method=method,
        headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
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
            call(base, 'GET', '/shift')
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


# ---------------------------------------------------------------------------
# 车间准备：两台印机各建一个控制网（press 代号即班次印机代号）+ 工单专色
# ---------------------------------------------------------------------------

POINTS = [
    {'weights': [1, 0, 0], 'lab': [95, 0, 2], 'err': 0.2},
    {'weights': [0, 1, 0], 'lab': [48, 62, 6], 'err': 0.4},
    {'weights': [0, 0, 1], 'lab': [88, -6, 92], 'err': 0.4},
    {'weights': [0.5, 0.5, 0], 'lab': [70, 33, 4], 'err': 0.4},
    {'weights': [0.5, 0, 0.5], 'lab': [91, -3, 47], 'err': 0.4},
    {'weights': [0, 0.5, 0.5], 'lab': [66, 29, 50], 'err': 0.4},
]


def setup_press_shop(base, press, target_names):
    """建网/测点/三角/供料/工单（每个 target_name 一个专色）并签出配方。

    供料是全厂共享的，重复提交同油墨批也无妨（本剧情用量很小）。
    返回 target_id 列表（按 target_names 顺序）。
    """
    _, net = call(base, 'POST', '/nets', {
        'name': '控制网-' + press, 'paper': '铜版纸157g', 'press': press,
        'inks': INK_NAMES}, expect=201)
    nid = net['id']
    _, pr = call(base, 'POST', '/nets/%d/points' % nid, {'points': POINTS}, expect=201)
    pids = pr['point_ids']
    call(base, 'POST', '/nets/%d/triangles' % nid,
         {'triangles': [[pids[0], pids[3], pids[4]]]}, expect=201)
    call(base, 'POST', '/supply', {'batches': [
        {'ink': k, 'qty': 1000} for k in INK_NAMES]}, expect=201)
    _, wo = call(base, 'POST', '/workorders', {
        'name': '工单-' + press, 'net_id': nid,
        'targets': [{'name': nm, 'box_lo': BOX[0], 'box_hi': BOX[1], 'qty': 100}
                    for nm in target_names]}, expect=201)
    wid = wo['work_order_id']
    call(base, 'POST', '/workorders/%d/sign' % wid, {}, expect=200)
    return wid, wo['target_ids']


def timetable(view):
    return [{
        '动作': ('洗车' if it['kind'] == 'wash' else '印刷'),
        '批次': it['batch_id'], '印机': it['press_code'],
        '起止格': [it['start'], it['end']],
        '色组': ('%s→%s' % (it['color_from'], it['color_to'])
                 if it['kind'] == 'wash' else it['color_to']),
        '状态': '已报工实绩' if it['status'] == 'reported' else '待报工',
    } for it in view['items']]


class Clock:
    def __init__(self, base):
        self.base = base
        self.n = 0

    def advance(self, slot):
        self.n += 1
        return call(self.base, 'POST', '/shift/clock',
                    {'op_key': 'demo-clk-%d' % self.n, 'slot': slot}, expect=200)[1]


def report_item(base, op, item, extra=None):
    body = {'op_key': op, 'batch_id': item['batch_id'], 'kind': item['kind'],
            'start': item['start']}
    if extra:
        body.update(extra)
    st, obj = call(base, 'POST', '/shift/report', body)
    return st, obj


def main():
    base = sys.argv[1] if len(sys.argv) > 1 else None
    workdir = tempfile.mkdtemp(prefix='spotink_shift_')
    proc = None
    own_server = base is None
    if own_server:
        base = 'http://127.0.0.1:%d' % PORT
        proc = start_server(os.path.join(workdir, 'shift.db'),
                           os.path.join(workdir, 'server.log'))
        print('服务已启动: %s  (db=%s)' % (base, workdir))
    clk = Clock(base)
    try:
        # ------------------------------------------------------------------
        # 车间准备：P1 四个专色批次位（A1/C1/C2/D备用），P2 两个（A2/D1）
        # ------------------------------------------------------------------
        wid1, tids1 = setup_press_shop(
            base, 'P1', ['封面红-A1', '催办蓝-C1', '同色蓝-C2', '收尾K-D1备用'])
        wid2, tids2 = setup_press_shop(base, 'P2', ['海报红-A2', '收尾K-D1'])
        T_A1, T_C1, T_C2 = tids1[0], tids1[1], tids1[2]
        T_A2, T_D1 = tids2[0], tids2[1]

        # 开班：2 台受管印机 + 初始 K 组 + 有向洗车工时（全厂共用一组洗车工）
        _, opened = call(base, 'POST', '/shift', {
            'op_key': 'demo-open', 'slots': 24,
            'presses': [
                {'press': 'P1', 'name': '一号机', 'initial_color': 'K'},
                {'press': 'P2', 'name': '二号机', 'initial_color': 'K'}],
            'wash_times': [
                {'from_color': 'K', 'to_color': 'R', 'slots': 2},
                {'from_color': 'R', 'to_color': 'K', 'slots': 2},
                {'from_color': 'K', 'to_color': 'B', 'slots': 3},
                {'from_color': 'B', 'to_color': 'K', 'slots': 3},
                {'from_color': 'R', 'to_color': 'B', 'slots': 2},
                {'from_color': 'B', 'to_color': 'R', 'slots': 2}],
        }, expect=201)
        print('班次已开：%d 格、%d 台印机、1 组共用洗车工；初始色组 %s'
              % (opened['shift']['slots'], len(opened['presses']),
                 [p['initial_color'] for p in opened['presses']]))

        # 登记场景一的两个争用批次
        _, bA1 = call(base, 'POST', '/shift/batches', {
            'op_key': 'demo-b-A1', 'target_id': T_A1, 'qty': 6,
            'color': 'R', 'duration': 3, 'earliest': 0, 'deadline': 20,
            'priority': 10}, expect=201)
        A1 = bA1['batch_id']
        _, bA2 = call(base, 'POST', '/shift/batches', {
            'op_key': 'demo-b-A2', 'target_id': T_A2, 'qty': 4,
            'color': 'R', 'duration': 2, 'earliest': 0, 'deadline': 20,
            'priority': 10}, expect=201)
        A2 = bA2['batch_id']

        sch = call(base, 'GET', '/shift', expect=200)[1]
        show('场景一初始班表：两台机争用洗车组（洗车全局串行）', timetable(sch))
        washes = sorted((i['start'], i['end'], i['press_code'])
                        for i in sch['items'] if i['kind'] == 'wash')
        assert washes == [(0, 2, 'P1'), (2, 4, 'P2')], washes
        pA1 = next(i for i in sch['items'] if i['key'] == 'print:%d' % A1)
        pA2 = next(i for i in sch['items'] if i['key'] == 'print:%d' % A2)
        assert (pA1['start'], pA1['end']) == (2, 5)
        assert (pA2['start'], pA2['end']) == (4, 6)
        print('✔ 两笔 K→R 洗车（各 2 格）被唯一洗车组串行：P1 [0,2)、P2 [2,4)')

        # 报 A1 洗车（时钟在 0，正是开始格）
        wA1 = next(i for i in sch['items'] if i['key'] == 'wash:%d' % A1)
        st, r = report_item(base, 'demo-wash-A1', wA1)
        assert st == 201, r
        wA1_rid = r['report']['report_id']
        print('✔ A1 洗车报工：回执 #%s，实际占用 [%d,%d)，P1 色组 -> %s'
              % (wA1_rid, r['report']['start'], r['report']['end'],
                 r['report']['color_to']))
        # 成功后重送取得同一结果
        st, replay = report_item(base, 'demo-wash-A1', wA1)
        assert st == 201 and replay['report']['report_id'] == wA1_rid
        print('✔ 同办理号重送返回同一洗车回执 #%s' % wA1_rid)
        # 同号改内容拒绝
        st, bad = call(base, 'POST', '/shift/report', {
            'op_key': 'demo-wash-A1', 'batch_id': A1, 'kind': 'wash', 'start': 1})
        assert st == 409, (st, bad)
        print('✔ 同办理号改开始格 -> 409：%s' % bad['error'][:60])

        # A1 开机：推进时钟到印刷开始格 2，报开机（正式核验配方/墨量/份额）
        sch = call(base, 'GET', '/shift', expect=200)[1]
        pA1 = next(i for i in sch['items'] if i['key'] == 'print:%d' % A1
                   and i['status'] == 'planned')
        clk.advance(pA1['start'])
        st, r = report_item(base, 'demo-print-A1', pA1)
        assert st == 200, r
        print('✔ A1 开机报工成功：prints 回执 #%s，墨耗 %s'
              % (r['report']['print_id'],
                 json.dumps(r['print']['ink_used'], ensure_ascii=False)))
        # 受管印机原入口不能绕过班表
        st, err = call(base, 'POST', '/workorders/%d/print' % wid1,
                       {'target_id': T_A1, 'qty': 1})
        assert st == 409, (st, err)
        print('✔ 原 /workorders/%d/print 绕过班表 -> 409：%s'
              % (wid1, err['error'][:70]))

        # A2 洗车（当前班表仍把它排在 [2,4)；时钟已在 2）
        sch = call(base, 'GET', '/shift', expect=200)[1]
        wA2 = next(i for i in sch['items'] if i['key'] == 'wash:%d' % A2
                   and i['status'] == 'planned')
        assert (wA2['start'], wA2['end']) == (2, 4), wA2
        st, r = report_item(base, 'demo-wash-A2', wA2)
        assert st == 201, r
        print('✔ A2 洗车报工：P2 [%d,%d)（接续 A1 占用洗车组）'
              % (r['report']['start'], r['report']['end']))
        sch = call(base, 'GET', '/shift', expect=200)[1]
        pA2 = next(i for i in sch['items'] if i['key'] == 'print:%d' % A2
                   and i['status'] == 'planned')
        clk.advance(pA2['start'])
        st, r = report_item(base, 'demo-print-A2', pA2)
        assert st == 200, r
        print('✔ A2 开机报工成功：prints 回执 #%s' % r['report']['print_id'])

        # ------------------------------------------------------------------
        # 场景二：C1 已报洗车后取消；同色 C2 按更新后的班表直接开机
        # ------------------------------------------------------------------
        _, bC1 = call(base, 'POST', '/shift/batches', {
            'op_key': 'demo-b-C1', 'target_id': T_C1, 'qty': 5,
            'color': 'B', 'duration': 2, 'earliest': 0, 'deadline': 22,
            'priority': 3}, expect=201)
        C1 = bC1['batch_id']
        _, bC2 = call(base, 'POST', '/shift/batches', {
            'op_key': 'demo-b-C2', 'target_id': T_C2, 'qty': 4,
            'color': 'B', 'duration': 2, 'earliest': 0, 'deadline': 22,
            'priority': 3}, expect=201)
        C2 = bC2['batch_id']

        sch = call(base, 'GET', '/shift', expect=200)[1]
        show('场景二登记后班表（时钟=4，P1 已有 A1 实绩）', timetable(sch))
        wC1 = next(i for i in sch['items'] if i['key'] == 'wash:%d' % C1
                   and i['status'] == 'planned')
        assert (wC1['start'], wC1['end'], wC1['color_from'], wC1['color_to']) \
            == (5, 7, 'R', 'B'), wC1
        print('✔ C1 的 R→B 洗车排在 [5,7)（避开 P1 上 A1 的 [0,5) 实绩）')

        # 推进到 C1 洗车开始格并报工
        clk.advance(wC1['start'])
        st, r = report_item(base, 'demo-wash-C1', wC1)
        assert st == 201, r
        wC1_rid = r['report']['report_id']
        print('✔ C1 洗车已报工：回执 #%s，视为按 2 格做完，P1 洗成 B 组' % wC1_rid)

        # 洗车后、C1 开机前取消 C1（允许；已报洗车效果保留）
        st, cancel = call(base, 'POST', '/shift/batches/%d/cancel' % C1,
                          {'op_key': 'demo-cancel-C1'}, expect=200)
        assert cancel['state'] == 'cancelled'
        print('✔ C1 批次已取消（未开机）；其已报洗车与色组效果不回滚')

        sch = call(base, 'GET', '/shift', expect=200)[1]
        show('C1 取消后按当前状态重算的班表（C2 同色无需洗车）', timetable(sch))
        pC2 = next(i for i in sch['items'] if i['key'] == 'print:%d' % C2
                   and i['status'] == 'planned')
        assert (pC2['start'], pC2['end']) == (7, 9), pC2
        assert not [i for i in sch['items']
                    if i['key'] == 'wash:%d' % C2 and i['status'] == 'planned']
        p1 = next(p for p in sch['presses'] if p['code'] == 'P1')
        assert p1['current_color'] == 'B'
        c1_wash = next(i for i in sch['items'] if i['key'] == 'wash:%d' % C1)
        assert c1_wash['status'] == 'reported' and c1_wash['end'] == 7
        print('✔ 同色组 C2 不再安排洗车，印刷排在 [7,9)（紧接 C1 已报洗车结束）')

        # 推进到 C2 印刷开始格并开机报工 -> 正式核验配方/墨量并写 prints
        clk.advance(pC2['start'])
        st, r = report_item(base, 'demo-print-C2', pC2)
        assert st == 200, r
        print('✔ 同色后批 C2 按班表开机成功：prints 回执 #%s，墨耗 %s'
              % (r['report']['print_id'],
                 json.dumps(r['print']['ink_used'], ensure_ascii=False)))

        # 补登停用不得与已报工实际占用重叠（C2 印刷 [7,9) 是保留事实）
        st, err = call(base, 'POST', '/shift/downtimes', {
            'op_key': 'demo-dt-bad', 'press': 'P1', 'start': 8, 'end': 10,
            'note': '想占住 C2 印刷时段'})
        assert st == 409, (st, err)
        print('✔ 新增停用 [8,10) 与 C2 已报印刷 [7,9) 重叠 -> 409：%s'
              % err['error'][:80])
        # 合法的未来停用可以补登
        st, dt = call(base, 'POST', '/shift/downtimes', {
            'op_key': 'demo-dt-ok', 'press': 'P1', 'start': 18, 'end': 20,
            'note': '午后保养'}, expect=201)
        print('✔ 补登未来停用 P1 [18,20) 成功（班表后续重算会避让）')

        # 时钟推进后，照旧班表的陈旧开始格不能补报
        _, bD1 = call(base, 'POST', '/shift/batches', {
            'op_key': 'demo-b-D1', 'target_id': T_D1, 'qty': 2,
            'color': 'K', 'duration': 1, 'earliest': 0, 'deadline': 24,
            'priority': 0}, expect=201)
        D1 = bD1['batch_id']
        sch = call(base, 'GET', '/shift', expect=200)[1]
        wD1 = next(i for i in sch['items'] if i['key'] == 'wash:%d' % D1
                   and i['status'] == 'planned')
        stale_start = wD1['start']
        clk.advance(10)  # 调度员把时钟向前推过该开始格且未报
        st, err = call(base, 'POST', '/shift/report', {
            'op_key': 'demo-wash-D1-missed', 'batch_id': D1, 'kind': 'wash',
            'start': stale_start})
        assert st == 409, (st, err)
        print('✔ 时钟推进后按旧开始格 %d 补报 -> 409：%s'
              % (stale_start, err['error'][:80]))

        # ------------------------------------------------------------------
        # 重启复查：事实、班表、色组、办理号缓存全部落库可续办
        # ------------------------------------------------------------------
        if own_server:
            stop_server(proc)
            proc = start_server(os.path.join(workdir, 'shift.db'),
                                os.path.join(workdir, 'server.log'))
            base = 'http://127.0.0.1:%d' % PORT
            sch2 = call(base, 'GET', '/shift', expect=200)[1]
            assert sch2['summary']['printed'] == 3, sch2['summary']   # A1/A2/C2
            assert sch2['summary']['cancelled'] == 1                # C1
            assert sch2['summary']['reported_ops'] == 6              # 2+2+1+1
            p1 = next(p for p in sch2['presses'] if p['code'] == 'P1')
            assert p1['current_color'] == 'B'                        # C1 洗车效果保留
            c1_wash = next(i for i in sch2['items'] if i['key'] == 'wash:%d' % C1)
            assert c1_wash['status'] == 'reported'
            st, replay = call(base, 'POST', '/shift/report', {
                'op_key': 'demo-wash-C1', 'batch_id': C1, 'kind': 'wash',
                'start': 5}, expect=201)
            assert replay['report']['report_id'] == wC1_rid
            print('\n重启后核对：已印批次=%d，已取消=%d，报工事实=%d；P1 色组仍为 B；'
                  'C1 洗车回执 #%s 重送一致；时钟=%d'
                  % (sch2['summary']['printed'], sch2['summary']['cancelled'],
                     sch2['summary']['reported_ops'], wC1_rid,
                     sch2['shift']['clock']))
            show('重启后的班表（前 12 项）', timetable(sch2)[:12])

        print('\n全部断言通过 ✔  （工作目录: %s）' % workdir)
    finally:
        if own_server and proc is not None and proc.poll() is None:
            stop_server(proc)
        if os.environ.get('SPOTINK_KEEP_WORKDIR') is None:
            shutil.rmtree(workdir, ignore_errors=True)


if __name__ == '__main__':
    main()
