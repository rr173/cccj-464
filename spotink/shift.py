# -*- coding: utf-8 -*-
"""班次排产与报工（shift_*）。

只办理一个班次（shift_state 单行 id=1）：

- 时间用从 0 开始的整数格，区间 [start,end) 包含开始格、不含结束格；
  最多 24 格、3 台印机、8 个生产批次。
- 每台印机登记初始色组、班内停用区间，以及不同色组之间的**有向**洗车
  工时；洗车同时占用印机与唯一一组洗车工（洗车区间全局互不重叠）。
- 批次对应一个未印完的工单专色，同一目标本班只能登记一批；印机取该工单
  控制网 nets.press 已指定的印机。批次注明本次开机用量、色组、连续印刷
  工时、最早开机格、最晚完工格与优先级（整数，越大越高）；印刷结束格
  <= 最晚完工格算按时（恰好到期也算）。
- 班表不持久化编排结果：每次查询/变动/报工/时钟推进后都按当前状态用
  确定性编排器重算。已报工的洗车/开机是只增事实（shift_reports），
  视为按登记工时做完，实际占用保留；已报洗车结束后印机处于洗成色组，
  即使原定批次随后取消。仅安排未报工的洗车没有色组效果。

编排目标（字典序）：批次按 (优先级降序, 登记先后升序) 排序，贪心保证
  排在最前的、第一项排入情况有差异的批次优先保住；排入集合相同时
  任取一个满足全部规则的班表（本实现取该顺序下第一个可行的全局顺序 +
  最早可行格紧凑放置，结果确定可复跑）。

报工：POST /shift/report 在班表所列开始格办理（clock 必须等于动作开始
格；同一格可连续办理多项互不冲突的操作）。开机报工内部走
core.print_target(via_shift=True)，正式开机仍核验配方、锁料核销与委印
份额；只有成功才写 shift_reports 印刷实绩并回链 prints.id。班内受管
印机（已登记的 shift_presses）的原 /workorders/{id}/print 入口由
core.print_target 的守卫拒绝，必须走本模块报工；未登记印机不受影响。
"""
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from itertools import permutations, product

from .core import Conflict, NotFound, print_target
from .comm.crypto import digest
from .store import J, all_, one

MAX_SLOTS = 24
MAX_PRESSES = 3
MAX_BATCHES = 8


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


@contextmanager
def _atomic(conn, name='shift_op'):
    """直接调核心函数（测试/脚本、自动提交连接）时的原子边界。"""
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
# 办理号幂等（shift_idem）
# ---------------------------------------------------------------------------

def _idem_begin(conn, op_key, material):
    if not op_key or not isinstance(op_key, str):
        raise ValueError('写操作需要办理号 op_key')
    h = digest(material)
    row = one(conn, "SELECT * FROM shift_idem WHERE op_key=?", (op_key,))
    if row:
        if row['request_hash'] != h:
            raise Conflict('办理号 %s 已用于不同内容，拒绝办理' % op_key)
        return True, (row['status'], json.loads(row['response']))
    return False, None


def _idem_finish(conn, op_key, material, status, obj):
    conn.execute(
        "INSERT INTO shift_idem(op_key,request_hash,status,response,created)"
        " VALUES(?,?,?,?,?)",
        (op_key, digest(material), status, J(obj), _now()))


# ---------------------------------------------------------------------------
# 校验小工具
# ---------------------------------------------------------------------------

def _int(v, name, lo=None, hi=None):
    if isinstance(v, bool) or not isinstance(v, int):
        raise ValueError('%s 须为整数' % name)
    if lo is not None and v < lo:
        raise ValueError('%s 须 >= %s' % (name, lo))
    if hi is not None and v > hi:
        raise ValueError('%s 须 <= %s' % (name, hi))
    return v


def _num(v, name, positive=False):
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ValueError('%s 须为数字' % name)
    if positive and x <= 0:
        raise ValueError('%s 须为正数' % name)
    return x


def _require_shift(conn):
    s = one(conn, "SELECT * FROM shift_state WHERE id=1")
    if not s:
        raise Conflict('尚未开班：请先 POST /shift 登记印机、初始色组与洗车工时')
    return s


def _get_press(conn, code):
    p = one(conn, "SELECT * FROM shift_presses WHERE code=?", (code,))
    if not p:
        raise NotFound('班次未登记印机: %s' % code)
    return p


def _get_batch(conn, bid):
    b = one(conn, "SELECT * FROM shift_batches WHERE id=?", (bid,))
    if not b:
        raise NotFound('班次批次不存在: %s' % bid)
    return b


def _printed_qty(conn, target_id):
    r = one(conn,
            "SELECT COALESCE(SUM(qty),0) AS q FROM prints WHERE target_id=?",
            (target_id,))
    return r['q']


# ---------------------------------------------------------------------------
# 开班登记
# ---------------------------------------------------------------------------

def _upsert_wash(conn, w, slots):
    code = w.get('press') or w.get('press_code')
    if code is not None and code != '':
        code = str(code)
        _get_press(conn, code)
    else:
        code = None
    fc = w.get('from_color')
    tc = w.get('to_color')
    if not fc or not isinstance(fc, str) or not tc or not isinstance(tc, str):
        raise ValueError('洗车工时需要 from_color 与 to_color')
    if fc == tc:
        raise ValueError('洗车工时只登记不同色组之间：%s -> %s' % (fc, tc))
    dur = _int(w.get('slots'), '洗车工时 slots', 1, slots)
    old = one(conn,
              "SELECT id FROM shift_washes WHERE "
              "COALESCE(press_code,'')=COALESCE(?, '') AND from_color=? AND to_color=?",
              (code, fc, tc))
    if old:
        conn.execute("UPDATE shift_washes SET slots=? WHERE id=?", (dur, old['id']))
        return old['id']
    cur = conn.execute(
        "INSERT INTO shift_washes(press_code,from_color,to_color,slots)"
        " VALUES(?,?,?,?)", (code, fc, tc, dur))
    return cur.lastrowid


