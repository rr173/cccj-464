#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""专色周转后端 —— 本地真实调用的数值样例。

先启动服务:  python3 run_server.py --db /tmp/spotink_demo.db --port 8077
再运行本脚本: python3 sample.py [http://127.0.0.1:8077]

剧情线（覆盖需求各条）：
 1. 配色员提交控制网（纸张/印机/三墨 + 7 个已测控制点 + 6 个三角单元）
 2. 印厂承诺供料批；客户工单 WO1 含 3 项专色目标
 3. 签出：浅粉/杏黄同时可生产（联合解+余量+锁料），荧光绿给出无解原因
 4. 浅粉先签后开机 5kg（已印数量与用料成为事实）
 5. WO2 深品红 22kg：品红墨不足 → 无解原因（最低需求 vs 可用量）
 6. 补供料批后 WO2 重签成功
 7. 局部撤测 P6：杏黄/深品红失去证明 → 待重签；浅粉已印 5kg 不受影响
 8. 局部撤测 P1：浅粉未印余量由相邻三角单元 T4 重新分配，继续放行
 9. 局部换批（撤品红墨首批）：浅粉锁料转移，已印 5kg 不被当作未印再报
10. 重测 P6（复活）：杏黄自动重签放行；深品红因墨不足保持待重签
11. 再补品红墨 → 深品红签出
12. 两工单并发签出（多线程）：锁料不超承诺量，已作出的开机结果重查一致
"""
import json
import sys
import threading
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else 'http://127.0.0.1:8077'


def call(method, path, body=None):
    data = json.dumps(body).encode('utf-8') if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req) as resp:
        return resp.status, json.loads(resp.read().decode('utf-8'))


def show(title, obj, keys=None):
    print('\n=== %s ===' % title)
    if keys and isinstance(obj, dict):
        obj = {k: obj[k] for k in keys if k in obj}
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def brief_wo(wo):
    out = []
    for t in wo['targets']:
        line = {'name': t['name'], 'state': t['state'],
                '已印': t['printed_qty'], '待重签量': t['pending_qty']}
        if t.get('locked_unprinted_qty') is not None:
            line['已锁未印'] = t['locked_unprinted_qty']
        if t.get('reason'):
            line['原因'] = t['reason']
        if t.get('recipe'):
            line['配方'] = {'三角': t['recipe']['triangle_id'],
                          '点': t['recipe']['points'],
                          '权重': t['recipe']['weights'],
                          '最小余量': t['recipe']['margins']['min']}
        out.append(line)
    return {'工单': wo['name'], '状态': wo['state'], '专色': out,
            '墨账': wo['ink']}


def main():
    # 1. 控制网 ----------------------------------------------------------
    _, net = call('POST', '/nets', {
        'name': '铜版纸-海德堡-三墨网', 'paper': '铜版纸157g',
        'press': '海德堡CD102', 'inks': ['白墨', '品红墨', '黄墨']})
    nid = net['id']
    _, r = call('POST', '/nets/%d/points' % nid, {'points': [
        {'weights': [1, 0, 0], 'lab': [95, 0, 2], 'err': 0.2},        # P1
        {'weights': [0, 1, 0], 'lab': [48, 62, 6], 'err': 0.4},       # P2
        {'weights': [0, 0, 1], 'lab': [88, -6, 92], 'err': 0.4},      # P3
        {'weights': [0.5, 0.5, 0], 'lab': [70, 33, 4], 'err': 0.4},   # P4
        {'weights': [0.5, 0, 0.5], 'lab': [91, -3, 47], 'err': 0.4},  # P5
        {'weights': [0, 0.5, 0.5], 'lab': [66, 29, 50], 'err': 0.4},  # P6
        {'weights': [1/3, 1/3, 1/3], 'lab': [76, 22, 15], 'err': 0.8},  # P7
    ]})
    P = r['point_ids']
    _, r = call('POST', '/nets/%d/triangles' % nid, {'triangles': [
        [P[0], P[3], P[4]], [P[3], P[1], P[5]], [P[4], P[5], P[2]],
        [P[3], P[4], P[6]], [P[4], P[5], P[6]], [P[3], P[5], P[6]],
    ]})
    T = r['triangle_ids']
    print('控制网 #%d 控制点=%s 三角单元=%s' % (nid, P, T))

    # 2. 供料批 + WO1 ----------------------------------------------------
    call('POST', '/supply', {'batches': [
        {'ink': '白墨', 'qty': 60}, {'ink': '品红墨', 'qty': 10},
        {'ink': '黄墨', 'qty': 40}]})
    _, r = call('POST', '/workorders', {
        'name': '教材封面', 'net_id': nid, 'targets': [
            {'name': '浅粉', 'center': [74, 26, 11], 'tol': 1.2, 'qty': 12},
            {'name': '杏黄', 'center': [86, 0.5, 68], 'tol': 1.2, 'qty': 10},
            {'name': '荧光绿', 'center': [85, -40, 30], 'tol': 1.0, 'qty': 6},
        ]})
    wo1, t1 = r['work_order_id'], r['target_ids']

    # 3. 签出 WO1 --------------------------------------------------------
    _, r = call('POST', '/workorders/%d/sign' % wo1, {})
    rep = r['report']
    show('WO1 签出报告（联合解：同时可生产的才签）', {
        '签出': rep['signed'], '无解': rep['failed'],
        '墨(签前/签后)': rep['ink']})
    assert {s['name'] for s in rep['signed']} == {'浅粉', '杏黄'}
    assert rep['failed'][0]['name'] == '荧光绿'
    s1 = [s for s in rep['signed'] if s['name'] == '浅粉'][0]
    assert s1['triangle_id'] == T[0]          # 浅粉首选 T1（余量最优）
    assert s1['margins']['min'] > 0

    # 4. 浅粉先签后开机 5kg ---------------------------------------------
    _, r = call('POST', '/workorders/%d/print' % wo1,
                {'target_id': t1[0], 'qty': 5})
    show('浅粉开机 5kg 后工单', brief_wo(r['work_order']))
    assert r['work_order']['targets'][0]['printed_qty'] == 5.0

    # 5. WO2 深品红：墨不足 → 无解原因 ----------------------------------
    _, r = call('POST', '/workorders', {
        'name': '海报', 'net_id': nid, 'targets': [
            {'name': '深品红', 'center': [55, 50, 20], 'tol': 1.5, 'qty': 22}]})
    wo2, t2 = r['work_order_id'], r['target_ids']
    _, r = call('POST', '/workorders/%d/sign' % wo2, {})
    show('WO2 首次签出（品红墨不足）', {'无解': r['report']['failed']})
    f0 = r['report']['failed'][0]
    assert '油墨可用量不足' in f0['reason']
    assert f0['detail']['min_need']['品红墨'] > f0['detail']['available']['品红墨']

    # 6. 补供料批 → WO2 重签成功 ----------------------------------------
    call('POST', '/supply', {'ink': '品红墨', 'qty': 20})
    _, r = call('POST', '/workorders/%d/sign' % wo2, {})
    show('补 20kg 品红墨后 WO2 重签', {'签出': r['report']['signed']})
    assert len(r['report']['signed']) == 1

    # 7. 局部撤测 P6 ------------------------------------------------------
    _, r = call('POST', '/nets/%d/retract' % nid, {'point_ids': [P[5]]})
    _, wo1d = call('GET', '/workorders/%d' % wo1)
    _, wo2d = call('GET', '/workorders/%d' % wo2)
    show('撤测 P6 后 WO1', brief_wo(wo1d))
    show('撤测 P6 后 WO2', brief_wo(wo2d))
    st1 = {t['name']: t for t in wo1d['targets']}
    assert st1['杏黄']['state'] == '待重签'           # 失去证明
    assert st1['浅粉']['printed_qty'] == 5.0          # 已印不翻案
    assert st1['浅粉']['state'] == '部分已印'
    assert wo2d['targets'][0]['state'] == '待重签'

    # 8. 局部撤测 P1：浅粉由 T4 重新分配继续放行 --------------------------
    call('POST', '/nets/%d/retract' % nid, {'point_ids': [P[0]]})
    _, wo1d = call('GET', '/workorders/%d' % wo1)
    t0 = wo1d['targets'][0]
    show('撤测 P1 后浅粉（T4 重新分配，继续放行）', t0)
    assert t0['recipe']['triangle_id'] == T[3]
    assert t0['printed_qty'] == 5.0
    assert t0['recipe']['margins']['min'] > 0

    # 9. 局部换批：撤品红墨首批 ------------------------------------------
    _, r = call('POST', '/supply/2/retract', {})
    _, wo1d = call('GET', '/workorders/%d' % wo1)
    t0 = wo1d['targets'][0]
    show('换批后浅粉（锁料转移，已印 5kg 不当作未印）', t0)
    assert t0['printed_qty'] == 5.0
    assert t0['state'] == '部分已印'

    # 10. 重测 P6（复活）→ 杏黄自动重签；深品红墨不足保持待重签 ----------
    _, r = call('POST', '/nets/%d/remeasure' % nid, {'points': [
        {'id': P[5], 'lab': [66.5, 28.5, 50.5], 'err': 0.45}]})
    _, wo1d = call('GET', '/workorders/%d' % wo1)
    _, wo2d = call('GET', '/workorders/%d' % wo2)
    show('重测 P6 后 WO1（杏黄重签放行）', brief_wo(wo1d))
    show('重测 P6 后 WO2（深品红仍待重签）', brief_wo(wo2d))
    st1 = {t['name']: t['state'] for t in wo1d['targets']}
    assert st1['杏黄'] == '已锁未印'
    assert wo2d['targets'][0]['state'] == '待重签'
    assert '油墨可用量不足' in wo2d['targets'][0]['reason']

    # 11. 再补品红墨 → 深品红签出 ----------------------------------------
    call('POST', '/supply', {'ink': '品红墨', 'qty': 5})
    _, r = call('POST', '/workorders/%d/sign' % wo2, {})
    assert len(r['report']['signed']) == 1
    print('\n深品红补墨后签出成功: 配方=%s' %
          json.dumps(r['report']['signed'][0]['weights']))

    # 12. 并发签出：两工单同时锁料，账目一致 ------------------------------
    _, r = call('POST', '/workorders', {
        'name': '包装A', 'net_id': nid, 'targets': [
            {'name': '浅黄A', 'center': [89.5, -4.5, 70], 'tol': 1.5, 'qty': 8}]})
    wo3 = r['work_order_id']
    _, r = call('POST', '/workorders', {
        'name': '包装B', 'net_id': nid, 'targets': [
            {'name': '浅黄B', 'center': [89.5, -4.5, 70], 'tol': 1.5, 'qty': 6}]})
    wo4 = r['work_order_id']
    results = {}

    def sign(wid, tag):
        _, rr = call('POST', '/workorders/%d/sign' % wid, {})
        results[tag] = rr['report']

    ths = [threading.Thread(target=sign, args=(wo3, 'A')),
           threading.Thread(target=sign, args=(wo4, 'B'))]
    for th in ths:
        th.start()
    for th in ths:
        th.join()
    _, sup = call('GET', '/supply')
    show('并发签出后供料账目（各批 free 不得为负）', sup)
    assert all(b['free'] >= -1e-6 for b in sup['batches'])
    assert len(results['A']['signed']) == 1 and len(results['B']['signed']) == 1
    # 已作出的开机结果重查一致
    _, wo1a = call('GET', '/workorders/%d' % wo1)
    _, wo1b = call('GET', '/workorders/%d' % wo1)
    p_a = wo1a['targets'][0]['printed_qty']
    assert p_a == wo1b['targets'][0]['printed_qty'] == 5.0
    assert json.dumps(wo1a['targets'][0].get('prints'),
                      sort_keys=True) == json.dumps(
                          wo1b['targets'][0].get('prints'), sort_keys=True)

    # 终态 ---------------------------------------------------------------
    _, wo1d = call('GET', '/workorders/%d' % wo1)
    _, wo2d = call('GET', '/workorders/%d' % wo2)
    show('终态 WO1（已印/已锁未印/待重签及无解原因）', brief_wo(wo1d))
    show('终态 WO2', brief_wo(wo2d))
    print('\n全部断言通过 ✔')


if __name__ == '__main__':
    main()
