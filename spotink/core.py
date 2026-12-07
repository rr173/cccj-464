# -*- coding: utf-8 -*-
"""核心业务：控制网维护、供料批、签出、开机、撤测/重测、查询。

关键语义：
- 合法配方必须落在控制网某三角单元内，且按参与点区间插值得到的
  整个误差盒都在目标允许盒内（见 solver）。
- 签出以“同一工单全部待签专色同时可生产”为准：联合 LP 同时满足
  色值盒约束与各油墨可用量约束；无法满足全部时，签出可同时生产的
  极大子集，其余给出无解原因。
- 依据（配方+采用测量）与用量（锁料划拨）在同一事务里生效。
- 已印数量与用料是只增不改的事实；撤测/换批只影响未印部分，
  失去证明的未印配方被撤销并尝试重新分配，能重新证明的继续放行。
"""
import json
from datetime import datetime, timezone

from . import solver
from .store import J, all_, one, r6

EPS = 1e-9


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


# ---------------------------------------------------------------------------
# 读取小工具
# ---------------------------------------------------------------------------

def _get_net(conn, net_id):
    r = one(conn, "SELECT * FROM nets WHERE id=?", (net_id,))
    if not r:
        raise NotFound('控制网不存在: %s' % net_id)
    return r


def _get_wo(conn, wo_id):
    r = one(conn, "SELECT * FROM work_orders WHERE id=?", (wo_id,))
    if not r:
        raise NotFound('工单不存在: %s' % wo_id)
    return r


def _get_target(conn, target_id):
    r = one(conn, "SELECT * FROM targets WHERE id=?", (target_id,))
    if not r:
        raise NotFound('专色目标不存在: %s' % target_id)
    return r


def _point_dict(row):
    lab = json.loads(row['lab'])
    em = json.loads(row['err_minus'])
    ep = json.loads(row['err_plus'])
    return {
        'id': row['id'],
        'inks': json.loads(row['weights']),
        'lab': lab,
        'lo': [lab[i] - em[i] for i in range(3)],
        'hi': [lab[i] + ep[i] for i in range(3)],
        'err_minus': em,
        'err_plus': ep,
        'state': row['state'],
        'version': row['version'],
    }


def _active_points(conn, net_id):
    rows = all_(conn,
                "SELECT * FROM points WHERE net_id=? AND state='active'",
                (net_id,))
    return {r['id']: _point_dict(r) for r in rows}


def _active_triangles(conn, net_id, pts):
    rows = all_(conn, "SELECT * FROM triangles WHERE net_id=?", (net_id,))
    out = []
    for r in rows:
        pids = [r['p1'], r['p2'], r['p3']]
        if all(pid in pts for pid in pids):
            out.append({'id': r['id'], 'pids': pids})
    return out


def _batch_used(conn, batch_id):
    r = one(conn,
            "SELECT COALESCE(SUM(qty),0) AS q FROM allocations "
            "WHERE batch_id=? AND state IN ('locked','consumed')",
            (batch_id,))
    return r['q']


def _availability(conn):
    """各油墨当前可用量 = Σ open 供料批（承诺量 − 已锁 − 已耗）。"""
    res = {}
    for b in all_(conn, "SELECT * FROM batches WHERE status='open'"):
        free = b['qty'] - _batch_used(conn, b['id'])
        res[b['ink']] = res.get(b['ink'], 0.0) + max(free, 0.0)
    return res


def _printed_qty(conn, target_id):
    r = one(conn,
            "SELECT COALESCE(SUM(qty),0) AS q FROM prints WHERE target_id=?",
            (target_id,))
    return r['q']


def _active_recipe(conn, target_id):
    return one(conn,
               "SELECT * FROM recipes WHERE target_id=? AND state='active' "
               "ORDER BY id DESC LIMIT 1", (target_id,))


# ---------------------------------------------------------------------------
# 建网与测量
# ---------------------------------------------------------------------------

def create_net(conn, body):
    name = body.get('name') or '未命名控制网'
    paper = body.get('paper')
    press = body.get('press')
    inks = body.get('inks')
    if not paper or not press:
        raise ValueError('需要 paper 与 press')
    if not isinstance(inks, list) or len(inks) != 3 or len(set(inks)) != 3:
        raise ValueError('控制网必须定义在恰好 3 种不同油墨上（三角单元）')
    ts = _now()
    cur = conn.execute(
        "INSERT INTO nets(name,paper,press,inks,created) VALUES(?,?,?,?,?)",
        (name, paper, press, J(inks), ts))
    return 201, get_net(conn, cur.lastrowid)[1]


def _parse_err(body):
    """误差盒输入：err 标量/数组（对称），或 err_minus/err_plus 显式给出。"""
    if 'err' in body:
        e = body['err']
        e = [float(e)] * 3 if isinstance(e, (int, float)) else [float(v) for v in e]
        em, ep = e, e
    else:
        em = [float(v) for v in body['err_minus']]
        ep = [float(v) for v in body['err_plus']]
    if len(em) != 3 or len(ep) != 3 or any(v < 0 for v in em + ep):
        raise ValueError('误差盒须为 3 通道非负偏差')
    return em, ep


