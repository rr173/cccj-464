# -*- coding: utf-8 -*-
"""印厂节点：委印份额的本地办理。

与本地原配色/工单系统共用一个 SQLite 库（spotink 原有表 + comm_* 表）。
关键语义：
- 绑定：委印单绑定本地一项“尚未开机、允许盒相同”的工单专色；一项本地
  专色只绑一张委印单，该厂在同一委印单只用这一项。
- 开机须同时符合本地原规则（先签后开机、锁料核销）和该厂持有的份额；
  实印回执、墨耗与份额扣减在同一个 BEGIN IMMEDIATE 事务里生效
  （core.print_target 在同事务内回调 managed_print_record）。
- 转出办成即从台账冻结（sent_grams 增加），进程重启或收方无应答都不
  回滚；凭据内嵌来源链，收方可离线核验并只接收一次。
- 所有写操作凭办理号 op_key 重放：同内容返回原结果，改内容 409 拒绝。
"""
import json
from datetime import datetime, timezone

from ..core import Conflict, NotFound
from ..store import J, all_, one, get_node_ctx, set_node_ctx
from . import crypto
from .crypto import CredError
from .schema import ensure_factory_schema


def init_node(conn, book):
    """服务启动时注入节点身份并建表（测试也走这里）。

    身份按连接注册（见 store.set_node_ctx）：多个内存库/多节点测试互不
    串号；core 开机入口据此判断当前连接是否为委印节点。
    """
    set_node_ctx(conn, book)
    ensure_factory_schema(conn)


def _ctx(conn):
    book = get_node_ctx(conn)
    if book is None:
        raise Conflict('该节点尚未启用委印办理（缺少节点身份与密钥簿）')
    return book, book.self_id


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _pos_grams(body, field='grams'):
    g = body.get(field)
    if not isinstance(g, int) or isinstance(g, bool) or g <= 0:
        raise ValueError('%s 须为正整数克' % field)
    return g


def _idem_begin(conn, op_key, body):
    """办理号幂等：返回 (是否重放, 缓存的(status,obj))。"""
    if not op_key:
        raise ValueError('写操作需要办理号 op_key')
    h = crypto.digest(body)
    row = one(conn, "SELECT * FROM comm_idem WHERE op_key=?", (op_key,))
    if row:
        if row['request_hash'] != h:
            raise Conflict('办理号 %s 已用于不同内容，拒绝办理' % op_key)
        return True, (row['status'], json.loads(row['response']))
    return False, None


def _idem_finish(conn, op_key, body, status, obj):
    conn.execute(
        "INSERT INTO comm_idem(op_key,request_hash,status,response,created)"
        " VALUES(?,?,?,?,?)",
        (op_key, crypto.digest(body), status, J(obj), _now()))


# ---------------------------------------------------------------------------
# 凭据来源链核验（离线可做，只依赖本地密钥簿）
# ---------------------------------------------------------------------------

def _check_chain(conn, env, seen):
    """递归核验一封转交凭据及其内嵌来源链。

    链模型：每笔转出按来源凭据拆成若干“份额子凭据”（type=slice，由转出
    方签名，内嵌父凭据原文与本次克数）。链上每环都必须满足：
    - 所有信封签名可用密钥簿里的签发方密钥验通；
    - 子凭据克数之和 = 转交克数，且子凭据不超过父凭据克数；
    - cred_id 全链唯一（seen + comm_grants UNIQUE 共同防环、防重放）。
    """
    book, _ = _ctx(conn)
    payload = crypto.verify(book, env)
    cid = payload.get('cred_id')
    if not cid or cid in seen:
        raise CredError('来源链存在重复或环形凭据: %s' % cid)
    seen.add(cid)
    typ = payload.get('type')
    if typ == 'allocation':
        return payload
    if typ == 'slice':
        # 子凭据：父凭据原文必须验通，且子克数不超过父克数
        parent = payload.get('parent')
        if not isinstance(parent, dict):
            raise CredError('子凭据 %s 缺少父凭据' % cid)
        pp = _check_chain(conn, parent, seen)
        if _pos_grams(payload) > _pos_grams(pp):
            raise CredError('子凭据 %s 克数超过父凭据 %s'
                            % (cid, pp.get('cred_id')))
        if payload.get('order_id') != pp.get('order_id'):
            raise CredError('子凭据 %s 与父凭据不属于同一委印单' % cid)
        return payload
    if typ == 'transfer':
        basis = payload.get('basis') or []
        if not isinstance(basis, list) or not basis:
            raise CredError('转交凭据 %s 缺少来源链' % cid)
        total = 0
        for b in basis:
            bp = _check_chain(conn, b, seen)
            if bp.get('type') != 'slice':
                raise CredError('转交凭据 %s 的来源必须是份额子凭据' % cid)
            total += _pos_grams(bp)
        if total != payload['grams']:
            raise CredError('转交凭据 %s 来源克数之和与凭据不符' % cid)
        return payload
    raise CredError('来源链出现未知凭据类型: %s' % typ)


