# -*- coding: utf-8 -*-
"""总部节点：委印单登记、拨付与核账。

总部独立运行、独立数据库，通过“凭据信封”被动接收各厂迟到、乱序或重送
的记录（拨付回执其实由总部自己签发；转交/回交/实印由印厂签发）。

核账规则（任何一份克数不能同时实印、回收或被另一厂使用）：
- 每份凭据在 hq_grants 记一行，按来源行记账；再转出/实印/回收都落到
  具体来源行的 sent_grams/used_grams/returned_grams，写入前校验余量；
- 依据未齐（引用的来源凭据总部尚未收到、或仍是待核查状态）的记录
  置 pending；依据补齐后的每次摄入都会自动重放全部 pending 续办；
- 实印核实后写入只增不改的 hq_prints，永久计入已印；
- 回交核实后生成持有人为总部的可再拨行，后续拨付从可再拨池出量。
"""
import json
from datetime import datetime, timezone

from ..core import Conflict, NotFound
from ..store import J, all_, one, get_node_ctx, set_node_ctx
from . import crypto
from .crypto import CredError
from .schema import ensure_hq_schema


def init_node(conn, book):
    set_node_ctx(conn, book)
    ensure_hq_schema(conn)


def _ctx(conn):
    book = get_node_ctx(conn)
    if book is None:
        raise Conflict('总部节点尚未启用核账（缺少节点身份与密钥簿）')
    return book, book.self_id


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _pos_grams(payload, field='grams'):
    g = payload.get(field)
    if not isinstance(g, int) or isinstance(g, bool) or g <= 0:
        raise ValueError('%s 须为正整数克' % field)
    return g


def _idem_begin(conn, op_key, body):
    if not op_key:
        raise ValueError('写操作需要办理号 op_key')
    h = crypto.digest(body)
    row = one(conn, "SELECT * FROM hq_idem WHERE op_key=?", (op_key,))
    if row:
        if row['request_hash'] != h:
            raise Conflict('办理号 %s 已用于不同内容，拒绝办理' % op_key)
        return True, (row['status'], json.loads(row['response']))
    return False, None


def _idem_finish(conn, op_key, body, status, obj):
    conn.execute(
        "INSERT INTO hq_idem(op_key,request_hash,status,response,created)"
        " VALUES(?,?,?,?,?)",
        (op_key, crypto.digest(body), status, J(obj), _now()))


# ---------------------------------------------------------------------------
# 委印单与拨付
# ---------------------------------------------------------------------------

def _parse_box(body):
    if 'box_lo' in body and 'box_hi' in body:
        lo = [float(v) for v in body['box_lo']]
        hi = [float(v) for v in body['box_hi']]
    elif 'center' in body and 'tol' in body:
        c = [float(v) for v in body['center']]
        tol = body['tol']
        tol = [float(tol)] * 3 if isinstance(tol, (int, float)) \
            else [float(v) for v in tol]
        lo = [c[i] - tol[i] for i in range(3)]
        hi = [c[i] + tol[i] for i in range(3)]
    else:
        raise ValueError('需要 box_lo/box_hi 或 center/tol 定义固定允许盒')
    if len(lo) != 3 or any(lo[i] > hi[i] for i in range(3)):
        raise ValueError('允许盒须为 3 通道且下界<=上界')
    return lo, hi


def create_order(conn, body):
    op_key = body.get('op_key')
    replayed, cached = _idem_begin(conn, op_key, body)
    if replayed:
        return cached
    total = _pos_grams(body, 'total_grams')
    lo, hi = _parse_box(body)
    cur = conn.execute(
        "INSERT INTO hq_orders(name,box_lo,box_hi,total_grams,op_key,created)"
        " VALUES(?,?,?,?,?,?)",
        (body.get('name') or '未命名委印单', J(lo), J(hi), total,
         op_key, _now()))
    oid = cur.lastrowid
    obj = {'order_id': oid, 'name': body.get('name') or '未命名委印单',
           'box_lo': lo, 'box_hi': hi, 'total_grams': total,
           'reallocatable_grams': 0, 'allocated_grams': 0,
           'confirmed_printed_grams': 0, 'outstanding_grams': 0}
    _idem_finish(conn, op_key, body, 201, obj)
    return 201, obj