def add_points(conn, net_id, body):
    net = _get_net(conn, net_id)
    pts = body.get('points')
    if not isinstance(pts, list) or not pts:
        raise ValueError('需要 points 数组')
    ts = _now()
    out = []
    for p in pts:
        w = [float(v) for v in p['weights']]
        if len(w) != 3 or any(v < -EPS for v in w) or abs(sum(w) - 1.0) > 1e-6:
            raise ValueError('控制点配比须为 3 个非负且和为 1 的数: %s' % (w,))
        lab = [float(v) for v in p['lab']]
        if len(lab) != 3:
            raise ValueError('lab 须为 3 通道色值')
        em, ep = _parse_err(p)
        cur = conn.execute(
            "INSERT INTO points(net_id,weights,lab,err_minus,err_plus,created,updated)"
            " VALUES(?,?,?,?,?,?,?)",
            (net_id, J(w), J(lab), J(em), J(ep), ts, ts))
        out.append(cur.lastrowid)
    return 201, {'net_id': net_id, 'point_ids': out}


def add_triangles(conn, net_id, body):
    _get_net(conn, net_id)
    tris = body.get('triangles')
    if not isinstance(tris, list) or not tris:
        raise ValueError('需要 triangles 数组')
    pts = _active_points(conn, net_id)
    out = []
    for t in tris:
        if len(t) != 3 or len(set(t)) != 3:
            raise ValueError('三角单元须为 3 个不同控制点')
        for pid in t:
            if pid not in pts:
                raise ValueError('控制点不存在或已撤测: %s' % pid)
        # 非共线校验（在墨2-墨3 配比平面上）
        (u1, u2, u3) = (pts[t[0]]['inks'], pts[t[1]]['inks'], pts[t[2]]['inks'])
        area = ((u2[1] - u1[1]) * (u3[2] - u1[2])
                - (u3[1] - u1[1]) * (u2[2] - u1[2]))
        if abs(area) < 1e-9:
            raise ValueError('三角单元顶点共线，无法构成控制网单元: %s' % (t,))
        cur = conn.execute(
            "INSERT INTO triangles(net_id,p1,p2,p3) VALUES(?,?,?,?)",
            (net_id, t[0], t[1], t[2]))
        out.append(cur.lastrowid)
    return 201, {'net_id': net_id, 'triangle_ids': out}


def get_net(conn, net_id):
    net = _get_net(conn, net_id)
    pts = all_(conn, "SELECT * FROM points WHERE net_id=? ORDER BY id", (net_id,))
    tris = all_(conn, "SELECT * FROM triangles WHERE net_id=? ORDER BY id", (net_id,))
    return 200, {
        'id': net['id'], 'name': net['name'], 'paper': net['paper'],
        'press': net['press'], 'inks': json.loads(net['inks']),
        'points': [{
            'id': p['id'], 'weights': json.loads(p['weights']),
            'lab': json.loads(p['lab']),
            'err_minus': json.loads(p['err_minus']),
            'err_plus': json.loads(p['err_plus']),
            'state': p['state'], 'version': p['version'],
        } for p in pts],
        'triangles': [{'id': t['id'], 'points': [t['p1'], t['p2'], t['p3']]}
                      for t in tris],
    }


# ---------------------------------------------------------------------------
# 供料批
# ---------------------------------------------------------------------------

def add_supply(conn, body):
    batches = body.get('batches') or [body]
    ts = _now()
    out = []
    for b in batches:
        ink = b.get('ink')
        qty = float(b.get('qty', 0))
        if not ink or qty <= 0:
            raise ValueError('供料批需要 ink 与正的 qty')
        cur = conn.execute(
            "INSERT INTO batches(ink,qty,status,created) VALUES(?,?,?,?)",
            (ink, qty, 'open', ts))
        out.append(cur.lastrowid)
    return 201, {'batch_ids': out, 'availability': _availability(conn)}


def _get_batch(conn, batch_id):
    b = one(conn, "SELECT * FROM batches WHERE id=?", (batch_id,))
    if not b:
        raise NotFound('供料批不存在: %s' % batch_id)
    return b


def close_batch(conn, batch_id):
    b = _get_batch(conn, batch_id)
    if b['status'] != 'open':
        raise Conflict('仅 open 供料批可冻结')
    conn.execute("UPDATE batches SET status='closed' WHERE id=?", (batch_id,))
    return 200, {'batch_id': batch_id, 'status': 'closed',
                 'availability': _availability(conn)}