def _insert_downtime_row(conn, code, start, end, note=None):
    cur = conn.execute(
        "INSERT INTO shift_downtimes(press_code,start,end,note,created)"
        " VALUES(?,?,?,?,?)",
        (code, start, end, note or '', _now()))
    return cur.lastrowid


def _check_downtime_against_reports(conn, code, start, end, clock):
    if start < clock:
        raise Conflict('补登停用 [%d,%d) 的开始格早于现场时钟 %d：只能登记未来停用'
                      % (start, end, clock))
    for r in all_(conn,
                  "SELECT * FROM shift_reports WHERE press_code=? ORDER BY id",
                  (code,)):
        if start < r['end'] and r['start'] < end:
            raise Conflict(
                '新增停用 [%d,%d) 与已报工实际占用 [%d,%d)（%s 批次 #%d 的%s）重叠；'
                '已报工占用是保留事实，不能被停用覆盖'
                % (start, end, r['start'], r['end'], r['kind'], r['batch_id'],
                   '洗车' if r['kind'] == 'wash' else '开机'))


@_mutation
def open_shift(conn, body):
    op_key = body.get('op_key')
    replayed, cached = _idem_begin(conn, op_key, body)
    if replayed:
        return cached
    if one(conn, "SELECT id FROM shift_state WHERE id=1"):
        raise Conflict('本班次已开班（一个库只办理一个班次）；新班次请使用新数据库')
    slots = _int(body.get('slots', MAX_SLOTS), 'slots', 1, MAX_SLOTS)
    presses = body.get('presses')
    if not isinstance(presses, list) or not (1 <= len(presses) <= MAX_PRESSES):
        raise ValueError('presses 须为 1..%d 台印机的数组' % MAX_PRESSES)
    parsed = []
    for i, p in enumerate(presses):
        if not isinstance(p, dict):
            raise ValueError('presses 每项须为对象')
        code = p.get('press') or p.get('code')
        if not code or not isinstance(code, str) or not code.strip():
            raise ValueError('第 %d 台印机缺少代号 press（须与控制网 press 一致）' % (i + 1))
        code = code.strip()
        color = p.get('initial_color')
        if not color or not isinstance(color, str) or not color.strip():
            raise ValueError('印机 %s 缺少初始色组 initial_color' % code)
        parsed.append((code, p.get('name') or code, color.strip()))
    codes = [c for c, _, _ in parsed]
    if len(set(codes)) != len(codes):
        raise ValueError('印机代号重复: %s' % codes)
    ts = _now()
    conn.execute("INSERT INTO shift_state(id,slots,clock,created) VALUES(1,?,0,?)",
                 (slots, ts))
    for i, (code, name, color) in enumerate(parsed):
        conn.execute(
            "INSERT INTO shift_presses(code,name,initial_color,sort_order)"
            " VALUES(?,?,?,?)",
            (code, name, color, i))
    for w in body.get('wash_times', []) or []:
        if not isinstance(w, dict):
            raise ValueError('wash_times 每项须为对象')
        _upsert_wash(conn, w, slots)
    for d in body.get('downtimes', []) or []:
        if not isinstance(d, dict):
            raise ValueError('downtimes 每项须为对象')
        code = d.get('press') or d.get('press_code')
        _get_press(conn, code)
        s = _int(d.get('start'), 'downtime.start', 0, slots)
        e = _int(d.get('end'), 'downtime.end', 0, slots)
        if s >= e:
            raise ValueError('停用区间须满足 start<end（区间含开始格、不含结束格）')
        # 开班时还没有报工事实；clock=0，区间自然在未来
        _insert_downtime_row(conn, code, s, e, d.get('note'))
    obj = build_view(conn)
    _idem_finish(conn, op_key, body, 201, obj)
    return 201, obj


@_mutation
def add_wash_times(conn, body):
    op_key = body.get('op_key')
    replayed, cached = _idem_begin(conn, op_key, body)
    if replayed:
        return cached
    s = _require_shift(conn)
    entries = body.get('wash_times')
    if entries is None and ('from_color' in body):
        entries = [body]
    if not isinstance(entries, list) or not entries:
        raise ValueError('需要 wash_times 数组（或单条 from_color/to_color/slots）')
    ids = []
    for w in entries:
        ids.append(_upsert_wash(conn, w, s['slots']))
    obj = {'wash_ids': ids, 'schedule': build_view(conn)}
    _idem_finish(conn, op_key, body, 201, obj)
    return 201, obj


@_mutation
def add_downtime(conn, body):
    op_key = body.get('op_key')
    replayed, cached = _idem_begin(conn, op_key, body)
    if replayed:
        return cached
    s = _require_shift(conn)
    code = body.get('press') or body.get('press_code')
    _get_press(conn, code)
    start = _int(body.get('start'), 'start', 0, s['slots'])
    end = _int(body.get('end'), 'end', 0, s['slots'])
    if start >= end:
        raise ValueError('停用区间须满足 start<end')
    _check_downtime_against_reports(conn, code, start, end, s['clock'])
    did = _insert_downtime_row(conn, code, start, end, body.get('note'))
    obj = {'downtime_id': did, 'press': code, 'start': start, 'end': end,
           'schedule': build_view(conn)}
    _idem_finish(conn, op_key, body, 201, obj)
    return 201, obj


@_mutation
def advance_clock(conn, body):
    op_key = body.get('op_key')
    replayed, cached = _idem_begin(conn, op_key, body)
    if replayed:
        return cached
    s = _require_shift(conn)
    slot = _int(body.get('slot'), 'slot', 0, s['slots'])
    if slot < s['clock']:
        raise Conflict('现场时钟只能向前推进：当前 %d 格，不能退到 %d 格'
                        % (s['clock'], slot))
    conn.execute("UPDATE shift_state SET clock=? WHERE id=1", (slot,))
    view = build_view(conn)
    obj = {'clock': slot, 'schedule': view}
    _idem_finish(conn, op_key, body, 200, obj)
    return 200, obj


