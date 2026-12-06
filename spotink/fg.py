# -*- coding: utf-8 -*-
"""成品隔离与出货召回（finished goods, fg_*）。

与原有签到/开机/委印共用同一个 SQLite 库，但只读开机事实（prints），
不改动用墨（allocations）与委印份额（comm_*）——原开机记录照常记账。

核心约束：
- 入库：按本地开机回执 prints.id 登记实点成品张数；一张回执只入一次；
  生成唯一包号的纸包，张号按出机顺序 1..N。
- 重装：所选旧包必须全部未发货、未被出货单占用；输出包按实际叠放顺序
  登记从旧包取出的连续张号段（段内顺序保持，首尾都含）。一次重装必须
  用完所有选中旧包、每张恰好出现一次；旧包退出库存，新包用新包号。
- 问题/隔离：问题按已入库回执 + 原始张号范围登记。当前包（在库或被
  待发单占用）只要含其中一张就整包扣住；重装后按新包实际所含张号重判。
  命中待发单任包 -> 该单作废并释放整单所占的包；已确认发货保留。
- 召回：按一条或多条问题记录（可重叠）列出当前受影响包及其包内问题
  张号段、历史出货单/收件方/受影响包与张数；同一张只计一次。
- 性能：所有张号都用连续段表达，办理/查询只按段运算，不按总张数展开。
- 幂等：所有新写操作带办理号 op_key；同号同内容返回原结果，改内容 409。
  每个 HTTP 请求在 server 的 BEGIN IMMEDIATE 事务内执行，失败整体回滚。
"""
import json
import uuid
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone

from .core import Conflict, NotFound
from .store import J, all_, one
from .comm.crypto import digest


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


@contextmanager
def _atomic(conn, name='fg_op'):
    """单次办理的原子边界：出错回滚到办理前，不留半成品。

    HTTP 层本就每请求一个 BEGIN IMMEDIATE；这里再套一层 SAVEPOINT，
    让直接调核心函数（测试/脚本、自动提交连接）时也具备同样的原子性。
    """
    conn.execute("SAVEPOINT %s" % name)
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK TO SAVEPOINT %s" % name)
        conn.execute("RELEASE SAVEPOINT %s" % name)
        raise
    else:
        conn.execute("RELEASE SAVEPOINT %s" % name)


def _mutation(fn):
    def wrapper(conn, *args, **kwargs):
        with _atomic(conn):
            return fn(conn, *args, **kwargs)
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


# ---------------------------------------------------------------------------
# 小工具：整数、区间合并、办理号幂等
# ---------------------------------------------------------------------------

def _int(v, name):
    if not isinstance(v, int) or isinstance(v, bool):
        raise ValueError('%s 须为整数' % name)
    return v


def _merge(ivs):
    """合并闭区间 [(a,b,...)]；相邻区间也合并。返回 [[a,b],...]。"""
    if not ivs:
        return []
    ivs = sorted((a, b) for a, b in ivs)
    out = [[ivs[0][0], ivs[0][1]]]
    for a, b in ivs[1:]:
        if a <= out[-1][1] + 1:
            if b > out[-1][1]:
                out[-1][1] = b
        else:
            out.append([a, b])
    return out


def _material(body, **extra):
    m = dict(body) if isinstance(body, dict) else {}
    m.update(extra)
    return m


def _idem_begin(conn, op_key, material):
    if not op_key or not isinstance(op_key, str):
        raise ValueError('写操作需要办理号 op_key')
    h = digest(material)
    row = one(conn, "SELECT * FROM fg_idem WHERE op_key=?", (op_key,))
    if row:
        if row['request_hash'] != h:
            raise Conflict('办理号 %s 已用于不同内容，拒绝办理' % op_key)
        return True, (row['status'], json.loads(row['response']))
    return False, None


def _idem_finish(conn, op_key, material, status, obj):
    conn.execute(
        "INSERT INTO fg_idem(op_key,request_hash,status,response,created)"
        " VALUES(?,?,?,?,?)",
        (op_key, digest(material), status, J(obj), _now()))


# ---------------------------------------------------------------------------
# 包件读取与按段命中计算
# ---------------------------------------------------------------------------