def get_supply(conn):
    out = []
    for b in all_(conn, "SELECT * FROM batches ORDER BY id"):
        locked = one(conn,
                     "SELECT COALESCE(SUM(qty),0) AS q FROM allocations "
                     "WHERE batch_id=? AND state='locked'", (b['id'],))['q']
        consumed = one(conn,
                       "SELECT COALESCE(SUM(qty),0) AS q FROM allocations "
                       "WHERE batch_id=? AND state='consumed'", (b['id'],))['q']
        free = b['qty'] - locked - consumed if b['status'] == 'open' else 0.0
        out.append({'id': b['id'], 'ink': b['ink'], 'qty': r6(b['qty']),
                    'status': b['status'], 'locked': r6(locked),
                    'consumed': r6(consumed), 'free': r6(max(free, 0.0))})
    return 200, {'batches': out, 'availability':
                 {k: r6(v) for k, v in _availability(conn).items()}}


# ---------------------------------------------------------------------------
# 工单与目标
# ---------------------------------------------------------------------------

def _parse_box(t):
    if 'box_lo' in t:
        lo = [float(v) for v in t['box_lo']]
        hi = [float(v) for v in t['box_hi']]
    else:
        c = [float(v) for v in t['center']]
        tol = t['tol']
        tol = [float(tol)] * 3 if isinstance(tol, (int, float)) else [float(v) for v in tol]
        lo = [c[i] - tol[i] for i in range(3)]
        hi = [c[i] + tol[i] for i in range(3)]
    if len(lo) != 3 or len(hi) != 3 or any(lo[i] > hi[i] for i in range(3)):
        raise ValueError('色值允许盒须为 3 通道且下界<=上界')
    return lo, hi


def create_work_order(conn, body):
    net = _get_net(conn, body.get('net_id'))
    tgts = body.get('targets')
    if not isinstance(tgts, list) or not tgts:
        raise ValueError('工单需要至少一项专色目标')
    ts = _now()
    cur = conn.execute(
        "INSERT INTO work_orders(name,net_id,created) VALUES(?,?,?)",
        (body.get('name') or '未命名工单', net['id'], ts))
    wo_id = cur.lastrowid
    ids = []
    for t in tgts:
        lo, hi = _parse_box(t)
        qty = float(t.get('qty', 0))
        if qty <= 0:
            raise ValueError('专色目标用量 qty 须为正')
        cur = conn.execute(
            "INSERT INTO targets(wo_id,name,box_lo,box_hi,qty) VALUES(?,?,?,?,?)",
            (wo_id, t.get('name') or '专色', J(lo), J(hi), qty))
        ids.append(cur.lastrowid)
    return 201, {'work_order_id': wo_id, 'target_ids': ids}


# ---------------------------------------------------------------------------
# 签出（联合求解 + 锁料，同事务生效）
# ---------------------------------------------------------------------------

def _release_recipe(conn, recipe_id, reason):
    conn.execute(
        "UPDATE recipes SET state='revoked', revoked=?, revoke_reason=? WHERE id=?",
        (_now(), reason, recipe_id))
    conn.execute(
        "UPDATE allocations SET state='released' WHERE recipe_id=? AND state='locked'",
        (recipe_id,))


def _allocate_ink(conn, recipe_id, wo_id, target_id, ink, qty):
    """把 qty 按 FIFO 从 open 供料批锁出（调用前 LP 已保证总量够）。"""
    need = qty
    for b in all_(conn,
                  "SELECT * FROM batches WHERE ink=? AND status='open' ORDER BY id",
                  (ink,)):
        if need <= 1e-9:
            break
        free = b['qty'] - _batch_used(conn, b['id'])
        take = min(max(free, 0.0), need)
        if take > 1e-12:
            conn.execute(
                "INSERT INTO allocations(recipe_id,wo_id,target_id,batch_id,ink,qty,state)"
                " VALUES(?,?,?,?,?,?,'locked')",
                (recipe_id, wo_id, target_id, b['id'], ink, take))
            need -= take
    if need > 1e-6:
        raise Conflict('油墨 %s 锁料划拨失败（缺口 %.6f）' % (ink, need))