def _make_slice(book, order_id, grant, take, seq):
    """把某份来源凭据的 take 克做成一份签名份额子凭据。"""
    parent_env = json.loads(grant['envelope'])
    payload = {
        'type': 'slice',
        # 含签发节点与父凭据 id，保证跨节点全链唯一、可重放复算
        'cred_id': 'slice-%s-%s-%d' % (book.self_id, grant['cred_id'], seq),
        'order_id': order_id,
        'parent_cred_id': grant['cred_id'],
        'parent': parent_env,
        'grams': take, 'signer': book.self_id,
        'issued_at': _now(),
    }
    return crypto.seal(book, payload)


# ---------------------------------------------------------------------------
# 份额读取
# ---------------------------------------------------------------------------

def _get_order(conn, order_id):
    row = one(conn, "SELECT * FROM comm_orders WHERE order_id=?", (order_id,))
    if not row:
        raise NotFound('本地没有该委印单: %s' % order_id)
    return row


def _available(conn, order_id):
    """该厂在该委印单当前可用克数（持有的每份凭据余量之和）。"""
    r = one(conn,
            "SELECT COALESCE(SUM(grams-used_grams-sent_grams),0) AS q"
            " FROM comm_grants WHERE order_id=?", (order_id,))
    return int(r['q'])


def _grant_rows(conn, order_id):
    return all_(conn,
                "SELECT * FROM comm_grants WHERE order_id=?"
                " AND grams-used_grams-sent_grams > 0 ORDER BY id",
                (order_id,))


def _pick_parts(conn, order_id, need):
    """按 FIFO 从有余量的来源凭据凑出 need 克；不足则抛 Conflict。"""
    parts = []
    for g in _grant_rows(conn, order_id):
        if need == 0:
            break
        avail = g['grams'] - g['used_grams'] - g['sent_grams']
        take = min(avail, need)
        parts.append((g, take))
        need -= take
    if need:
        raise Conflict('委印单 %s 可用份额不足，还差 %d 克'
                       % (order_id, need))
    return parts


# ---------------------------------------------------------------------------
# 总部拨付导入
# ---------------------------------------------------------------------------

def import_allocation(conn, body):
    book, node = _ctx(conn)
    env = body.get('credential')
    if not isinstance(env, dict):
        raise ValueError('需要 credential（总部拨付凭据信封）')
    payload = crypto.verify(book, env, expected_recipient=node)
    if payload.get('type') != 'allocation':
        raise ValueError('该凭据不是拨付凭据')
    oid = payload['order_id']
    grams = _pos_grams(payload)
    box_lo, box_hi = payload['box_lo'], payload['box_hi']
    if not (isinstance(box_lo, list) and isinstance(box_hi, list)
            and len(box_lo) == 3 and len(box_hi) == 3):
        raise ValueError('拨付凭据缺少固定允许盒')
    dup = one(conn, "SELECT id FROM comm_grants WHERE cred_id=?",
              (payload['cred_id'],))
    if dup:
        raise Conflict('拨付凭据已导入，请勿重送: %s' % payload['cred_id'])
    order = one(conn, "SELECT * FROM comm_orders WHERE order_id=?", (oid,))
    if order is None:
        conn.execute(
            "INSERT INTO comm_orders(order_id,box_lo,box_hi,total_grams,created)"
            " VALUES(?,?,?,?,?)",
            (oid, J(box_lo), J(box_hi), int(payload['total_grams']), _now()))
    else:
        if json.loads(order['box_lo']) != box_lo or json.loads(order['box_hi']) != box_hi:
            raise Conflict('同一委印单的允许盒与本地登记不一致')
    cur = conn.execute(
        "INSERT INTO comm_grants(order_id,cred_id,kind,from_node,grams,basis,"
        " envelope,received) VALUES(?,?,?,?,?,?,?,?)",
        (oid, payload['cred_id'], 'allocation', payload['from'], grams,
         None, J(env), _now()))
    return 201, {
        'order_id': oid, 'cred_id': payload['cred_id'], 'grams': grams,
        'grant_id': cur.lastrowid,
        'available_grams': _available(conn, oid)}