# ---------------------------------------------------------------------------
# 批次登记 / 取消
# ---------------------------------------------------------------------------

@_mutation
def register_batch(conn, body):
    op_key = body.get('op_key')
    replayed, cached = _idem_begin(conn, op_key, body)
    if replayed:
        return cached
    s = _require_shift(conn)
    n = one(conn, "SELECT COUNT(*) AS c FROM shift_batches")['c']
    if n >= MAX_BATCHES:
        raise Conflict('本班最多登记 %d 个生产批次' % MAX_BATCHES)
    tid = body.get('target_id')
    if isinstance(tid, bool) or not isinstance(tid, int):
        raise ValueError('target_id 须为整数')
    t = one(conn, "SELECT * FROM targets WHERE id=?", (tid,))
    if not t:
        raise NotFound('工单专色不存在: %s' % tid)
    wo = one(conn, "SELECT * FROM work_orders WHERE id=?", (t['wo_id'],))
    net = one(conn, "SELECT * FROM nets WHERE id=?", (wo['net_id'],))
    code = net['press']
    if not one(conn, "SELECT 1 FROM shift_presses WHERE code=?", (code,)):
        raise Conflict('该工单控制网指定印机 %r 未在本班登记为受管印机；'
                       '请先在 POST /shift 的 presses 中登记该印机' % code)
    if one(conn, "SELECT 1 FROM shift_batches WHERE target_id=?", (tid,)):
        raise Conflict('目标 %s（%s）在本班已登记过批次：同一目标本班只能登记一批'
                       % (tid, t['name']))
    printed = _printed_qty(conn, tid)
    if t['qty'] - printed <= 1e-9:
        raise Conflict('专色 %s 已印完，不能再登记班次批次' % tid)
    qty = _num(body.get('qty'), 'qty', positive=True)
    if qty > t['qty'] - printed + 1e-6:
        raise ValueError('本次开机用量 %.6f 超过该专色未印余量 %.6f'
                         % (qty, t['qty'] - printed))
    grams = body.get('grams')
    if grams is not None:
        grams = _int(grams, 'grams', 1)
        if abs(grams / 1000.0 - qty) > 1e-6:
            raise ValueError('grams（%d 克）与 qty（%s kg）不一致' % (grams, qty))
    else:
        g = qty * 1000.0
        if abs(g - round(g)) < 1e-6:
            grams = int(round(g))
        else:
            grams = None  # 非整千克：受管委印目标报工时须补正整数 grams
    color = body.get('color')
    if not color or not isinstance(color, str) or not color.strip():
        raise ValueError('批次需要色组 color')
    color = color.strip()
    duration = _int(body.get('duration'), 'duration', 1, s['slots'])
    earliest = _int(body.get('earliest'), 'earliest', 0, s['slots'])
    deadline = _int(body.get('deadline'), 'deadline', 0, s['slots'])
    if earliest > deadline:
        raise ValueError('最早开机格 earliest 不能晚于最晚完工格 deadline')
    priority = body.get('priority', 0)
    if isinstance(priority, bool) or not isinstance(priority, int):
        raise ValueError('priority 须为整数（越大优先级越高）')
    name = (body.get('name') or t['name'])
    seq = one(conn, "SELECT COALESCE(MAX(seq),0)+1 AS n FROM shift_batches")['n']
    cur = conn.execute(
        "INSERT INTO shift_batches(seq,target_id,press_code,name,qty,grams,color,"
        "duration,earliest,deadline,priority,state,created)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,'registered',?)",
        (seq, tid, code, name, qty, grams, color, duration, earliest, deadline,
         priority, _now()))
    bid = cur.lastrowid
    obj = {'batch_id': bid, 'seq': seq, 'press': code, 'schedule': build_view(conn)}
    _idem_finish(conn, op_key, body, 201, obj)
    return 201, obj


@_mutation
def cancel_batch(conn, bid, body):
    op_key = (body or {}).get('op_key')
    replayed, cached = _idem_begin(conn, op_key, body or {})
    if replayed:
        return cached
    b = _get_batch(conn, bid)
    if b['state'] == 'cancelled':
        raise Conflict('批次 #%d 已取消' % bid)
    printed = one(conn,
                  "SELECT id FROM shift_reports WHERE batch_id=? AND kind='print'",
                  (bid,))
    if b['state'] == 'printed' or printed:
        raise Conflict('批次 #%d 已开机报工，不能取消（印刷实绩保留）' % bid)
    conn.execute("UPDATE shift_batches SET state='cancelled' WHERE id=?", (bid,))
    obj = {'batch_id': bid, 'state': 'cancelled', 'schedule': build_view(conn)}
    _idem_finish(conn, op_key, body or {}, 200, obj)
    return 200, obj


# ---------------------------------------------------------------------------
# 编排器
# ---------------------------------------------------------------------------

def _rank_key(b):
    """比较次序：优先级高在前；同优先级按登记先后（seq 小在前）。"""
    return (-int(b['priority']), int(b['seq']))


def _wash_duration(state, press_code, c_from, c_to):
    """有向洗车工时：先取单机专用登记，再取全班通用登记；同色为 0；缺失 None。"""
    if c_from == c_to:
        return 0
    for w in state['washes']:
        if (w['press_code'] == press_code
                and w['from_color'] == c_from and w['to_color'] == c_to):
            return int(w['slots'])
    for w in state['washes']:
        if (w['press_code'] is None
                and w['from_color'] == c_from and w['to_color'] == c_to):
            return int(w['slots'])
    return None


def _earliest_start(dur, release, busy, end_limit):
    """最小 s>=release 使 [s,s+dur) 不与 busy 中半开区间重叠，
    且 s+dur<=end_limit。找不到返回 None。"""
    s = int(release)
    for a, b in sorted(busy):
        if b <= s:
            continue
        if s + dur <= a:
            break
        if s < b:
            s = b
    if s + int(dur) <= int(end_limit):
        return s
    return None