def _consume_locked(conn, recipe_id, inks, ikw, qty, wo_id, target_id,
                    print_id):
    """把某次开机实际用量从锁料逐笔核销为 consumed。

    配方里的 ink_weights 保存的是 6 位小数口径；历史锁料可能按更高精度
    落库，逐批相减会留下小于 1e-6 的缺口。这里把缺口夹紧到实际锁定量
    （尾差随已印事实闭合），不让同一配方后续开机核销失败。
    """
    for k in range(3):
        need = qty * ikw[k]
        if need <= 1e-12:
            continue
        rows = all_(conn,
                    "SELECT * FROM allocations WHERE recipe_id=? AND ink=?"
                    " AND state='locked' ORDER BY id", (recipe_id, inks[k]))
        avail = sum(a['qty'] for a in rows)
        # ikw 只保留 6 位小数，按整数千克/大数量开机时尾差随数量放大；
        # 容忍与本次用量同量级的舍入差，夹紧到实际锁定量后核销。
        tol = abs(qty) * 2e-6 + 1e-6
        if need > avail + tol:
            raise Conflict('锁料账目与配方不符，无法核销 %.6f' % (need - avail))
        need = min(need, avail)
        for a in rows:
            if need <= 1e-12:
                break
            take = min(a['qty'], need)
            left = a['qty'] - take
            if left <= 1e-9:
                conn.execute("DELETE FROM allocations WHERE id=?", (a['id'],))
            else:
                conn.execute("UPDATE allocations SET qty=? WHERE id=?",
                             (left, a['id']))
            conn.execute(
                "INSERT INTO allocations(recipe_id,wo_id,target_id,batch_id,"
                " ink,qty,state,print_id) VALUES(?,?,?,?,?,?,'consumed',?)",
                (recipe_id, wo_id, target_id, a['batch_id'], inks[k], take,
                 print_id))
            need -= take


def _interp_box(pts, w):
    lo = [sum(w[j] * pts[j]['lo'][c] for j in range(3)) for c in range(3)]
    hi = [sum(w[j] * pts[j]['hi'][c] for j in range(3)) for c in range(3)]
    return lo, hi


def _ink_weights(pts, w):
    return [sum(w[j] * pts[j]['inks'][k] for j in range(3)) for k in range(3)]


def _solve_targets(conn, wo, target_rows, kind):
    """对一组待签目标做联合签出：色值盒 + 油墨可用量同时满足。

    策略：先全部联合求解；若不可行，按目标顺序贪心构造可同时签出的
    极大子集，其余目标记入无解原因。依据与锁料在本事务内一并落库。
    """
    net = _get_net(conn, wo['net_id'])
    inks = json.loads(net['inks'])
    pts = _active_points(conn, wo['net_id'])
    tris = _active_triangles(conn, wo['net_id'], pts)
    avail = _availability(conn)
    A = [avail.get(k, 0.0) for k in inks]

    tgts = []
    for t in target_rows:
        remaining = t['qty'] - _printed_qty(conn, t['id'])
        tgts.append({'row': t, 'id': t['id'], 'name': t['name'],
                     'qty': remaining,
                     'lo': json.loads(t['box_lo']),
                     'hi': json.loads(t['box_hi'])})

    feas, failed = [], []
    for tg in tgts:
        cand = []
        best_m = None
        for tr in tris:
            p = [pts[pid] for pid in tr['pids']]
            m = solver.target_best_margin(tg['lo'], tg['hi'], p)
            if m is None:
                continue
            best_m = m if best_m is None else max(best_m, m)
            if m >= -1e-9:
                cand.append((tr['id'], p, m))
        if not cand:
            failed.append({
                'target_id': tg['id'], 'name': tg['name'],
                'reason': '控制网内无可行配方：目标允许盒超出控制网色域，'
                          '或允许盒窄于测量误差盒',
                'best_margin': r6(best_m) if best_m is not None else None})
        else:
            cand.sort(key=lambda x: -x[2])
            feas.append((tg, cand))

    def solve_for(items):
        return solver.search_joint(
            [tg for tg, _ in items],
            [[(c[0], c[1]) for c in cand] for _, cand in items], A)

    accepted, best = [], None
    ink_note = None
    if feas:
        st, best = solve_for(feas)
        if st == 'ok':
            accepted = feas
        else:
            needs = solver.min_ink_needs(
                [tg for tg, _ in feas],
                [[(c[0], c[1]) for c in cand] for _, cand in feas])
            ink_note = {
                'min_need': {inks[k]: r6(needs[k]) for k in range(3)},
                'available': {inks[k]: r6(A[k]) for k in range(3)}}
            for item in feas:
                trial = accepted + [item]
                st2, _ = solve_for(trial)
                if st2 == 'ok':
                    accepted = trial
            if accepted:
                _, best = solve_for(accepted)
            acc_ids = {tg['id'] for tg, _ in accepted}
            for tg, _ in feas:
                if tg['id'] not in acc_ids:
                    failed.append({
                        'target_id': tg['id'], 'name': tg['name'],
                        'reason': '油墨可用量不足：全部专色同时签出不可行',
                        'detail': ink_note})

    signed = []
    if accepted and best:
        tri_map = {tr['id']: tr for tr in tris}
        for (tg, _cand), w, tri_id in zip(accepted, best['weights'],
                                          best['tri_keys']):
            pids = tri_map[tri_id]['pids']
            p = [pts[pid] for pid in pids]
            lo, hi = _interp_box(p, w)
            margins = {
                'lo': [r6(lo[c] - tg['lo'][c]) for c in range(3)],
                'hi': [r6(tg['hi'][c] - hi[c]) for c in range(3)]}
            margins['min'] = r6(min(margins['lo'] + margins['hi']))
            ikw = _ink_weights(p, w)
            ts = _now()
            cur = conn.execute(
                "INSERT INTO recipes(wo_id,target_id,tri_id,p1,p2,p3,w1,w2,w3,"
                " ink_weights,box_lo,box_hi,margins,state,created)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'active',?)",
                (wo['id'], tg['id'], tri_id, pids[0], pids[1], pids[2],
                 w[0], w[1], w[2], J([r6(v) for v in ikw]),
                 J([r6(v) for v in lo]), J([r6(v) for v in hi]),
                 J(margins), ts))
            rid = cur.lastrowid
            locked = {}
            for k in range(3):
                q = tg['qty'] * ikw[k]
                if q > 1e-9:
                    _allocate_ink(conn, rid, wo['id'], tg['id'], inks[k], q)
                locked[inks[k]] = r6(q)
            signed.append({
                'target_id': tg['id'], 'name': tg['name'], 'recipe_id': rid,
                'triangle_id': tri_id, 'points': pids,
                'weights': [r6(v) for v in w],
                'ink_weights': {inks[k]: r6(ikw[k]) for k in range(3)},
                'interp_box': {'lo': [r6(v) for v in lo],
                               'hi': [r6(v) for v in hi]},
                'margins': margins, 'locked_ink': locked})

    report = {
        'kind': kind, 'ts': _now(), 'wo_id': wo['id'],
        'policy': '同一工单待签专色联合求解；不可全部满足时签出可同时生产的极大子集',
        'signed': signed, 'failed': failed,
        'ink': {'available_before': {k: r6(v) for k, v in avail.items()},
                'available_after': {k: r6(v) for k, v in _availability(conn).items()}},
    }
    if ink_note:
        report['ink']['joint_infeasible_note'] = ink_note
    conn.execute("INSERT INTO reports(wo_id,kind,data,created) VALUES(?,?,?,?)",
                 (wo['id'], kind, J(report), _now()))
    return report