def _create_package(conn, sheets, origin):
    """生成唯一包号纸包，返回 package_id。"""
    tmp = 'TMP-%s' % uuid.uuid4().hex
    cur = conn.execute(
        "INSERT INTO fg_packages(package_no,sheets,state,origin,created)"
        " VALUES(?,?,?,?,?)", (tmp, sheets, 'in_stock', origin, _now()))
    pid = cur.lastrowid
    conn.execute("UPDATE fg_packages SET package_no=? WHERE id=?",
                 ('PKG-%06d' % pid, pid))
    return pid


def _segments(conn, package_id):
    return all_(conn,
                "SELECT * FROM fg_segments WHERE package_id=?"
                " ORDER BY local_start, id", (package_id,))


def _problem_intervals(conn):
    """全库问题原始张号区间：{print_id: 合并后的 [(start,end,...)]}。"""
    d = defaultdict(list)
    for r in all_(conn,
                  "SELECT print_id, origin_start, origin_end FROM fg_problems"
                  " ORDER BY id"):
        d[r['print_id']].append((r['origin_start'], r['origin_end']))
    return {k: _merge(v) for k, v in d.items()}


def _segments_hit(segs, probs):
    """按连续段计算某包含有的问题张号（不逐张展开）。

    返回包内问题张号段（local_ranges）、对应各回执的原始张号段
    （origin_ranges）与去重后的受影响张数。
    """
    local, by_print = [], defaultdict(list)
    for s in segs:
        for a, b in probs.get(s['print_id'], []):
            lo = max(a, s['origin_start'])
            hi = min(b, s['origin_end'])
            if lo > hi:
                continue
            la = s['local_start'] + (lo - s['origin_start'])
            lb = s['local_start'] + (hi - s['origin_start'])
            local.append((la, lb))
            by_print[s['print_id']].append((lo, hi))
    merged_local = _merge(local)
    origin = []
    for pid in sorted(by_print):
        for a, b in _merge(by_print[pid]):
            origin.append({'print_id': pid, 'start': a, 'end': b})
    affected = sum(b - a + 1 for a, b in merged_local)
    return {
        'held': affected > 0,
        'affected_sheets': affected,
        'problem_local_ranges': [{'start': a, 'end': b}
                                 for a, b in merged_local],
        'problem_origin_ranges': origin,
    }


def _package_brief(conn, p, probs=None):
    probs = probs if probs is not None else _problem_intervals(conn)
    segs = _segments(conn, p['id'])
    hit = _segments_hit(segs, probs)
    return {
        'package_id': p['id'], 'package_no': p['package_no'],
        'sheets': p['sheets'], 'state': p['state'],
        'origin': p['origin'], 'shipment_id': p['shipment_id'],
        'current': p['state'] in ('in_stock', 'reserved'),
        'held': bool(hit['held']) and p['state'] != 'repacked',
        'affected_sheets': hit['affected_sheets'],
        'problem_local_ranges': hit['problem_local_ranges'],
        'problem_origin_ranges': hit['problem_origin_ranges'],
    }


def _package_detail(conn, p, probs=None):
    obj = _package_brief(conn, p, probs)
    obj['segments'] = [{
        'local_start': s['local_start'], 'local_end': s['local_end'],
        'print_id': s['print_id'],
        'origin_start': s['origin_start'], 'origin_end': s['origin_end'],
        'src_package_id': s['src_package_id'],
    } for s in _segments(conn, p['id'])]
    return obj


def _get_package(conn, pid):
    p = one(conn, "SELECT * FROM fg_packages WHERE id=?", (pid,))
    if not p:
        raise NotFound('纸包不存在: %s' % pid)
    return p


def _shipment_brief(conn, sh):
    return {
        'shipment_id': sh['id'], 'op_key': sh['op_key'],
        'recipient': sh['recipient'], 'state': sh['state'],
        'created': sh['created'], 'confirmed': sh['confirmed'],
        'voided': sh['voided'], 'void_reason': sh['void_reason'],
    }


def _shipment_packages(conn, sid):
    return all_(conn,
                "SELECT * FROM fg_shipment_packages WHERE shipment_id=?"
                " ORDER BY id", (sid,))


# ---------------------------------------------------------------------------
# 入库
# ---------------------------------------------------------------------------