def _fixed_resource_state(state):
    """已报工实际占用 + 停用区间作为不可移动块；并由已报洗车推导各机当前色组。"""
    press_busy = {code: [] for code in state['pmap']}
    crew_busy = []
    for r in state['reports']:
        iv = (r['start'], r['end'])
        press_busy.setdefault(r['press_code'], []).append(iv)
        if r['kind'] == 'wash':
            crew_busy.append(iv)
    for d in state['downtimes']:
        press_busy.setdefault(d['press_code'], []).append((d['start'], d['end']))
    color = {code: p['initial_color'] for code, p in state['pmap'].items()}
    # 受理顺序（shift_reports.id）即实际受理顺序；最后一笔已报洗车决定洗成色组
    for r in state['reports']:
        if r['kind'] == 'wash' and r['press_code'] in color:
            color[r['press_code']] = r['color_to']
    return press_busy, crew_busy, color


def _plan_press_chain(code, seq, state, now, crew_busy, press_fixed):
    """按给定的“该机批次时间顺序”放置一条印机链。

    seq 中批次顺序就是该机上的实际先后：相邻批次间，若后一批色组与链上
    当前色组不同，则按当前色组→该批色组的有向工时安排一次洗车（同色不
    洗）。链上操作顺序放置、区间互不重叠，因此色组转移与时间顺序一致；
    洗车区间同时追加到共享洗车组 busy（crew_busy 原地追加并跨机传递）。
    已报过洗车的批次不再生成计划洗车（固定实绩块已在 press_fixed 中）。

    返回 (placement, None) 或 (None, reason)。
    """
    slots = state['shift']['slots']
    pb = list(press_fixed)
    color = state['_base_color'][code]
    cursor = now
    place = {}
    wash_reported = state['_wash_reported']
    for b in seq:
        d = int(b['duration'])
        wash = None
        if b['id'] not in wash_reported and color != b['color']:
            wdur = _wash_duration(state, code, color, b['color'])
            if wdur is None:
                return None, ('批次 #%d「%s」缺少印机 %s 从色组 %r 到 %r 的有向洗车工时'
                              % (b['id'], b['name'], code, color, b['color']))
            ws = _earliest_start(wdur, cursor, pb + crew_busy, slots)
            if ws is None:
                return None, ('批次 #%d「%s」的洗车 %r→%r（%d 格）在班内找不到不与印机'
                               '占用/停用及洗车组冲突的开始格'
                               % (b['id'], b['name'], color, b['color'], wdur))
            we = ws + wdur
            wash = (ws, we, wdur, color, b['color'])
            pb.append((ws, we))
            crew_busy.append((ws, we))
            cursor = we
        # 印刷：最早不早于时钟、链上前一动作结束与批次最早开机格
        rel = max(cursor, now, int(b['earliest']))
        ps = _earliest_start(d, rel, pb, int(b['deadline']))
        if ps is None or ps < int(b['earliest']) or ps + d > int(b['deadline']):
            return None, ('批次 #%d「%s」的连续印刷 %d 格无法在最早开机格 %d 与最晚完工格 %d '
                           '之间避开印机 %s 的停用/占用（洗车组争用会顺延洗车）'
                           % (b['id'], b['name'], d, b['earliest'], b['deadline'], code))
        pe = ps + d
        pb.append((ps, pe))
        place[b['id']] = {'wash': wash, 'print': (ps, pe, d)}
        cursor = pe
        # 印刷不改变色组；本批开印时该机已处于 b.color（同色或洗车完成）
        color = b['color']
    return place, None


def _find_schedule_fast(state, batch_ids, now):
    """快速确定性求解：枚举每机批次顺序 × 印机链预留顺序，链上最早紧凑放置。

    对绝大多数实例第一个规范组合即成功；它是完整搜索的“贪心快路”，
    失败时由 _find_schedule_exact 做槽位回溯兜底。
    """
    wanted = set(batch_ids)
    groups = {}
    for b in state['batches']:
        if b['id'] in wanted:
            groups.setdefault(b['press_code'], []).append(b)
    if not groups:
        return {}, [], None
    press_fixed, crew_fixed, base_color = _fixed_resource_state(state)
    wash_reported = {r['batch_id'] for r in state['reports'] if r['kind'] == 'wash'}
    search_state = dict(state)
    search_state['_base_color'] = base_color
    search_state['_wash_reported'] = wash_reported

    # 每组内按比较序排列，使 itertools.permutations 的第一个序列是规范序
    for code in groups:
        groups[code].sort(key=_rank_key)
    codes = [p['code'] for p in state['presses'] if p['code'] in groups]
    seq_options = {code: list(permutations(groups[code])) for code in codes}
    combo_lists = [seq_options[c] for c in codes]
    first_reason = None
    for seq_combo in product(*combo_lists):
        seqs = dict(zip(codes, seq_combo))
        for press_order in permutations(codes):
            crew_busy = list(crew_fixed)
            all_place, reason = {}, None
            for code in press_order:
                place, why = _plan_press_chain(
                    code, list(seqs[code]), search_state, now,
                    crew_busy, press_fixed.get(code, []))
                if place is None:
                    reason = why
                    break
                all_place.update(place)
            if reason is None:
                order = [b['id'] for code in press_order for b in seqs[code]]
                return all_place, order, None
            if first_reason is None:
                first_reason = reason
    return None, None, first_reason