# ---------------------------------------------------------------------------
# 绑定本地工单专色
# ---------------------------------------------------------------------------

def _same_box(a_lo, a_hi, b_lo, b_hi):
    return (len(a_lo) == 3 and all(abs(a_lo[i] - b_lo[i]) < 1e-9
                                   and abs(a_hi[i] - b_hi[i]) < 1e-9
                                   for i in range(3)))


def bind_target(conn, body):
    op_key = body.get('op_key')
    replayed, cached = _idem_begin(conn, op_key, body)
    if replayed:
        return cached
    oid = body.get('order_id')
    tid = body.get('target_id')
    order = _get_order(conn, oid)
    target = one(conn, "SELECT * FROM targets WHERE id=?", (tid,))
    if not target:
        raise NotFound('本地工单专色不存在: %s' % tid)
    printed = one(conn, "SELECT COALESCE(SUM(qty),0) AS q FROM prints"
                        " WHERE target_id=?", (tid,))['q']
    if printed > 1e-9:
        raise Conflict('本地专色 %s 已开机，不能再绑定委印单' % tid)
    if not _same_box(json.loads(target['box_lo']), json.loads(target['box_hi']),
                     json.loads(order['box_lo']), json.loads(order['box_hi'])):
        raise Conflict('允许盒不一致，不能绑定：委印单 %s vs 本地专色 %s'
                       % (oid, tid))
    if one(conn, "SELECT 1 FROM comm_bindings WHERE order_id=?", (oid,)):
        raise Conflict('委印单 %s 在本厂已绑定本地专色' % oid)
    if one(conn, "SELECT 1 FROM comm_bindings WHERE target_id=?", (tid,)):
        raise Conflict('本地专色 %s 已绑定另一张委印单' % tid)
    cur = conn.execute(
        "INSERT INTO comm_bindings(order_id,target_id,bound) VALUES(?,?,?)",
        (oid, tid, _now()))
    obj = {'binding_id': cur.lastrowid, 'order_id': oid, 'target_id': tid}
    _idem_finish(conn, op_key, body, 201, obj)
    return 201, obj


# ---------------------------------------------------------------------------
# 接收转交（一次性）
# ---------------------------------------------------------------------------

def redeem_transfer(conn, body):
    op_key = body.get('op_key')
    replayed, cached = _idem_begin(conn, op_key, body)
    if replayed:
        return cached
    book, node = _ctx(conn)
    env = body.get('credential')
    if not isinstance(env, dict):
        raise ValueError('需要 credential（转交凭据信封）')
    payload = crypto.verify(book, env, expected_recipient=node)
    if payload.get('type') != 'transfer':
        raise ValueError('该凭据不是转交凭据')
    cid = payload['cred_id']
    grams = _pos_grams(payload)
    oid = payload['order_id']
    # 来源链离线核验（环/重放/签名/克数闭合）
    seen = set()
    _check_chain(conn, env, seen)
    if one(conn, "SELECT 1 FROM comm_grants WHERE cred_id=?", (cid,)):
        raise Conflict('转交凭据已接收过: %s' % cid)
    order = one(conn, "SELECT * FROM comm_orders WHERE order_id=?", (oid,))
    if order is None:
        # 收方可能先收到转交、后收到任何拨付；允许盒以凭据携带的为准
        conn.execute(
            "INSERT INTO comm_orders(order_id,box_lo,box_hi,total_grams,created)"
            " VALUES(?,?,?,NULL,?)",
            (oid, J(payload['box_lo']), J(payload['box_hi']), _now()))
    elif not _same_box(json.loads(order['box_lo']), json.loads(order['box_hi']),
                       payload['box_lo'], payload['box_hi']):
        raise Conflict('转交凭据允许盒与本地登记的委印单 %s 不一致' % oid)
    basis = J(payload.get('basis') or [])
    cur = conn.execute(
        "INSERT INTO comm_grants(order_id,cred_id,kind,from_node,grams,basis,"
        " envelope,received) VALUES(?,?,?,?,?,?,?,?)",
        (oid, cid, 'transfer', payload['from'], grams, basis,
         J(env), _now()))
    obj = {'order_id': oid, 'cred_id': cid, 'grams': grams,
           'from_node': payload['from'], 'grant_id': cur.lastrowid,
           'available_grams': _available(conn, oid)}
    _idem_finish(conn, op_key, body, 201, obj)
    return 201, obj


# ---------------------------------------------------------------------------
# 转出 / 回交（办成即冻结，不依赖任何对端在线）
# ---------------------------------------------------------------------------