def sign_work_order(conn, wo_id, body):
    wo = _get_wo(conn, wo_id)
    resign = bool((body or {}).get('resign'))
    rows = all_(conn, "SELECT * FROM targets WHERE wo_id=? ORDER BY id", (wo_id,))
    todo = []
    for t in rows:
        remaining = t['qty'] - _printed_qty(conn, t['id'])
        if remaining <= 1e-9:
            continue
        r = _active_recipe(conn, t['id'])
        if r and resign:
            _release_recipe(conn, r['id'], '制版员要求重签')
            r = None
        if not r:
            todo.append(t)
    if not todo:
        return 200, {'message': '没有待签目标（均已签出或已印完）',
                     'work_order': get_work_order(conn, wo_id)[1]}
    report = _solve_targets(conn, wo, todo, 'resign' if resign else 'sign')
    return 200, {'report': report, 'work_order': get_work_order(conn, wo_id)[1]}


# ---------------------------------------------------------------------------
# 开机（只增不改的事实）
# ---------------------------------------------------------------------------

def print_target(conn, wo_id, body, via_shift=False):
    wo = _get_wo(conn, wo_id)
    tid = body.get('target_id')
    t = _get_target(conn, tid)
    if t['wo_id'] != wo_id:
        raise ValueError('目标不属于该工单')

    # 班内受管印机守卫：已纳入班次排产的印机，其开机必须走 /shift/report
    # 班表报工；shift 报工内部以 via_shift=True 调用本函数。未开班或印机
    # 未登记（未受管印机）时完全按原方式办理。
    if not via_shift:
        from . import shift as _shift
        _shift.guard_legacy_print(conn, tid)

    # 受管委印目标：原开机入口同样不能绕过份额检查。
    # 委印计量为正整数克（1kg=1000g）；非受管目标完全按原方式办理。
    comm_plan = None
    try:
        from .comm import factory as comm_factory
        from .store import get_node_ctx
    except ImportError:
        comm_factory = None
        get_node_ctx = None
    if (comm_factory is not None and get_node_ctx is not None
            and get_node_ctx(conn) is not None):
        binding = comm_factory.binding_for_target(conn, tid)
        if binding is not None:
            op_key = body.get('op_key')
            if not op_key:
                raise ValueError('受管委印目标开机需要办理号 op_key')
            grams = body.get('grams')
            if grams is None and body.get('qty') is not None:
                # 兼容原口径：整千克数可直接换算
                qf = float(body['qty'])
                if abs(qf * 1000 - round(qf * 1000)) > 1e-9:
                    raise ValueError('受管委印目标开机须用正整数克 grams')
                grams = int(round(qf * 1000))
            # 规范化后再比对办理号内容（grams/qty 两种传法同内容等价）
            body = dict(body)
            body['grams'] = grams
            replayed = comm_factory.replay_print(conn, op_key)
            if replayed is not None:
                from .comm.crypto import digest as _digest
                if replayed['request_hash'] != _digest(body):
                    raise Conflict(
                        '办理号 %s 已用于不同内容，拒绝办理' % op_key)
                import json as _json
                return replayed['status'], _json.loads(replayed['response'])
            # 份额预检（不写数据；真正扣减与本地事实同事务落库）
            comm_plan = comm_factory.prepare_managed_print(conn, tid, grams)
            qty = grams / 1000.0
        else:
            qty = float(body.get('qty', 0))
    else:
        qty = float(body.get('qty', 0))

    r = _active_recipe(conn, tid)
    if not r:
        raise Conflict('目标 %s 未签出有效配方，不能开机' % tid)
    printed = _printed_qty(conn, tid)
    remaining = t['qty'] - printed
    if qty <= 0 or qty > remaining + 1e-9:
        raise ValueError('开机数量须为正且不超过未印余量 %.6f' % remaining)
    qty = min(qty, remaining)
    ikw = json.loads(r['ink_weights'])
    net = _get_net(conn, wo['net_id'])
    inks = json.loads(net['inks'])
    ink_used = {inks[k]: r6(qty * ikw[k]) for k in range(3)}
    ts = _now()
    cur = conn.execute(
        "INSERT INTO prints(wo_id,target_id,recipe_id,qty,ink_used,created)"
        " VALUES(?,?,?,?,?,?)",
        (wo_id, tid, r['id'], qty, J(ink_used), ts))
    pid = cur.lastrowid
    # locked -> consumed（按批逐笔扣；6 位小数尾差夹紧在已印事实上）
    _consume_locked(conn, r['id'], inks, ikw, qty, wo_id, tid, pid)
    # 印完后释放浮点尾差级别的残余锁料
    if remaining - qty <= 1e-9:
        conn.execute(
            "UPDATE allocations SET state='released' WHERE recipe_id=?"
            " AND state='locked' AND qty < 1e-6", (r['id'],))
    result = {'print_id': pid, 'target_id': tid, 'qty': r6(qty),
              'ink_used': ink_used,
              'work_order': get_work_order(conn, wo_id)[1]}
    # 受管目标：实印回执、墨耗（上面的核销）与份额扣减同一事务生效
    if comm_plan is not None:
        order_id, parts = comm_plan
        _, receipt = comm_factory.managed_print_record(
            conn, op_key, body, order_id, tid, pid, body['grams'], parts)
        result['commission'] = receipt
    return 200, result