def _find_schedule_exact(state, batch_ids, now):
    """完整槽位回溯：枚举每机批次时间顺序，对每条链的每个动作枚举所有
    可行开始格（洗车同时查印机与洗车组占用，印刷查印机占用并受窗口约束）。

    规模上限 8 批/3 机/24 格，配合按规范序枚举与升序试格，通常很快；
    返回与快路相同的 placement 结构，第一个解即确定性规范解。
    """
    wanted = set(batch_ids)
    groups = {}
    for b in state['batches']:
        if b['id'] in wanted:
            groups.setdefault(b['press_code'], []).append(b)
    if not groups:
        return {}, [], None
    H = int(state['shift']['slots'])
    press_fixed, crew_fixed, base_color = _fixed_resource_state(state)
    wash_reported = {r['batch_id'] for r in state['reports'] if r['kind'] == 'wash'}

    for code in groups:
        groups[code].sort(key=_rank_key)
    codes = [p['code'] for p in state['presses'] if p['code'] in groups]
    seq_options = {code: list(permutations(groups[code])) for code in codes}
    first_reason = None

    def overlaps(s, e, busy):
        return any(not (e <= a or b <= s) for a, b in busy)

    for seq_combo in product(*[seq_options[c] for c in codes]):
        seqs = dict(zip(codes, seq_combo))
        # 为每个机序列构造动作链：('w',bid,dur,cf,ct) / ('p',bid,dur)
        chains, chain_ok = {}, True
        for code in codes:
            cur = base_color.get(code)
            ops = []
            for b in seqs[code]:
                if b['id'] in wash_reported:
                    # 固定实绩洗车已占位并把色组置为 b.color
                    cur = b['color']
                    ops.append(('p', b['id'], int(b['duration'])))
                    continue
                if cur != b['color']:
                    wdur = _wash_duration(state, code, cur, b['color'])
                    if wdur is None:
                        chain_ok = False
                        if first_reason is None:
                            first_reason = ('批次 #%d「%s」缺少印机 %s 从色组 %r 到 %r '
                                            '的有向洗车工时' % (b['id'], b['name'], code, cur, b['color']))
                        break
                    ops.append(('w', b['id'], wdur, cur, b['color']))
                ops.append(('p', b['id'], int(b['duration'])))
                cur = b['color']
            if not chain_ok:
                break
            chains[code] = ops
        if not chain_ok:
            continue

        press_busy = {c: list(press_fixed.get(c, [])) for c in codes}
        crew_busy = list(crew_fixed)
        placement = {}

        def dfs(ci, oi, release):
            if ci == len(codes):
                return True
            code = codes[ci]
            ops = chains[code]
            if oi == len(ops):
                return dfs(ci + 1, 0, now)
            op = ops[oi]
            if op[0] == 'w':
                _, bid, dur, cf, ct = op
                b = next(x for x in state['batches'] if x['id'] == bid)
                for s in range(max(release, now), H - dur + 1):
                    e = s + dur
                    if overlaps(s, e, press_busy[code]) or overlaps(s, e, crew_busy):
                        continue
                    press_busy[code].append((s, e))
                    crew_busy.append((s, e))
                    placement[bid] = {'wash': (s, e, dur, cf, ct),
                                      'print': placement.get(bid, {}).get('print')}
                    if dfs(ci, oi + 1, e):
                        return True
                    placement[bid] = {'wash': None,
                                      'print': placement.get(bid, {}).get('print')}
                    press_busy[code].pop()
                    crew_busy.pop()
                return False
            else:
                _, bid, dur = op
                b = next(x for x in state['batches'] if x['id'] == bid)
                lo = max(release, now, int(b['earliest']))
                for s in range(lo, H - dur + 1):
                    e = s + dur
                    if e > int(b['deadline']):
                        continue
                    if overlaps(s, e, press_busy[code]):
                        continue
                    press_busy[code].append((s, e))
                    prev = placement.get(bid, {})
                    placement[bid] = {'wash': prev.get('wash'),
                                      'print': (s, e, dur)}
                    if dfs(ci, oi + 1, e):
                        return True
                    placement[bid] = {'wash': prev.get('wash'), 'print': None}
                    press_busy[code].pop()
                return False

        if dfs(0, 0, now):
            order = [b['id'] for c in codes for b in seqs[c]]
            return placement, order, None
    return None, None, first_reason or '当前场地与批次规则下无可行班表'


def _find_schedule(state, batch_ids, now):
    """可行性/规范班表入口：先快路（确定性最早放置），失败再完整槽位回溯。

    保证字典序排入选择所用的可行性判定是完备的（快路漏解时精确搜索兜底），
    同时常见情形只付快路成本。两条路都失败时优先保留快路给出的具体诊断。
    """
    place, order, reason = _find_schedule_fast(state, batch_ids, now)
    if place is not None:
        return place, order, None
    place2, order2, reason2 = _find_schedule_exact(state, batch_ids, now)
    if place2 is not None:
        return place2, order2, None
    return None, None, reason2 or reason


def _load_state(conn, s):
    presses = [dict(r) for r in all_(
        conn, "SELECT * FROM shift_presses ORDER BY sort_order,id")]
    pmap = {p['code']: p for p in presses}
    washes = [dict(r) for r in all_(conn, "SELECT * FROM shift_washes ORDER BY id")]
    downtimes = [dict(r) for r in all_(
        conn, "SELECT * FROM shift_downtimes ORDER BY start,id")]
    reports = [dict(r) for r in all_(
        conn, "SELECT * FROM shift_reports ORDER BY id")]
    batches = []
    for r in all_(conn, "SELECT * FROM shift_batches ORDER BY seq,id"):
        d = dict(r)
        t = one(conn, "SELECT * FROM targets WHERE id=?", (r['target_id'],))
        wo = one(conn, "SELECT * FROM work_orders WHERE id=?", (t['wo_id'],)) if t else None
        net = one(conn, "SELECT * FROM nets WHERE id=?", (wo['net_id'],)) if wo else None
        d['target_name'] = t['name'] if t else r['name']
        d['wo_id'] = t['wo_id'] if t else None
        d['net_id'] = wo['net_id'] if wo else None
        d['net_press'] = net['press'] if net else None
        batches.append(d)
    return {'shift': dict(s), 'presses': presses, 'pmap': pmap, 'washes': washes,
            'downtimes': downtimes, 'reports': reports, 'batches': batches}