@_mutation
def register_intake(conn, body):
    op_key = body.get('op_key')
    replayed, cached = _idem_begin(conn, op_key, _material(body))
    if replayed:
        return cached
    print_id = _int(body.get('print_id'), 'print_id')
    sheets = _int(body.get('counted_sheets'), 'counted_sheets')
    if sheets <= 0:
        raise ValueError('实点成品张数须为正整数')
    pr = one(conn, "SELECT * FROM prints WHERE id=?", (print_id,))
    if not pr:
        raise NotFound('本地开机回执不存在: %s' % print_id)
    if one(conn, "SELECT 1 FROM fg_intakes WHERE print_id=?", (print_id,)):
        raise Conflict('开机回执 %s 已入库，每张回执只能入库一次' % print_id)
    pid = _create_package(conn, sheets, 'intake')
    conn.execute(
        "INSERT INTO fg_segments(package_id,local_start,local_end,print_id,"
        " origin_start,origin_end,src_package_id,created)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (pid, 1, sheets, print_id, 1, sheets, None, _now()))
    cur = conn.execute(
        "INSERT INTO fg_intakes(print_id,counted_sheets,package_id,op_key,"
        " created) VALUES(?,?,?,?,?)",
        (print_id, sheets, pid, op_key, _now()))
    conn.execute("UPDATE fg_packages SET intake_id=? WHERE id=?",
                 (cur.lastrowid, pid))
    obj = {
        'intake_id': cur.lastrowid, 'print_id': print_id,
        'counted_sheets': sheets, 'wo_id': pr['wo_id'],
        'target_id': pr['target_id'],
        'package': _package_detail(conn, _get_package(conn, pid)),
    }
    _idem_finish(conn, op_key, _material(body), 201, obj)
    return 201, obj


def list_intakes(conn):
    rows = all_(conn, "SELECT * FROM fg_intakes ORDER BY id")
    return 200, {'intakes': [{
        'intake_id': r['id'], 'print_id': r['print_id'],
        'counted_sheets': r['counted_sheets'], 'package_id': r['package_id'],
        'op_key': r['op_key'], 'created': r['created'],
    } for r in rows]}


# ---------------------------------------------------------------------------
# 重装
# ---------------------------------------------------------------------------

def _check_coverage(conn, pid, intervals, sheets):
    """旧包 pid 的取纸区间必须恰好覆盖 1..sheets 各一次。"""
    cur = 1
    for a, b in sorted(intervals):
        if a > cur:
            raise Conflict('旧包 %s 张号 %d..%d 未被取用（每张必须恰好出现一次）'
                           % (pid, cur, a - 1))
        if a < cur:
            raise Conflict('旧包 %s 张号 %d 被重复取用' % (pid, a))
        cur = b + 1
    if cur != sheets + 1:
        raise Conflict('旧包 %s 未用完：只取到 %d，共 %d 张'
                       % (pid, cur - 1, sheets))


@_mutation
def repack(conn, body):
    op_key = body.get('op_key')
    replayed, cached = _idem_begin(conn, op_key, _material(body))
    if replayed:
        return cached

    raw_ids = body.get('package_ids') or body.get('inputs')
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ValueError('需要 package_ids（选中的旧包）数组')
    ids = [_int(v, 'package_id') for v in raw_ids]
    if len(set(ids)) != len(ids):
        raise ValueError('选中的旧包不能重复')
    id_set = set(ids)
    src = {}
    for pid in ids:
        p = _get_package(conn, pid)
        if p['state'] != 'in_stock' or p['shipment_id'] is not None:
            raise Conflict('纸包 %s 已发货或被出货单占用，不能重装'
                           % p['package_no'])
        src[pid] = p

    outputs = body.get('outputs') or body.get('packages')
    if not isinstance(outputs, list) or not outputs:
        raise ValueError('需要 outputs 数组（每个新包按实际叠放顺序给出取纸段）')
    specs, coverage = [], defaultdict(list)
    for oi, out in enumerate(outputs):
        if not isinstance(out, dict):
            raise ValueError('第 %d 个新包须为对象' % (oi + 1,))
        segs = out.get('segments')
        if not isinstance(segs, list) or not segs:
            raise ValueError('第 %d 个新包需要非空 segments 数组' % (oi + 1,))
        parsed = []
        for sg in segs:
            if not isinstance(sg, dict):
                raise ValueError('取纸段须为对象')
            pid = _int(sg.get('package_id'), 'package_id')
            a = _int(sg.get('start'), 'start')
            b = _int(sg.get('end'), 'end')
            if pid not in id_set:
                raise ValueError('只能从本次选中的旧包取纸: %s' % pid)
            p = src[pid]
            if a < 1 or b > p['sheets'] or a > b:
                raise ValueError('旧包 %s 取纸段 %d..%d 超出 1..%d 或首尾颠倒'
                                 % (p['package_no'], a, b, p['sheets']))
            coverage[pid].append((a, b))
            parsed.append((pid, a, b))
        specs.append(parsed)

    # 一次重装必须用完所有选中旧包，每张恰好出现一次（也即不允许漏包）
    if set(coverage) != id_set:
        raise Conflict('一次重装必须用完所有选中旧包')
    for pid in ids:
        _check_coverage(conn, pid, coverage[pid], src[pid]['sheets'])

    created = []
    for parsed in specs:
        total = sum(b - a + 1 for _pid, a, b in parsed)
        newpid = _create_package(conn, total, 'repack')
        local = 1
        for pid, a, b in parsed:
            for s in _segments(conn, pid):
                lo = max(a, s['local_start'])
                hi = min(b, s['local_end'])
                if lo > hi:
                    continue
                o_start = s['origin_start'] + (lo - s['local_start'])
                o_end = s['origin_start'] + (hi - s['local_start'])
                n = hi - lo + 1
                conn.execute(
                    "INSERT INTO fg_segments(package_id,local_start,local_end,"
                    " print_id,origin_start,origin_end,src_package_id,created)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (newpid, local, local + n - 1, s['print_id'],
                     o_start, o_end, pid, _now()))
                local += n
        if local - 1 != total:
            raise Conflict('重装段映射不闭合')
        created.append(newpid)

    cur = conn.execute(
        "INSERT INTO fg_repacks(op_key,created) VALUES(?,?)",
        (op_key, _now()))
    rep_id = cur.lastrowid
    for pid in ids:
        conn.execute(
            "INSERT INTO fg_repack_inputs(repack_id,package_id) VALUES(?,?)",
            (rep_id, pid))
        conn.execute(
            "UPDATE fg_packages SET state='repacked', repack_id=? WHERE id=?",
            (rep_id, pid))
    for newpid in created:
        conn.execute("UPDATE fg_packages SET repack_id=? WHERE id=?",
                     (rep_id, newpid))

    probs = _problem_intervals(conn)
    obj = {
        'repack_id': rep_id,
        'input_packages': [{
            'package_id': pid, 'package_no': src[pid]['package_no'],
            'sheets': src[pid]['sheets'], 'state': 'repacked',
        } for pid in ids],
        'new_packages': [_package_detail(conn, _get_package(conn, i), probs)
                         for i in created],
        'new_package_ids': created,
    }
    _idem_finish(conn, op_key, _material(body), 201, obj)
    return 201, obj