# ---------------------------------------------------------------------------
# 撤测 / 重测 / 换批
# ---------------------------------------------------------------------------

def _recipes_using_points(conn, net_id, pids):
    """该网上用到这些测量点的有效配方（仅未印余量>0 的需要处理）。"""
    marks = ','.join('?' * len(pids))
    rows = all_(conn,
                "SELECT r.* FROM recipes r JOIN work_orders w ON r.wo_id=w.id "
                "WHERE w.net_id=? AND r.state='active' AND "
                "(r.p1 IN (%s) OR r.p2 IN (%s) OR r.p3 IN (%s))"
                % (marks, marks, marks),
                (net_id, *pids, *pids, *pids))
    out = []
    for r in rows:
        t = _get_target(conn, r['target_id'])
        if t['qty'] - _printed_qty(conn, t['id']) > 1e-9:
            out.append(r)
    return out


def _resolve_pending(conn, wo_id, kind):
    """重签某工单当前所有待重签目标（未印余量>0 且无有效配方）。"""
    wo = _get_wo(conn, wo_id)
    todo = []
    for t in all_(conn, "SELECT * FROM targets WHERE wo_id=? ORDER BY id", (wo_id,)):
        if t['qty'] - _printed_qty(conn, t['id']) <= 1e-9:
            continue
        if not _active_recipe(conn, t['id']):
            todo.append(t)
    if todo:
        return _solve_targets(conn, wo, todo, kind)
    return None


def retract_points(conn, net_id, body):
    """局部撤测：只撤掉失去证明的未印配方，能重新分配的继续放行。"""
    _get_net(conn, net_id)
    pids = [int(p) for p in body.get('point_ids', [])]
    if not pids:
        raise ValueError('需要 point_ids')
    for pid in pids:
        p = one(conn, "SELECT * FROM points WHERE id=? AND net_id=?", (pid, net_id))
        if not p:
            raise NotFound('控制点不存在: %s' % pid)
        conn.execute("UPDATE points SET state='retracted', updated=? WHERE id=?",
                     (_now(), pid))
    affected_wos = set()
    for r in _recipes_using_points(conn, net_id, pids):
        _release_recipe(conn, r['id'], '控制点撤测，原测量证明失效')
        affected_wos.add(r['wo_id'])
    reports = []
    for wo_id in sorted(affected_wos):
        rep = _resolve_pending(conn, wo_id, 'retract_points')
        if rep:
            reports.append(rep)
    return 200, {'retracted_points': pids, 'reports': reports}