# ---------------------------------------------------------------------------
# 班表视图（查询 / 报工定位共用）
# ---------------------------------------------------------------------------

def _report_item(r):
    return {
        'key': '%s:%d' % (r['kind'], r['batch_id']),
        'kind': r['kind'], 'batch_id': r['batch_id'],
        'press_code': r['press_code'],
        'start': r['start'], 'end': r['end'], 'duration': r['duration'],
        'color_from': r['color_from'], 'color_to': r['color_to'],
        'status': 'reported',
        'report_id': r['id'], 'op_key': r['op_key'], 'print_id': r['print_id'],
        'detail': json.loads(r['detail'] or '{}'),
    }


def build_view(conn):
    s = _require_shift(conn)
    state = _load_state(conn, s)
    now = int(s['clock'])

    printed_bids = {r['batch_id'] for r in state['reports'] if r['kind'] == 'print'}
    wash_reported_bids = {r['batch_id'] for r in state['reports']
                          if r['kind'] == 'wash'}
    # 取消的批次完全退出编排；但其已报洗车仍是固定事实（在 _fixed_resource_state）。
    active = [b for b in state['batches']
              if b['state'] != 'cancelled' and b['id'] not in printed_bids]
    anchored = [b for b in active if b['id'] in wash_reported_bids]
    free = [b for b in active if b['id'] not in wash_reported_bids]

    committed = {b['id'] for b in anchored}
    skip_reason = {}
    # 锚点批次（已报洗车、未开机）的印刷必须尝试排入；它们的固定占用已在资源块里。
    for b in sorted(free, key=_rank_key):
        trial = committed | {b['id']}
        sol, _, why = _find_schedule(state, trial, now)
        if sol is not None:
            committed.add(b['id'])
        else:
            skip_reason[b['id']] = why

    placement, order, fail_reason = _find_schedule(state, committed, now)
    if placement is None:
        # 连锚点集合都放不下：视图仍展示全部实绩，诊断用编排器失败原因。
        placement = {}

    by_id = {b['id']: b for b in state['batches']}
    items = [_report_item(r) for r in state['reports']]
    planned_by_batch = {}
    for bid, pl in placement.items():
        b = by_id[bid]
        w = pl['wash']
        if w is not None and (bid, 'wash') not in {(r['batch_id'], r['kind'])
                                                   for r in state['reports']}:
            ws, we, wd, cf, ct = w
            items.append({
                'key': 'wash:%d' % bid, 'kind': 'wash', 'batch_id': bid,
                'press_code': b['press_code'], 'start': ws, 'end': we,
                'duration': wd, 'color_from': cf, 'color_to': ct,
                'status': 'planned'})
        ps, pe, pd = pl['print']
        if (bid, 'print') not in {(r['batch_id'], r['kind']) for r in state['reports']}:
            items.append({
                'key': 'print:%d' % bid, 'kind': 'print', 'batch_id': bid,
                'press_code': b['press_code'], 'start': ps, 'end': pe,
                'duration': pd, 'color_from': None, 'color_to': b['color'],
                'status': 'planned', 'on_time': pe <= b['deadline']})
        planned_by_batch[bid] = pl

    items.sort(key=lambda it: (it['start'], 0 if it['kind'] == 'wash' else 1,
                               it['press_code'], it['batch_id']))

    # 未排入诊断：每个未拿到可行班表的活动批次给出原因。
    unplaced = []
    placed_set = set(placement.keys())
    for b in sorted(active, key=_rank_key):
        if b['id'] in placed_set:
            continue
        if b['earliest'] + b['duration'] > b['deadline']:
            reason = ('窗口不足：最早开机格 %d + 连续印刷 %d = %d > 最晚完工格 %d'
                      % (b['earliest'], b['duration'],
                         b['earliest'] + b['duration'], b['deadline']))
            code = 'window'
        else:
            reason = skip_reason.get(b['id']) or fail_reason or \
                '当前场地与批次规则下无法排入（优先级编排让位）'
            code = 'contention'
        unplaced.append({'batch_id': b['id'], 'seq': b['seq'], 'name': b['name'],
                         'target_id': b['target_id'], 'press': b['press_code'],
                         'color': b['color'], 'priority': b['priority'],
                         'earliest': b['earliest'], 'deadline': b['deadline'],
                         'duration': b['duration'], 'reason_code': code,
                         'reason': reason})

    # 各机视图：当前色组由已报洗车推导
    _, _, current_color = _fixed_resource_state(state)
    press_views = []
    for p in state['presses']:
        dts = [{'id': d['id'], 'start': d['start'], 'end': d['end'],
                'note': d['note']}
               for d in state['downtimes'] if d['press_code'] == p['code']]
        wts = []
        for w in state['washes']:
            if w['press_code'] == p['code'] or w['press_code'] is None:
                wts.append({'scope': 'press' if w['press_code'] == p['code'] else 'global',
                            'from_color': w['from_color'], 'to_color': w['to_color'],
                            'slots': w['slots']})
        press_views.append({
            'code': p['code'], 'name': p['name'],
            'initial_color': p['initial_color'],
            'current_color': current_color.get(p['code'], p['initial_color']),
            'downtimes': dts, 'wash_times': wts})

    ranking = [b['id'] for b in sorted(
        [b for b in state['batches'] if b['state'] != 'cancelled'], key=_rank_key)]
    rank_of = {bid: i + 1 for i, bid in enumerate(ranking)}

    batch_views = []
    for b in state['batches']:
        reps = [_report_item(r) for r in state['reports'] if r['batch_id'] == b['id']]
        pl = planned_by_batch.get(b['id'])
        planned_wash = planned_print = None
        if pl is not None:
            if pl['wash'] is not None and not any(
                    r['batch_id'] == b['id'] and r['kind'] == 'wash'
                    for r in state['reports']):
                ws, we, wd, cf, ct = pl['wash']
                planned_wash = {'start': ws, 'end': we, 'duration': wd,
                                'from_color': cf, 'to_color': ct}
            ps, pe, pd = pl['print']
            if not any(r['batch_id'] == b['id'] and r['kind'] == 'print'
                       for r in state['reports']):
                planned_print = {'start': ps, 'end': pe, 'duration': pd,
                                 'on_time': pe <= b['deadline']}
        is_printed = b['id'] in printed_bids
        is_cancelled = b['state'] == 'cancelled'
        placed = (b['id'] in placed_set) or is_printed
        on_time = None
        if is_printed:
            pr = next(r for r in state['reports']
                      if r['batch_id'] == b['id'] and r['kind'] == 'print')
            on_time = pr['end'] <= b['deadline']
        elif planned_print:
            on_time = planned_print['on_time']
        batch_views.append({
            'id': b['id'], 'seq': b['seq'], 'target_id': b['target_id'],
            'work_order_id': b['wo_id'], 'target_name': b['target_name'],
            'name': b['name'], 'press': b['press_code'], 'color': b['color'],
            'qty': b['qty'], 'grams': b['grams'], 'duration': b['duration'],
            'earliest': b['earliest'], 'deadline': b['deadline'],
            'priority': b['priority'], 'state': b['state'],
            'rank': rank_of.get(b['id']),
            'placed': placed and not is_cancelled,
            'on_time': on_time,
            'planned_wash': planned_wash, 'planned_print': planned_print,
            'actuals': reps,
            'unplaced_reason': next((u['reason'] for u in unplaced
                                     if u['batch_id'] == b['id']), None)})

    return {
        'shift': {'id': 1, 'slots': s['slots'], 'clock': now},
        'rule': '批次按优先级降序、同优先级按登记先后升序做字典序排入最大化；'
                '同排入集合时任取满足规则的班表（本视图为确定性规范解）',
        'resource': {'presses': len(state['presses']), 'wash_crew': 1,
                     'note': '洗车同时占用印机与唯一洗车组，洗车区间全局不重叠'},
        'presses': press_views,
        'batches': batch_views,
        'items': items,
        'placed_batch_ids': sorted(placed_set | printed_bids),
        'unplaced': unplaced,
        'ranking': ranking,
        'summary': {
            'registered': sum(1 for b in state['batches']
                              if b['state'] != 'cancelled'),
            'cancelled': sum(1 for b in state['batches']
                              if b['state'] == 'cancelled'),
            'printed': len(printed_bids),
            'placed_future': len(placed_set - printed_bids),
            'unplaced': len(unplaced),
            'reported_ops': len(state['reports'])},
    }