def list_repacks(conn):
    rows = all_(conn, "SELECT * FROM fg_repacks ORDER BY id")
    return 200, {'repacks': [{
        'repack_id': r['id'], 'op_key': r['op_key'], 'created': r['created'],
        'input_packages': [
            x['package_id'] for x in all_(
                conn, "SELECT * FROM fg_repack_inputs WHERE repack_id=?"
                " ORDER BY id", (r['id'],))],
        'new_packages': [
            x['id'] for x in all_(
                conn, "SELECT id FROM fg_packages WHERE repack_id=?"
                " AND origin='repack' ORDER BY id", (r['id'],))],
    } for r in rows]}


# ---------------------------------------------------------------------------
# 出货单：占包 / 确认出货
# ---------------------------------------------------------------------------

@_mutation
def create_shipment(conn, body):
    op_key = body.get('op_key')
    replayed, cached = _idem_begin(conn, op_key, _material(body))
    if replayed:
        return cached
    recipient = body.get('recipient')
    if not recipient or not isinstance(recipient, str):
        raise ValueError('出货单需要收件方 recipient')
    raw_ids = body.get('package_ids')
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ValueError('出货单需要 package_ids 数组')
    ids = [_int(v, 'package_id') for v in raw_ids]
    if len(set(ids)) != len(ids):
        raise ValueError('同一出货单不能重复选包')
    probs = _problem_intervals(conn)
    pkgs = []
    for pid in ids:
        p = _get_package(conn, pid)
        if p['state'] != 'in_stock' or p['shipment_id'] is not None:
            raise Conflict('纸包 %s 已被占用或已发货，不能占包'
                           % p['package_no'])
        hit = _segments_hit(_segments(conn, pid), probs)
        if hit['held']:
            raise Conflict('纸包 %s 含问题纸张（%d 张），不能占包或发货'
                           % (p['package_no'], hit['affected_sheets']))
        pkgs.append(p)

    cur = conn.execute(
        "INSERT INTO fg_shipments(op_key,recipient,state,created)"
        " VALUES(?,?,?,?)", (op_key, recipient, 'pending', _now()))
    sid = cur.lastrowid
    for p in pkgs:
        conn.execute(
            "INSERT INTO fg_shipment_packages(shipment_id,package_id,"
            " package_no,sheets) VALUES(?,?,?,?)",
            (sid, p['id'], p['package_no'], p['sheets']))
        conn.execute(
            "UPDATE fg_packages SET state='reserved', shipment_id=? WHERE id=?",
            (sid, p['id']))
    obj = {
        'shipment': _shipment_brief(conn, one(
            conn, "SELECT * FROM fg_shipments WHERE id=?", (sid,))),
        'packages': [{
            'package_id': p['id'], 'package_no': p['package_no'],
            'sheets': p['sheets'],
        } for p in pkgs],
        'total_sheets': sum(p['sheets'] for p in pkgs),
    }
    _idem_finish(conn, op_key, _material(body), 201, obj)
    return 201, obj