def _order_balances(conn, oid):
    # 可再拨池 = 订单尚未拨出的量 + 已回交且总部仍持有的量。
    # 恒等式：总量 = 未拨出 + 在途（各厂持有未印未交）+ 已确认实印
    #          + 总部回收持有；因此未拨出 = 总量 - 在途 - 实印 - 回收。
    order = one(conn, "SELECT total_grams FROM hq_orders WHERE order_id=?",
                (oid,))
    total = int(order['total_grams'])
    r = one(conn,
            "SELECT COALESCE(SUM(grams-used_grams-sent_grams-returned_grams),0)"
            " AS q FROM hq_grants WHERE order_id=? AND holder='hq'", (oid,))
    hq_held = int(r['q'])
    r = one(conn,
            "SELECT COALESCE(SUM(grams-returned_grams-used_grams-sent_grams),0)"
            " AS q FROM hq_grants WHERE order_id=? AND holder!='hq'", (oid,))
    outstanding = int(r['q'])
    r = one(conn, "SELECT COALESCE(SUM(grams),0) AS q FROM hq_prints"
                  " WHERE order_id=?", (oid,))
    printed = int(r['q'])
    # 恒等式：总量 = 未拨出 + 在途 + 已确认实印 + 总部回收持有
    unissued = total - outstanding - printed - hq_held
    # 可再拨 = 从未拨出的部分 + 已回交由总部持有的部分
    return unissued + hq_held, outstanding, printed


def allocate(conn, body):
    op_key = body.get('op_key')
    replayed, cached = _idem_begin(conn, op_key, body)
    if replayed:
        return cached
    book, node = _ctx(conn)
    oid = body.get('order_id')
    factory = body.get('factory')
    grams = _pos_grams(body)
    order = one(conn, "SELECT * FROM hq_orders WHERE order_id=?", (oid,))
    if not order:
        raise NotFound('委印单不存在: %s' % oid)
    if not factory or book.keys.get(factory) is None:
        raise Conflict('收方印厂不在可信节点簿中: %s' % factory)
    realloc, outstanding, printed = _order_balances(conn, oid)
    # 可再拨池 = 持有人为总部且未再动用的克数（回收核实后进入此池）
    if grams > realloc:
        raise Conflict(
            '可再拨量不足：申请 %d 克，当前可再拨 %d 克（总量 %d，已确认实印 %d，'
            '在途 %d）' % (grams, realloc, order['total_grams'], printed, outstanding))
    seq = one(conn, "SELECT COALESCE(MAX(id),0)+1 AS n FROM hq_grants")['n']
    cred_id = 'alloc-hq-%d-%d' % (oid, seq)
    payload = {
        'type': 'allocation', 'cred_id': cred_id, 'order_id': oid,
        'box_lo': json.loads(order['box_lo']),
        'box_hi': json.loads(order['box_hi']),
        'total_grams': order['total_grams'],
        'from': node, 'to_node': factory,
        'grams': grams, 'issued_at': _now(),
    }
    env = crypto.seal(book, payload)
    conn.execute(
        "INSERT INTO hq_grants(order_id,cred_id,kind,from_node,holder,grams,"
        " envelope,verified) VALUES(?,?,?,?,?,?,?,?)",
        (oid, cred_id, 'allocation', None, factory, grams, J(env), _now()))
    obj = {'order_id': oid, 'factory': factory, 'grams': grams,
           'cred_id': cred_id, 'credential': env,
           'reallocatable_grams': realloc - grams}
    _idem_finish(conn, op_key, body, 201, obj)
    return 201, obj


# ---------------------------------------------------------------------------
# 记录摄入（乱序/迟到/重送；依据未齐挂起，补齐续办）
# ---------------------------------------------------------------------------

def _store_event(conn, uid, cred_id, kind, envelope, status, note):
    conn.execute(
        "INSERT INTO hq_events(event_uid,cred_id,kind,envelope,status,note,"
        " received,processed) VALUES(?,?,?,?,?,?,?,?)",
        (uid, cred_id, kind, J(envelope), status, note, _now(),
         _now() if status != 'pending' else None))


def _grant_for_cred(conn, oid, cred_id):
    return one(conn, "SELECT * FROM hq_grants WHERE order_id=? AND cred_id=?",
               (oid, cred_id))