def get_shift(conn):
    if not one(conn, "SELECT id FROM shift_state WHERE id=1"):
        raise NotFound('尚未开班：还没有班次')
    return 200, build_view(conn)


def list_reports(conn):
    _require_shift(conn)
    rows = all_(conn, "SELECT * FROM shift_reports ORDER BY id")
    return 200, {'reports': [_report_item(r) for r in rows]}


def _find_item(view, batch_id, kind):
    key = '%s:%d' % (kind, batch_id)
    for it in view['items']:
        if it['key'] == key:
            return it
    return None


# ---------------------------------------------------------------------------
# 报工（洗车 / 开机）
# ---------------------------------------------------------------------------

def _insert_report(conn, op_key, b, kind, item, print_id, detail):
    cur = conn.execute(
        "INSERT INTO shift_reports(op_key,batch_id,kind,press_code,start,end,"
        "duration,color_from,color_to,print_id,detail,created)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (op_key, b['id'], kind, b['press_code'], item['start'], item['end'],
         item['duration'], item.get('color_from'), item['color_to'],
         print_id, J(detail or {}), _now()))
    return one(conn, "SELECT * FROM shift_reports WHERE id=?", (cur.lastrowid,))


@_mutation
def report_work(conn, body):
    op_key = body.get('op_key')
    replayed, cached = _idem_begin(conn, op_key, body)
    if replayed:
        return cached
    s = _require_shift(conn)
    bid = body.get('batch_id')
    kind = body.get('kind')
    if isinstance(bid, bool) or not isinstance(bid, int):
        raise ValueError('batch_id 须为整数')
    if kind not in ('wash', 'print'):
        raise ValueError("kind 须为 wash（洗车报工）或 print（开机报工）")
    b = _get_batch(conn, bid)
    if b['state'] == 'cancelled':
        raise Conflict('批次 #%d 已取消，不能报工' % bid)
    if b['state'] == 'printed':
        raise Conflict('批次 #%d 已开机报工，不能重复报工' % bid)
    dup = one(conn,
              "SELECT * FROM shift_reports WHERE batch_id=? AND kind=?",
              (bid, kind))
    if dup:
        raise Conflict('批次 #%d 的%s已报工（report_id=%d）；重送请使用原办理号 %s'
                       % (bid, '洗车' if kind == 'wash' else '开机',
                          dup['id'], dup['op_key']))

    view = build_view(conn)
    item = _find_item(view, bid, kind)
    if item is None or item.get('status') != 'planned':
        raise Conflict('当前班表中没有批次 #%d 的待报%s动作（未排入或该动作无需执行）；'
                       '请先 GET /shift 查看最新班表'
                       % (bid, '洗车' if kind == 'wash' else '开机'))
    # 客户端可带回班表所列开始格做一致性校验（机长照表报工）；以当前班表为准。
    req_start = body.get('start')
    if req_start is not None:
        req_start = _int(req_start, 'start', 0, s['slots'])
        if req_start != item['start']:
            raise Conflict('报工开始格 %d 与当前班表所列 %d 不一致：班表已随状态更新，'
                           '请按最新班表的开始格报工' % (req_start, item['start']))
    if s['clock'] != item['start']:
        if s['clock'] > item['start']:
            raise Conflict('动作开始格 %d 已错过（现场时钟已到 %d），不能补报'
                           % (item['start'], s['clock']))
        raise Conflict('现场时钟为 %d，该动作开始格为 %d：请先用 POST /shift/clock '
                       '把时钟推进到开始格再报工' % (s['clock'], item['start']))

    if kind == 'wash':
        rep = _insert_report(conn, op_key, b, 'wash', item, None, {})
        obj = {'report': _report_item(rep), 'schedule': build_view(conn)}
        _idem_finish(conn, op_key, body, 201, obj)
        return 201, obj

    # 开机报工：正式开机仍走原有入口的全部闸口（配方/锁料核销/委印份额），
    # via_shift=True 跳过“受管印机必须走班表”的守卫（本调用即班表路径）。
    t = one(conn, "SELECT * FROM targets WHERE id=?", (b['target_id'],))
    if not t:
        raise NotFound('批次对应专色不存在: %s' % b['target_id'])
    print_body = {'target_id': b['target_id'], 'qty': b['qty'], 'op_key': op_key}
    grams = body.get('grams')
    if grams is not None:
        grams = _int(grams, 'grams', 1)
        print_body['grams'] = grams
    elif b['grams'] is not None:
        print_body['grams'] = b['grams']
    status, pres = print_target(conn, t['wo_id'], print_body, via_shift=True)
    detail = {'print_id': pres['print_id'], 'qty': pres.get('qty'),
              'ink_used': pres.get('ink_used', {})}
    if pres.get('commission'):
        detail['commission'] = pres['commission']
    rep = _insert_report(conn, op_key, b, 'print', item, pres['print_id'], detail)
    conn.execute("UPDATE shift_batches SET state='printed' WHERE id=?", (bid,))
    obj = {'report': _report_item(rep), 'print': pres, 'schedule': build_view(conn)}
    _idem_finish(conn, op_key, body, status, obj)
    return status, obj