@_mutation
def confirm_shipment(conn, sid, body):
    sid = _int(sid, 'shipment_id')
    op_key = body.get('op_key')
    material = _material(body, shipment_id=sid)
    replayed, cached = _idem_begin(conn, op_key, material)
    if replayed:
        return cached
    sh = one(conn, "SELECT * FROM fg_shipments WHERE id=?", (sid,))
    if not sh:
        raise NotFound('出货单不存在: %s' % sid)
    if sh['state'] == 'void':
        raise Conflict('出货单 %s 已作废（%s），不能出货' % (sid, sh['void_reason']))
    if sh['state'] != 'pending':
        raise Conflict('出货单 %s 已不是待发状态: %s' % (sid, sh['state']))
    probs = _problem_intervals(conn)
    pkgs = []
    for r in _shipment_packages(conn, sid):
        p = one(conn, "SELECT * FROM fg_packages WHERE id=?",
                (r['package_id'],))
        if p is None or p['state'] != 'reserved' or p['shipment_id'] != sid:
            raise Conflict('出货单 %s 的包 %s 已不在占用状态'
                           % (sid, r['package_no']))
        hit = _segments_hit(_segments(conn, p['id']), probs)
        if hit['held']:
            raise Conflict('纸包 %s 含问题纸张（%d 张），不能确认出货'
                           % (p['package_no'], hit['affected_sheets']))
        pkgs.append(p)
    ts = _now()
    for p in pkgs:
        conn.execute(
            "UPDATE fg_packages SET state='shipped', shipment_id=? WHERE id=?",
            (sid, p['id']))
    conn.execute(
        "UPDATE fg_shipments SET state='shipped', confirmed=? WHERE id=?",
        (ts, sid))
    obj = {
        'shipment': _shipment_brief(conn, one(
            conn, "SELECT * FROM fg_shipments WHERE id=?", (sid,))),
        'recipient': sh['recipient'],
        'packages': [{
            'package_id': p['id'], 'package_no': p['package_no'],
            'sheets': p['sheets'],
        } for p in pkgs],
        'total_sheets': sum(p['sheets'] for p in pkgs),
    }
    _idem_finish(conn, op_key, material, 200, obj)
    return 200, obj


def list_shipments(conn):
    rows = all_(conn, "SELECT * FROM fg_shipments ORDER BY id")
    return 200, {'shipments': [
        dict(_shipment_brief(conn, r), packages=[{
            'package_id': x['package_id'], 'package_no': x['package_no'],
            'sheets': x['sheets'],
        } for x in _shipment_packages(conn, r['id'])])
        for r in rows]}


def get_shipment(conn, sid):
    sh = one(conn, "SELECT * FROM fg_shipments WHERE id=?", (sid,))
    if not sh:
        raise NotFound('出货单不存在: %s' % sid)
    return 200, dict(_shipment_brief(conn, sh), packages=[{
        'package_id': x['package_id'], 'package_no': x['package_no'],
        'sheets': x['sheets'],
    } for x in _shipment_packages(conn, sid)])


# ---------------------------------------------------------------------------
# 质检问题登记（整包扣住 / 作废待发单）
# ---------------------------------------------------------------------------