def _resolve_basis(conn, book, oid, basis, holder):
    """核实一组份额子凭据，映射到总部台账上的父凭据行与本次克数。

    返回 None 表示依据未齐（挂起）；发现双花/持有人不符则抛 Conflict。
    每个子凭据由实际动用份额的厂签名，父凭据原文内嵌，逐封验签。
    """
    if not basis:
        raise Conflict('缺少合法的份额来源链')
    out, total = [], 0
    for b in basis:
        bp = crypto.verify(book, b)
        if bp.get('type') != 'slice':
            raise Conflict('来源 %s 不是份额子凭据' % bp.get('cred_id'))
        if bp.get('order_id') != oid:
            raise Conflict('来源 %s 不属于委印单 %s'
                           % (bp.get('cred_id'), oid))
        parent_env = bp.get('parent')
        pp = crypto.verify(book, parent_env)
        g = _grant_for_cred(conn, oid, pp['cred_id'])
        if g is None:
            return None                                 # 父凭据未到 → 挂起
        if g['holder'] != holder:
            raise Conflict('来源 %s 的持有人与动用方 %s 不一致'
                           % (pp['cred_id'], holder))
        bg = _pos_grams(bp)
        if bg > _pos_grams(pp):
            raise Conflict('子凭据 %s 克数超过父凭据 %s'
                           % (bp['cred_id'], pp['cred_id']))
        avail = g['grams'] - g['used_grams'] - g['sent_grams'] - g['returned_grams']
        if bg > avail:
            raise Conflict('来源 %s 余量不足（需 %d，余 %d），'
                           '同一份额不能重复使用'
                           % (pp['cred_id'], bg, avail))
        out.append((g, bg))
        total += bg
    return out, total


def _apply_transfer(conn, payload, envelope, is_return):
    """核实一笔转交/回交。返回 None 表示依据未齐（挂起），否则返回说明。"""
    book, node = _ctx(conn)
    oid = payload['order_id']
    cred_id = payload['cred_id']
    grams = _pos_grams(payload)
    if not one(conn, "SELECT 1 FROM hq_orders WHERE order_id=?", (oid,)):
        raise NotFound('委印单不存在: %s（随记录登记的依据不足）' % oid)
    resolved = _resolve_basis(conn, book, oid,
                              payload.get('basis'), payload['from'])
    if resolved is None:
        return None                                    # 依据未齐 → 挂起
    src_rows, total = resolved
    if total != grams:
        raise Conflict('转交凭据 %s 来源克数之和（%d）与凭据（%d）不符'
                       % (cred_id, total, grams))
    kind = 'return' if is_return else 'transfer'
    holder = node if is_return else payload['to_node']
    if not is_return and book.keys.get(payload['to_node']) is None:
        raise Conflict('收方印厂不在可信节点簿中: %s' % payload['to_node'])
    for g, take in src_rows:
        if is_return:
            conn.execute(
                "UPDATE hq_grants SET returned_grams=returned_grams+? WHERE id=?",
                (take, g['id']))
        else:
            conn.execute(
                "UPDATE hq_grants SET sent_grams=sent_grams+? WHERE id=?",
                (take, g['id']))
    conn.execute(
        "INSERT INTO hq_grants(order_id,cred_id,kind,from_node,holder,grams,"
        " envelope,verified) VALUES(?,?,?, ?,?,?,?,?)",
        (oid, cred_id, kind, payload['from'], holder, grams,
         J(envelope), _now()))
    return {'cred_id': cred_id, 'kind': kind, 'order_id': oid,
            'from_node': payload['from'], 'holder': holder, 'grams': grams}


def _apply_print(conn, payload, envelope):
    book, _ = _ctx(conn)
    oid = payload['order_id']
    cred_id = payload['cred_id']
    grams = _pos_grams(payload)
    factory = payload['factory']
    if not one(conn, "SELECT 1 FROM hq_orders WHERE order_id=?", (oid,)):
        raise NotFound('委印单不存在: %s' % oid)
    resolved = _resolve_basis(conn, book, oid,
                              payload.get('basis'), factory)
    if resolved is None:
        return None
    src_rows, total = resolved
    if total != grams:
        raise Conflict('实印回执 %s 来源克数之和（%d）与实印（%d）不符'
                       % (cred_id, total, grams))
    for g, take in src_rows:
        conn.execute(
            "UPDATE hq_grants SET used_grams=used_grams+? WHERE id=?",
            (take, g['id']))
    conn.execute(
        "INSERT INTO hq_prints(order_id,cred_id,factory,local_print_id,grams,"
        " envelope,verified) VALUES(?,?,?,?,?,?,?)",
        (oid, cred_id, factory, int(payload['local_print_id']), grams,
         J(envelope), _now()))
    return {'cred_id': cred_id, 'kind': 'print', 'order_id': oid,
            'factory': factory,
            'local_print_id': int(payload['local_print_id']), 'grams': grams}