# ---------------------------------------------------------------------------
# 原开机入口守卫：班内受管印机不能绕过班表
# ---------------------------------------------------------------------------

def guard_legacy_print(conn, target_id):
    """core.print_target 在非班表路径上调用。

    只要班次存在且该专色所属控制网指定的印机已登记为受管印机，
    原 /workorders/{id}/print 一律拒绝；未登记印机（未受管）原样放行。
    """
    if not one(conn, "SELECT id FROM shift_state WHERE id=1"):
        return
    t = one(conn, "SELECT * FROM targets WHERE id=?", (target_id,))
    if not t:
        return  # 目标不存在由 core 自己报 404
    row = one(conn,
              "SELECT n.press AS press FROM work_orders w "
              "JOIN nets n ON n.id=w.net_id WHERE w.id=?",
              (t['wo_id'],))
    if not row:
        return
    p = one(conn, "SELECT code FROM shift_presses WHERE code=?", (row['press'],))
    if p:
        raise Conflict(
            '印机 %s 已纳入本班排产（受管印机）：班内该印机的开机必须通过 '
            'POST /shift/report 按当前班表报工，原 /workorders/{id}/print 入口'
            '不能绕过班表' % row['press'])


# ---------------------------------------------------------------------------
# 两份安排的字典序比较（需求给定的比较规则；也供 HTTP 工具/测试使用）
# ---------------------------------------------------------------------------

def compare_inclusion(batch_order, plan_a_ids, plan_b_ids):
    """按 batch_order（已按优先级/登记序排好）逐项比较排入情况。

    返回 (verdict, first_diff_id)：verdict=1 表示 A 更优，-1 表示 B 更优，
    0 表示排入集合相同。优先保住第一项排入情况有差异的批次。
    """
    a, b = set(plan_a_ids), set(plan_b_ids)
    for bid in batch_order:
        ina, inb = bid in a, bid in b
        if ina != inb:
            return (1 if ina else -1), bid
    return 0, None


def _extract_placed(payload):
    if payload is None:
        return []
    if isinstance(payload, list):
        out = []
        for x in payload:
            if isinstance(x, int):
                out.append(x)
            elif isinstance(x, dict) and 'batch_id' in x:
                out.append(int(x['batch_id']))
            elif isinstance(x, dict) and 'id' in x:
                out.append(int(x['id']))
        return out
    if isinstance(payload, dict):
        for key in ('placed_batch_ids', 'placed', 'batch_ids'):
            if key in payload:
                return _extract_placed(payload[key])
        if 'batches' in payload:
            return [b['id'] for b in payload['batches'] if b.get('placed')]
    raise ValueError('无法识别的安排描述（需要批次 id 列表或班表视图）')


@_mutation
def compare_arrangements(conn, body):
    op_key = body.get('op_key')  # 比较是只读语义，允许不带办理号
    s = _require_shift(conn)
    state = _load_state(conn, s)
    order = [b['id'] for b in sorted(
        [b for b in state['batches'] if b['state'] != 'cancelled'], key=_rank_key)]
    a_ids = _extract_placed(body.get('plan_a', body.get('a')))
    b_ids = _extract_placed(body.get('plan_b', body.get('b')))
    unknown = [i for i in a_ids + b_ids if i not in {b['id'] for b in state['batches']}]
    if unknown:
        raise ValueError('比较的安排含本班不存在的批次: %s' % unknown)
    verdict, first_diff = compare_inclusion(order, a_ids, b_ids)
    obj = {'verdict': verdict, 'first_diff_batch_id': first_diff,
           'rule': '按批次优先级从高到低、同优先级按登记先后；第一项排入差异'
                   '决定优劣；排入集合相同则任取可行班表',
           'order': order,
           'plan_a_placed': sorted(set(a_ids)), 'plan_b_placed': sorted(set(b_ids))}
    if op_key:
        replayed, cached = _idem_begin(conn, op_key, body)
        if replayed:
            return cached
        _idem_finish(conn, op_key, body, 200, obj)
    return 200, obj