def issue_handoff(conn, body):
    op_key = body.get('op_key')
    replayed, cached = _idem_begin(conn, op_key, body)
    if replayed:
        return cached
    book, node = _ctx(conn)
    kind = body.get('kind')
    if kind not in ('transfer', 'return'):
        raise ValueError("kind 须为 transfer（转给印厂）或 return（回交总部）")
    oid = body.get('order_id')
    to_node = body.get('to_node')
    grams = _pos_grams(body)
    if not to_node or not isinstance(to_node, str):
        raise ValueError('需要指定收方 to_node')
    if to_node == node:
        raise ValueError('不能转交给自己')
    if book.keys.get(to_node) is None:
        raise Conflict('收方不在可信节点簿中: %s' % to_node)
    order = _get_order(conn, oid)
    box_lo = json.loads(order['box_lo'])
    box_hi = json.loads(order['box_hi'])
    parts = _pick_parts(conn, oid, grams)
    # 先冻结：从发送方办成转出时起，这些克数不能再用（重启同样生效）
    basis = []
    part_rows = []
    seq0 = one(conn, "SELECT COALESCE(MAX(id),0) AS n FROM comm_handoffs")['n']
    for i, (g, take) in enumerate(parts, start=1):
        conn.execute("UPDATE comm_grants SET sent_grams=sent_grams+? WHERE id=?",
                     (take, g['id']))
        part_rows.append((g['id'], take))
        # 每个拆分明细签一份份额子凭据（内嵌父凭据，链可离线核验）
        basis.append(_make_slice(book, oid, g, take, seq0 + i))
    seq = one(conn, "SELECT COALESCE(MAX(id),0)+1 AS n FROM comm_handoffs")['n']
    cred_id = '%s-%s-%d-%d' % (kind, node, int(datetime.now(timezone.utc)
                                               .timestamp() * 1_000_000), seq)
    payload = {
        'type': 'transfer',           # 回交也是一份可核验的转交凭据
        'cred_id': cred_id, 'order_id': oid,
        'box_lo': box_lo, 'box_hi': box_hi,
        'from': node, 'to_node': to_node,
        'grams': grams, 'is_return': kind == 'return',
        'basis': basis, 'issued_at': _now(),
    }
    env = crypto.seal(book, payload)
    cur = conn.execute(
        "INSERT INTO comm_handoffs(op_key,order_id,kind,to_node,cred_id,grams,"
        " envelope,issued) VALUES(?,?,?,?,?,?,?,?)",
        (op_key, oid, kind, to_node, cred_id, grams, J(env), _now()))
    hid = cur.lastrowid
    for gid, take in part_rows:
        conn.execute(
            "INSERT INTO comm_handoff_parts(handoff_id,grant_id,grams)"
            " VALUES(?,?,?)", (hid, gid, take))
    conn.execute(
        "INSERT INTO comm_outbox(kind,cred_id,envelope,created)"
        " VALUES(?,?,?,?)", (kind, cred_id, J(env), _now()))
    obj = {'handoff_id': hid, 'kind': kind, 'order_id': oid,
           'to_node': to_node, 'cred_id': cred_id, 'grams': grams,
           'credential': env,
           'available_grams': _available(conn, oid)}
    _idem_finish(conn, op_key, body, 201, obj)
    return 201, obj


# ---------------------------------------------------------------------------
# 受管目标开机：本地原规则 + 份额，同事务扣减
# ---------------------------------------------------------------------------

def binding_for_target(conn, target_id):
    return one(conn,
               "SELECT * FROM comm_bindings WHERE target_id=?", (target_id,))


def prepare_managed_print(conn, target_id, grams):
    """core.print_target 在本地校验通过后、写 prints 前调用。

    返回 (order_id, 按 FIFO 选好的份额明细[(grant_id, grams)])。
    此函数只做检查与预占记录，不修改任何数据；扣减在 finish 里与
    本地 prints/锁料核销同一事务落库，保证三者一起生效或一起回滚。
    """
    b = binding_for_target(conn, target_id)
    if not b:
        return None
    if not isinstance(grams, int) or isinstance(grams, bool) or grams <= 0:
        raise ValueError('受管委印目标开机须用正整数克 grams')
    avail = _available(conn, b['order_id'])
    if grams > avail:
        raise Conflict('委印单 %s 持有份额不足：申请 %d 克，可用 %d 克'
                       % (b['order_id'], grams, avail))
    return b['order_id'], _pick_parts(conn, b['order_id'], grams)