def _process_one(conn, env):
    """核实单封凭据。返回 (status, note, detail)。"""
    book, _ = _ctx(conn)
    payload = crypto.verify(book, env)
    typ = payload.get('type')
    cred_id = payload.get('cred_id')
    if not cred_id:
        raise CredError('凭据缺少 cred_id')
    if typ == 'allocation':
        # 总部自己签发的拨付：签名验通即可，登记（正常由 allocate 已写入）
        if payload.get('to_node') is None:
            raise CredError('拨付凭据缺少收方')
        existing = _grant_for_cred(conn, payload['order_id'], cred_id)
        if existing is not None:
            return 'verified', '拨付凭据已在账', {'cred_id': cred_id}
        conn.execute(
            "INSERT INTO hq_grants(order_id,cred_id,kind,from_node,holder,grams,"
            " envelope,verified) VALUES(?,?,?,?,?,?,?,?)",
            (payload['order_id'], cred_id, 'allocation', None,
             payload['to_node'], _pos_grams(payload), J(env), _now()))
        return 'verified', '拨付凭据补登记', {'cred_id': cred_id}
    if typ == 'transfer':
        detail = _apply_transfer(conn, payload, env,
                                 bool(payload.get('is_return')))
        if detail is None:
            return 'pending', '合法拨付/转交来源尚未到齐，待核查', None
        return 'verified', '回交已核实，份额列为可再拨' \
            if detail['kind'] == 'return' else '转交已核实', detail
    if typ == 'print':
        detail = _apply_print(conn, payload, env)
        if detail is None:
            return 'pending', '实印份额依据尚未到齐，待核查', None
        return 'verified', '实印已确认，永久计入已印', detail
    raise CredError('未知凭据类型: %s' % typ)


def _reprocess_pending(conn):
    """依据补齐后反复重放待核查记录，直到没有新进展（固定点）。"""
    progressed = []
    while True:
        rows = all_(conn,
                    "SELECT * FROM hq_events WHERE status='pending' ORDER BY id")
        moved = False
        for ev in rows:
            env = json.loads(ev['envelope'])
            try:
                status, note, detail = _process_one(conn, env)
            except (CredError, Conflict, NotFound, ValueError) as e:
                status, note, detail = 'rejected', str(e), None
            if status == 'pending':
                continue
            conn.execute(
                "UPDATE hq_events SET status=?, note=?, processed=? WHERE id=?",
                (status, note, _now(), ev['id']))
            moved = True
            if status == 'verified':
                progressed.append({'event_uid': ev['event_uid'],
                                   'cred_id': ev['cred_id'], 'note': note,
                                   'detail': detail})
        if not moved:
            break
    return progressed


def ingest(conn, body):
    """分批接收交接/开机记录：records=[{event_uid?, credential}]。"""
    book, _ = _ctx(conn)
    records = body.get('records')
    if not isinstance(records, list) or not records:
        raise ValueError('需要 records 数组')
    results = []
    for item in records:
        env = item.get('credential') if isinstance(item, dict) else None
        uid = (item.get('event_uid') if isinstance(item, dict) else None)
        if not isinstance(env, dict):
            raise ValueError('每条记录须为 {event_uid?, credential}')
        try:
            payload = crypto.verify(book, env)
            cid = payload.get('cred_id')
        except CredError as e:
            # 签名都过不了的直接拒收，不进入待核查
            results.append({'status': 'rejected', 'note': str(e)})
            continue
        uid = uid or cid
        dup = one(conn, "SELECT * FROM hq_events WHERE event_uid=?", (uid,))
        if dup:
            # 重送：同凭据返回原结论；同 uid 换内容拒绝
            if crypto.digest(json.loads(dup['envelope'])) != crypto.digest(env):
                results.append({'event_uid': uid, 'status': 'rejected',
                                'note': '同一事件号重送了不同内容，拒绝'})
                continue
            results.append({'event_uid': uid, 'cred_id': cid,
                            'status': dup['status'],
                            'note': '重送，沿用原结论: ' + (dup['note'] or '')})
            continue
        try:
            status, note, detail = _process_one(conn, env)
        except (CredError, Conflict, ValueError) as e:
            status, note, detail = 'rejected', str(e), None
        except NotFound as e:
            status, note, detail = 'pending', str(e), None
        _store_event(conn, uid, cid, payload.get('type'), env, status, note)
        results.append({'event_uid': uid, 'cred_id': cid, 'status': status,
                        'note': note, 'detail': detail})
    # 任一新记录落库后，尝试把所有待核查记录继续办理
    progressed = _reprocess_pending(conn)
    return 200, {'results': results, 'reprocessed': progressed}