def remeasure_points(conn, net_id, body):
    """重测：更新测量值（撤测点可被重测复活）。

    1) 用到这些点的有效配方：按新测量重算插值盒，仍落入目标盒的
       更新余量继续放行，否则撤销进入待重签；
    2) 该网所有工单的待重签目标按新测量尝试重签。
    """
    _get_net(conn, net_id)
    updates = body.get('points')
    if not isinstance(updates, list) or not updates:
        raise ValueError('需要 points 数组')
    ts = _now()
    pids = []
    for u in updates:
        pid = int(u['id'])
        p = one(conn, "SELECT * FROM points WHERE id=? AND net_id=?", (pid, net_id))
        if not p:
            raise NotFound('控制点不存在: %s' % pid)
        lab = [float(v) for v in u['lab']]
        em, ep = _parse_err(u)
        conn.execute(
            "UPDATE points SET lab=?, err_minus=?, err_plus=?, state='active',"
            " version=version+1, updated=? WHERE id=?",
            (J(lab), J(em), J(ep), ts, pid))
        pids.append(pid)
    # 1) 重验有效配方
    pts = _active_points(conn, net_id)
    for r in _recipes_using_points(conn, net_id, pids):
        t = _get_target(conn, r['target_id'])
        p = [pts[r['p1']], pts[r['p2']], pts[r['p3']]]
        w = (r['w1'], r['w2'], r['w3'])
        lo, hi = _interp_box(p, w)
        t_lo, t_hi = json.loads(t['box_lo']), json.loads(t['box_hi'])
        if all(lo[c] >= t_lo[c] - 1e-9 and hi[c] <= t_hi[c] + 1e-9
               for c in range(3)):
            margins = {'lo': [r6(lo[c] - t_lo[c]) for c in range(3)],
                       'hi': [r6(t_hi[c] - hi[c]) for c in range(3)]}
            margins['min'] = r6(min(margins['lo'] + margins['hi']))
            conn.execute(
                "UPDATE recipes SET box_lo=?, box_hi=?, margins=? WHERE id=?",
                (J([r6(v) for v in lo]), J([r6(v) for v in hi]),
                 J(margins), r['id']))
        else:
            _release_recipe(conn, r['id'], '重测后原插值误差盒超出目标盒')
    # 2) 该网所有工单尝试重签待重签目标
    reports = []
    wo_ids = [r['id'] for r in all_(
        conn, "SELECT id FROM work_orders WHERE net_id=? ORDER BY id", (net_id,))]
    for wo_id in wo_ids:
        rep = _resolve_pending(conn, wo_id, 'remeasure')
        if rep:
            reports.append(rep)
    return 200, {'remeasured_points': pids, 'reports': reports}