def _void_shipment(conn, sid, reason):
    ts = _now()
    for r in _shipment_packages(conn, sid):
        conn.execute(
            "UPDATE fg_packages SET state='in_stock', shipment_id=NULL"
            " WHERE id=? AND state='reserved' AND shipment_id=?",
            (r['package_id'], sid))
    conn.execute(
        "UPDATE fg_shipments SET state='void', voided=?, void_reason=?"
        " WHERE id=?", (ts, reason, sid))


@_mutation
def add_problem(conn, body):
    op_key = body.get('op_key')
    replayed, cached = _idem_begin(conn, op_key, _material(body))
    if replayed:
        return cached
    print_id = _int(body.get('print_id'), 'print_id')
    start = _int(body.get('start'), 'start')
    end = _int(body.get('end'), 'end')
    intake = one(conn, "SELECT * FROM fg_intakes WHERE print_id=?",
                 (print_id,))
    if not intake:
        raise Conflict('开机回执 %s 尚未入库，不能登记质检问题' % print_id)
    if start < 1 or end > intake['counted_sheets'] or start > end:
        raise ValueError('问题张号范围 %d..%d 超出已入库的 1..%d 或首尾颠倒'
                         % (start, end, intake['counted_sheets']))
    cur = conn.execute(
        "INSERT INTO fg_problems(op_key,print_id,origin_start,origin_end,"
        " note,created) VALUES(?,?,?,?,?,?)",
        (op_key, print_id, start, end, body.get('note'), _now()))
    problem_id = cur.lastrowid

    probs = _problem_intervals(conn)
    held = []
    for p in all_(conn, "SELECT * FROM fg_packages ORDER BY id"):
        if p['state'] not in ('in_stock', 'reserved'):
            continue
        hit = _segments_hit(_segments(conn, p['id']), probs)
        if hit['held']:
            held.append(_package_brief(conn, p, probs))

    voided = []
    for sh in all_(conn, "SELECT * FROM fg_shipments WHERE state='pending'"
                         " ORDER BY id"):
        hit_any = False
        for r in _shipment_packages(conn, sh['id']):
            p = one(conn, "SELECT * FROM fg_packages WHERE id=?",
                    (r['package_id'],))
            if p is None:
                continue
            if _segments_hit(_segments(conn, p['id']), probs)['held']:
                hit_any = True
                break
        if hit_any:
            _void_shipment(conn, sh['id'],
                           '命中质检问题记录 %d（开机 %d 张号 %d..%d）'
                           % (problem_id, print_id, start, end))
            voided.append(_shipment_brief(conn, one(
                conn, "SELECT * FROM fg_shipments WHERE id=?", (sh['id'],))))

    obj = {
        'problem': {
            'problem_id': problem_id, 'print_id': print_id,
            'start': start, 'end': end, 'note': body.get('note'),
            'created': _now(),
        },
        'held_packages': held,
        'voided_shipments': voided,
    }
    _idem_finish(conn, op_key, _material(body), 201, obj)
    return 201, obj


def list_problems(conn):
    rows = all_(conn, "SELECT * FROM fg_problems ORDER BY id")
    return 200, {'problems': [{
        'problem_id': r['id'], 'op_key': r['op_key'],
        'print_id': r['print_id'], 'start': r['origin_start'],
        'end': r['origin_end'], 'note': r['note'], 'created': r['created'],
    } for r in rows]}


# ---------------------------------------------------------------------------
# 召回：按一条或多条问题记录（可重叠）汇总
# ---------------------------------------------------------------------------