def reprocess(conn):
    progressed = _reprocess_pending(conn)
    return 200, {'reprocessed': progressed,
                 'pending': list_pending(conn)[1]['records']}


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def list_pending(conn):
    rows = all_(conn, "SELECT * FROM hq_events WHERE status='pending' ORDER BY id")
    return 200, {'records': [{
        'event_uid': r['event_uid'], 'cred_id': r['cred_id'],
        'kind': r['kind'], 'note': r['note'], 'received': r['received'],
    } for r in rows]}


def list_events(conn):
    rows = all_(conn, "SELECT * FROM hq_events ORDER BY id")
    return 200, {'events': [{
        'event_uid': r['event_uid'], 'cred_id': r['cred_id'],
        'kind': r['kind'], 'status': r['status'], 'note': r['note'],
        'received': r['received'], 'processed': r['processed'],
    } for r in rows]}


def get_order(conn, oid):
    order = one(conn, "SELECT * FROM hq_orders WHERE order_id=?", (oid,))
    if not order:
        raise NotFound('委印单不存在: %s' % oid)
    realloc, outstanding, printed = _order_balances(conn, oid)
    grants = []
    for g in all_(conn,
                  "SELECT * FROM hq_grants WHERE order_id=? ORDER BY id", (oid,)):
        grants.append({
            'cred_id': g['cred_id'], 'kind': g['kind'],
            'from_node': g['from_node'], 'holder': g['holder'],
            'grams': g['grams'], 'used_grams': g['used_grams'],
            'sent_grams': g['sent_grams'],
            'returned_grams': g['returned_grams'],
            'available_grams': g['grams'] - g['used_grams']
            - g['sent_grams'] - g['returned_grams']})
    prints = [{'cred_id': p['cred_id'], 'factory': p['factory'],
               'local_print_id': p['local_print_id'], 'grams': p['grams'],
               'verified': p['verified']}
              for p in all_(conn,
                            "SELECT * FROM hq_prints WHERE order_id=? ORDER BY id",
                            (oid,))]
    alloc_total = one(conn,
                      "SELECT COALESCE(SUM(grams) FILTER (WHERE kind='allocation'),0)"
                      " AS q FROM hq_grants WHERE order_id=?", (oid,))['q']
    return 200, {
        'order_id': oid, 'name': order['name'],
        'box': {'lo': json.loads(order['box_lo']),
                'hi': json.loads(order['box_hi'])},
        'total_grams': order['total_grams'],
        'confirmed_printed_grams': printed,      # 已确认实印
        'outstanding_grams': outstanding,        # 已拨但未确认实印/收回
        'reallocatable_grams': realloc,          # 可再拨
        'gross_allocated_grams': int(alloc_total),
        'pending_records': list_pending(conn)[1]['records'],
        'confirmed_prints': prints,              # 各笔已确认实印的厂与本地回执
        'grants': grants,
    }


def list_orders(conn):
    rows = all_(conn, "SELECT order_id FROM hq_orders ORDER BY order_id")
    out = []
    for r in rows:
        st, obj = get_order(conn, r['order_id'])
        out.append({k: obj[k] for k in
                    ('order_id', 'name', 'total_grams',
                     'confirmed_printed_grams', 'outstanding_grams',
                     'reallocatable_grams')})
    return 200, {'orders': out}