def retract_batch(conn, batch_id):
    """局部换批/撤批：未消耗的锁料尽量转移到其他 open 批；
    转移不足的未印配方撤销重签；已耗（已印）部分作为事实保留。"""
    b = _get_batch(conn, batch_id)
    if b['status'] == 'retracted':
        raise Conflict('供料批已是撤批状态')
    short_recipes = set()
    rows = all_(conn,
                "SELECT * FROM allocations WHERE batch_id=? AND state='locked'"
                " ORDER BY id", (batch_id,))
    for a in rows:
        need = a['qty']
        for ob in all_(conn,
                       "SELECT * FROM batches WHERE ink=? AND status='open'"
                       " AND id!=? ORDER BY id", (a['ink'], batch_id)):
            if need <= 1e-9:
                break
            free = ob['qty'] - _batch_used(conn, ob['id'])
            take = min(max(free, 0.0), need)
            if take > 1e-12:
                conn.execute(
                    "INSERT INTO allocations(recipe_id,wo_id,target_id,batch_id,"
                    " ink,qty,state) VALUES(?,?,?,?,?,?,'locked')",
                    (a['recipe_id'], a['wo_id'], a['target_id'], ob['id'],
                     a['ink'], take))
                need -= take
        conn.execute("UPDATE allocations SET state='released' WHERE id=?", (a['id'],))
        if need > 1e-9:
            short_recipes.add(a['recipe_id'])
    conn.execute("UPDATE batches SET status='retracted' WHERE id=?", (batch_id,))
    affected_wos = set()
    for rid in sorted(short_recipes):
        r = one(conn, "SELECT * FROM recipes WHERE id=?", (rid,))
        if r and r['state'] == 'active':
            _release_recipe(conn, rid, '供料批撤回且替代批锁料不足')
            affected_wos.add(r['wo_id'])
    reports = []
    for wo_id in sorted(affected_wos):
        rep = _resolve_pending(conn, wo_id, 'batch_retract')
        if rep:
            reports.append(rep)
    return 200, {'retracted_batch': batch_id,
                 'underfunded_recipes': sorted(short_recipes),
                 'reports': reports}


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def get_work_order(conn, wo_id):
    wo = _get_wo(conn, wo_id)
    net = _get_net(conn, wo['net_id'])
    inks = json.loads(net['inks'])
    rep_row = one(conn,
                  "SELECT * FROM reports WHERE wo_id=? ORDER BY id DESC LIMIT 1",
                  (wo_id,))
    report = json.loads(rep_row['data']) if rep_row else None
    fail_reason = {}
    if report:
        for f in report.get('failed', []):
            fail_reason[f['target_id']] = f

    targets = []
    tot_printed = 0.0
    for t in all_(conn, "SELECT * FROM targets WHERE wo_id=? ORDER BY id", (wo_id,)):
        printed = _printed_qty(conn, t['id'])
        tot_printed += printed
        remaining = t['qty'] - printed
        r = _active_recipe(conn, t['id'])
        item = {
            'id': t['id'], 'name': t['name'],
            'box': {'lo': json.loads(t['box_lo']), 'hi': json.loads(t['box_hi'])},
            'qty': r6(t['qty']),
            'printed_qty': r6(printed),          # 已印
            'pending_qty': r6(max(remaining, 0.0)) if not r else 0.0,  # 待重签量
        }
        if remaining <= 1e-9:
            item['state'] = '已印完成'
        elif r:
            item['state'] = '部分已印' if printed > 1e-9 else '已锁未印'
        else:
            item['state'] = '待重签'
            f = fail_reason.get(t['id'])
            if f:
                item['reason'] = f['reason']
                if f.get('detail'):
                    item['reason_detail'] = f['detail']
                if f.get('best_margin') is not None:
                    item['best_margin'] = f['best_margin']
        if r:
            locked = {}
            for a in all_(conn,
                          "SELECT ink, SUM(qty) AS q FROM allocations "
                          "WHERE recipe_id=? AND state='locked' GROUP BY ink",
                          (r['id'],)):
                locked[a['ink']] = r6(a['q'])
            adopted = []
            for pid in (r['p1'], r['p2'], r['p3']):
                prow = one(conn, "SELECT * FROM points WHERE id=?", (pid,))
                pd = _point_dict(prow)
                adopted.append({
                    'id': pid, 'state': prow['state'], 'version': prow['version'],
                    'lab': pd['lab'], 'err_box': {'lo': [r6(v) for v in pd['lo']],
                                                  'hi': [r6(v) for v in pd['hi']]}})
            item['recipe'] = {
                'id': r['id'], 'triangle_id': r['tri_id'],
                'points': [r['p1'], r['p2'], r['p3']],
                'weights': [r6(r['w1']), r6(r['w2']), r6(r['w3'])],
                'ink_weights': json.loads(r['ink_weights']),
                'interp_box': {'lo': json.loads(r['box_lo']),
                               'hi': json.loads(r['box_hi'])},
                'margins': json.loads(r['margins']),   # 剩余余量
                'locked_ink': locked,                   # 已锁未印用料
                'adopted_points': adopted,              # 采用的测量
            }
            item['locked_unprinted_qty'] = r6(max(remaining, 0.0))
        prints = [{'print_id': p['id'], 'qty': r6(p['qty']),
                   'ink_used': json.loads(p['ink_used']), 'ts': p['created']}
                  for p in all_(conn,
                                "SELECT * FROM prints WHERE target_id=? ORDER BY id",
                                (t['id'],))]
        if prints:
            item['prints'] = prints
        targets.append(item)

    ink_locked, ink_consumed = {}, {}
    for a in all_(conn,
                  "SELECT ink, state, SUM(qty) AS q FROM allocations "
                  "WHERE wo_id=? AND state IN ('locked','consumed') GROUP BY ink, state",
                  (wo_id,)):
        (ink_locked if a['state'] == 'locked' else ink_consumed)[a['ink']] = r6(a['q'])
    if tot_printed <= 1e-9:
        wo_state = '待生产'
    elif all(t['state'] == '已印完成' for t in targets):
        wo_state = '全部已印'
    else:
        wo_state = '生产中'
    return 200, {
        'id': wo['id'], 'name': wo['name'], 'net_id': wo['net_id'],
        'state': wo_state, 'targets': targets,
        'ink': {'locked': ink_locked, 'consumed': ink_consumed,
                'available_now': {k: r6(v) for k, v in _availability(conn).items()}},
        'last_report': report,
    }


def list_work_orders(conn):
    return 200, {'work_orders': [
        {'id': r['id'], 'name': r['name'], 'net_id': r['net_id']}
        for r in all_(conn, "SELECT * FROM work_orders ORDER BY id")]}


def list_nets(conn):
    return 200, {'nets': [
        {'id': r['id'], 'name': r['name'], 'paper': r['paper'],
         'press': r['press'], 'inks': json.loads(r['inks'])}
        for r in all_(conn, "SELECT * FROM nets ORDER BY id")]}