def recall(conn, problem_ids):
    """列出当前受影响包 + 历史已出货单/收件方/受影响包与张数。

    同一条问题内/多条问题重叠时按张号区间求并集，同一张只计一次。
    """
    if isinstance(problem_ids, str):
        raw = [x for x in problem_ids.split(',') if x.strip()]
    elif isinstance(problem_ids, list):
        raw = problem_ids
    else:
        raw = []
    ids = []
    for v in raw:
        try:
            ids.append(int(v))
        except (TypeError, ValueError):
            raise ValueError('问题记录号须为整数: %r' % (v,))
    if not ids:
        raise ValueError('至少需要一条问题记录 problem_ids')
    if len(set(ids)) != len(ids):
        ids = sorted(set(ids))
    rows = all_(conn, "SELECT * FROM fg_problems ORDER BY id")
    by_id = {r['id']: r for r in rows}
    for pid in ids:
        if pid not in by_id:
            raise NotFound('质检问题记录不存在: %s' % pid)

    probs = defaultdict(list)
    for pid in ids:
        r = by_id[pid]
        probs[r['print_id']].append((r['origin_start'], r['origin_end']))
    probs = {k: _merge(v) for k, v in probs.items()}

    current = []
    for p in all_(conn, "SELECT * FROM fg_packages ORDER BY id"):
        if p['state'] not in ('in_stock', 'reserved'):
            continue
        hit = _segments_hit(_segments(conn, p['id']), probs)
        if not hit['held']:
            continue
        current.append(dict(
            _package_brief(conn, p, probs),
            problem_local_ranges=hit['problem_local_ranges'],
            problem_origin_ranges=hit['problem_origin_ranges'],
            affected_sheets=hit['affected_sheets']))

    made_shipments = []
    hist_pkg_count = 0
    hist_sheets = 0
    for sh in all_(conn, "SELECT * FROM fg_shipments WHERE state='shipped'"
                         " ORDER BY id"):
        affected, ship_sheets = [], 0
        for r in _shipment_packages(conn, sh['id']):
            p = one(conn, "SELECT * FROM fg_packages WHERE id=?",
                    (r['package_id'],))
            if p is None:
                continue
            hit = _segments_hit(_segments(conn, p['id']), probs)
            if not hit['held']:
                continue
            ship_sheets += hit['affected_sheets']
            hist_pkg_count += 1
            affected.append({
                'package_id': p['id'], 'package_no': p['package_no'],
                'sheets': p['sheets'],
                'affected_sheets': hit['affected_sheets'],
                'problem_local_ranges': hit['problem_local_ranges'],
                'problem_origin_ranges': hit['problem_origin_ranges'],
            })
        if not affected:
            continue
        hist_sheets += ship_sheets
        made_shipments.append({
            'shipment_id': sh['id'], 'recipient': sh['recipient'],
            'confirmed': sh['confirmed'],
            'packages': affected,
            'affected_packages': len(affected),
            'affected_sheets': ship_sheets,
        })

    cur_sheets = sum(x['affected_sheets'] for x in current)
    return 200, {
        'problem_ids': ids,
        'problems': [{
            'problem_id': pid,
            'print_id': by_id[pid]['print_id'],
            'start': by_id[pid]['origin_start'],
            'end': by_id[pid]['origin_end'], 'note': by_id[pid]['note'],
        } for pid in ids],
        'current_packages': current,
        'shipments': made_shipments,
        'totals': {
            'current_affected_packages': len(current),
            'current_affected_sheets': cur_sheets,
            'shipment_affected_packages': hist_pkg_count,
            'shipment_affected_sheets': hist_sheets,
            # 当前在库与历史已发货的是不重叠的实物，直接相加即去重后总数；
            # 多条问题记录的重叠已在每个包内按张号区间求并集。
            'distinct_affected_sheets': cur_sheets + hist_sheets,
        },
    }


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def list_packages(conn):
    probs = _problem_intervals(conn)
    rows = all_(conn, "SELECT * FROM fg_packages ORDER BY id")
    return 200, {'packages': [_package_brief(conn, p, probs) for p in rows]}


def get_package(conn, pid):
    return 200, _package_detail(conn, _get_package(conn, pid))


# ---------------------------------------------------------------------------
# 库存与隔离总览
# ---------------------------------------------------------------------------

def get_inventory(conn):
    """在库/占包/已发货/已重装各多少包与张，问题包当前扣住多少。"""
    probs = _problem_intervals(conn)
    by_state = {}
    held_now = 0
    held_sheets = 0
    for p in all_(conn, "SELECT * FROM fg_packages ORDER BY id"):
        b = by_state.setdefault(
            p['state'], {'packages': 0, 'sheets': 0, 'held_packages': 0,
                         'held_sheets': 0})
        b['packages'] += 1
        b['sheets'] += p['sheets']
        if p['state'] in ('in_stock', 'reserved'):
            hit = _segments_hit(_segments(conn, p['id']), probs)
            if hit['held']:
                b['held_packages'] += 1
                b['held_sheets'] += hit['affected_sheets']
                held_now += 1
                held_sheets += hit['affected_sheets']
    return 200, {
        'by_state': by_state,
        'held_in_stock': {'packages': held_now, 'sheets': held_sheets},
    }