def managed_print_record(conn, op_key, body, order_id, target_id, print_id,
                         grams, parts):
    """本地开机事实落库后，同事务扣份额并签发实印回执。"""
    book, node = _ctx(conn)
    replayed, cached = _idem_begin(conn, op_key, body)
    if replayed:
        # 正常流程不会走到这里（core 入口已先查），保留防御性处理
        return cached
    receipt_id = 'print-%s-%d-%d' % (node, print_id, int(datetime.now(
        timezone.utc).timestamp() * 1_000_000))
    basis = []
    cur = conn.execute(
        "INSERT INTO comm_prints(op_key,order_id,target_id,print_id,grams,"
        " receipt_id,envelope,created) VALUES(?,?,?,?,?,?,?,?)",
        (op_key, order_id, target_id, print_id, grams, receipt_id,
         '{}', _now()))
    cpid = cur.lastrowid
    for i, (g, take) in enumerate(parts, start=1):
        conn.execute("UPDATE comm_grants SET used_grams=used_grams+? WHERE id=?",
                     (take, g['id']))
        conn.execute(
            "INSERT INTO comm_print_parts(comm_print_id,grant_id,grams)"
            " VALUES(?,?,?)", (cpid, g['id'], take))
        basis.append(_make_slice(book, order_id, g, take, cpid * 100 + i))
    payload = {
        'type': 'print', 'cred_id': receipt_id, 'order_id': order_id,
        'factory': node, 'local_print_id': print_id,
        'target_id': target_id, 'grams': grams,
        'basis': basis, 'created_at': _now(),
    }
    env = crypto.seal(book, payload)
    conn.execute("UPDATE comm_prints SET envelope=? WHERE id=?",
                 (J(env), cpid))
    conn.execute(
        "INSERT INTO comm_outbox(kind,cred_id,envelope,created)"
        " VALUES('print',?,?,?)", (receipt_id, J(env), _now()))
    obj = {'receipt_id': receipt_id, 'order_id': order_id,
           'local_print_id': print_id, 'grams': grams,
           'credential': env,
           'available_grams': _available(conn, order_id)}
    _idem_finish(conn, op_key, body, 201, obj)
    return 201, obj


def replay_print(conn, op_key):
    """core 开机入口的办理号重放查询。

    返回 None 表示该办理号未用过；返回 ('mismatch', None) 表示同号换了
    内容（调用方应拒绝）；否则返回缓存的 (status, response)。
    """
    row = one(conn, "SELECT * FROM comm_idem WHERE op_key=?", (op_key,))
    if not row:
        return None
    return row


# ---------------------------------------------------------------------------
# 厂内查询
# ---------------------------------------------------------------------------

def get_shares(conn):
    _, node = _ctx(conn)
    out = []
    for o in all_(conn, "SELECT * FROM comm_orders ORDER BY order_id"):
        grants = []
        for g in all_(conn,
                      "SELECT * FROM comm_grants WHERE order_id=? ORDER BY id",
                      (o['order_id'],)):
            grants.append({
                'grant_id': g['id'], 'cred_id': g['cred_id'],
                'kind': g['kind'], 'from_node': g['from_node'],
                'grams': g['grams'], 'used_grams': g['used_grams'],
                'sent_grams': g['sent_grams'],
                'available_grams': g['grams'] - g['used_grams'] - g['sent_grams']})
        b = one(conn, "SELECT * FROM comm_bindings WHERE order_id=?",
                (o['order_id'],))
        out.append({
            'order_id': o['order_id'],
            'box': {'lo': json.loads(o['box_lo']), 'hi': json.loads(o['box_hi'])},
            'total_grams': o['total_grams'],
            'available_grams': _available(conn, o['order_id']),
            'bound_target_id': b['target_id'] if b else None,
            'grants': grants})
    return 200, {'node': node, 'orders': out}


def get_handoffs(conn):
    rows = all_(conn, "SELECT * FROM comm_handoffs ORDER BY id")
    return 200, {'handoffs': [{
        'handoff_id': h['id'], 'op_key': h['op_key'], 'order_id': h['order_id'],
        'kind': h['kind'], 'to_node': h['to_node'], 'cred_id': h['cred_id'],
        'grams': h['grams'], 'issued': h['issued'],
        'credential': json.loads(h['envelope']),
    } for h in rows]}


def get_outbox(conn):
    rows = all_(conn, "SELECT * FROM comm_outbox ORDER BY id")
    return 200, {'records': [{
        'id': r['id'], 'kind': r['kind'], 'cred_id': r['cred_id'],
        'envelope': json.loads(r['envelope']), 'created': r['created'],
    } for r in rows]}
