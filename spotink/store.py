# -*- coding: utf-8 -*-
"""SQLite 存储层：表结构、连接与行读写小工具。

事实表设计要点：
- prints / consumed 划拨一旦写入永不修改（已印数量与用料是要保留的事实）；
- recipes 只新增/撤销（state: active -> revoked），不物理删除，便于追溯依据；
- allocations 记录每一次锁料/消耗/释放，锁料与配方依据在同一事务内生效。
"""
import json
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS nets(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    paper TEXT NOT NULL,
    press TEXT NOT NULL,
    inks TEXT NOT NULL,            -- JSON [墨1,墨2,墨3]，控制网即建在这三墨配比空间上
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS points(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    net_id INTEGER NOT NULL REFERENCES nets(id),
    weights TEXT NOT NULL,         -- JSON [u1,u2,u3] 该控制点的三墨配比
    lab TEXT NOT NULL,             -- JSON [L,a,b] 实测色值
    err_minus TEXT NOT NULL,       -- JSON [3] 各通道下偏差（>=0）
    err_plus TEXT NOT NULL,        -- JSON [3] 各通道上偏差（>=0）
    state TEXT NOT NULL DEFAULT 'active',   -- active / retracted（撤测）
    version INTEGER NOT NULL DEFAULT 1,     -- 重测一次 +1
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS triangles(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    net_id INTEGER NOT NULL REFERENCES nets(id),
    p1 INTEGER NOT NULL REFERENCES points(id),
    p2 INTEGER NOT NULL REFERENCES points(id),
    p3 INTEGER NOT NULL REFERENCES points(id)
);
CREATE TABLE IF NOT EXISTS batches(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ink TEXT NOT NULL,
    qty REAL NOT NULL,             -- 该供料批承诺的可用量
    status TEXT NOT NULL DEFAULT 'open',  -- open / closed（冻结余量）/ retracted（撤批）
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS work_orders(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    net_id INTEGER NOT NULL REFERENCES nets(id),
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS targets(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wo_id INTEGER NOT NULL REFERENCES work_orders(id),
    name TEXT NOT NULL,
    box_lo TEXT NOT NULL,          -- JSON [3] 色值允许盒下界
    box_hi TEXT NOT NULL,          -- JSON [3] 色值允许盒上界
    qty REAL NOT NULL              -- 该专色用量（油墨 kg）
);
CREATE TABLE IF NOT EXISTS recipes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wo_id INTEGER NOT NULL,
    target_id INTEGER NOT NULL REFERENCES targets(id),
    tri_id INTEGER NOT NULL,       -- 采用的三角单元
    p1 INTEGER NOT NULL, p2 INTEGER NOT NULL, p3 INTEGER NOT NULL,  -- 采用的测量点
    w1 REAL NOT NULL, w2 REAL NOT NULL, w3 REAL NOT NULL,           -- 重心权重
    ink_weights TEXT NOT NULL,     -- JSON [3] 折算出的三墨配比
    box_lo TEXT NOT NULL, box_hi TEXT NOT NULL,  -- JSON [3] 插值误差盒
    margins TEXT NOT NULL,         -- JSON {lo:[3],hi:[3],min:..} 剩余余量
    state TEXT NOT NULL DEFAULT 'active',   -- active / revoked
    created TEXT NOT NULL,
    revoked TEXT,
    revoke_reason TEXT
);
CREATE TABLE IF NOT EXISTS allocations(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipe_id INTEGER NOT NULL REFERENCES recipes(id),
    wo_id INTEGER NOT NULL,
    target_id INTEGER NOT NULL,
    batch_id INTEGER NOT NULL REFERENCES batches(id),
    ink TEXT NOT NULL,
    qty REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'locked',  -- locked / consumed / released
    print_id INTEGER
);
CREATE TABLE IF NOT EXISTS prints(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wo_id INTEGER NOT NULL,
    target_id INTEGER NOT NULL,
    recipe_id INTEGER NOT NULL,
    qty REAL NOT NULL,
    ink_used TEXT NOT NULL,        -- JSON {墨: kg} 本次开机实际用料（事实）
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reports(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wo_id INTEGER NOT NULL,
    kind TEXT NOT NULL,            -- sign / resign / remeasure / retract_points / batch_retract
    data TEXT NOT NULL,            -- JSON 诊断与结果（含无解原因）
    created TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- 成品隔离与出货召回（fg_*）
--
-- 张号一律用“连续段”表达（张号段首尾都包含），办理与查询都不按总张数
-- 逐张展开。三种张号坐标系：
--   * 开机原始张号：prints.id 所指那次开机的第 1..counted_sheets 张；
--   * 包内张号：纸包自己的第 1..sheets 张（每次入库/重装都从 1 重新编）；
--   * fg_segments 同时保存 local_start/local_end 与 origin_start/origin_end，
--     因此任意当前包都能按连续段看出它对应哪次开机的哪些原始张号。
-- 重装会生成新包号、旧包退出库存（state=repacked），但旧包段保留，便于追溯。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS fg_intakes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    print_id INTEGER NOT NULL UNIQUE,  -- 本地开机 prints.id（回执），只能入库一次
    counted_sheets INTEGER NOT NULL,   -- 库房实点成品张数（正整数）
    package_id INTEGER NOT NULL,
    op_key TEXT NOT NULL UNIQUE,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fg_packages(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    package_no TEXT NOT NULL UNIQUE,   -- 唯一包号，如 PKG-000001
    sheets INTEGER NOT NULL,           -- 包内张数（张号 1..sheets）
    state TEXT NOT NULL,               -- in_stock / reserved / shipped / repacked
    origin TEXT NOT NULL,              -- intake / repack
    intake_id INTEGER,
    repack_id INTEGER,
    shipment_id INTEGER,               -- 占包/出货单
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fg_segments(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    package_id INTEGER NOT NULL,
    local_start INTEGER NOT NULL,      -- 包内张号段（含首尾）
    local_end INTEGER NOT NULL,
    print_id INTEGER NOT NULL,         -- 对应哪次开机
    origin_start INTEGER NOT NULL,     -- 开机原始张号段（含首尾）
    origin_end INTEGER NOT NULL,
    src_package_id INTEGER,            -- 重装时直接取纸的旧包（入库为空）
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fg_repacks(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_key TEXT NOT NULL UNIQUE,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fg_repack_inputs(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repack_id INTEGER NOT NULL,
    package_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS fg_shipments(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_key TEXT NOT NULL UNIQUE,
    recipient TEXT NOT NULL,
    state TEXT NOT NULL,               -- pending / shipped / void
    created TEXT NOT NULL,
    confirmed TEXT,
    voided TEXT,
    void_reason TEXT
);
CREATE TABLE IF NOT EXISTS fg_shipment_packages(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    shipment_id INTEGER NOT NULL,
    package_id INTEGER NOT NULL,
    package_no TEXT NOT NULL,
    sheets INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS fg_problems(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_key TEXT NOT NULL,
    print_id INTEGER NOT NULL,         -- 已入库的开机回执
    origin_start INTEGER NOT NULL,     -- 原始张号段（含首尾）
    origin_end INTEGER NOT NULL,
    note TEXT,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fg_idem(
    op_key TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    status INTEGER NOT NULL,
    response TEXT NOT NULL,
    created TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- 班次排产与报工（shift_*）
--
-- 只办理一个班次（shift_state 单行 id=1）。时间用从 0 开始的整数格，
-- 区间 [start,end) 包含开始格、不含结束格；班次最多 24 格、3 台印机、
-- 8 个批次。班表不持久化编排结果，每次查询/报工都按当前状态（登记、
-- 取消、补登停用、时钟、已报工实际占用）用确定性编排器重算；
-- shift_reports 只保存已报工的洗车/开机事实（视为按登记工时做完）。
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS shift_state(
    id INTEGER PRIMARY KEY CHECK (id=1),
    slots INTEGER NOT NULL DEFAULT 24,        -- 本班总格数（<=24），时间边界 0..slots
    clock INTEGER NOT NULL DEFAULT 0,          -- 调度员推进的现场时钟（当前开始格）
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shift_presses(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,                -- 印机代号，等于控制网 nets.press
    name TEXT,
    initial_color TEXT NOT NULL,              -- 开班初始色组
    sort_order INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS shift_washes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    press_code TEXT,                          -- NULL=全班次通用有向工时；非空=单机覆盖
    from_color TEXT NOT NULL,
    to_color TEXT NOT NULL,
    slots INTEGER NOT NULL                    -- 该有向洗车工时（正整数格）
);
CREATE TABLE IF NOT EXISTS shift_downtimes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    press_code TEXT NOT NULL,
    start INTEGER NOT NULL,                   -- [start,end)
    end INTEGER NOT NULL,
    note TEXT,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shift_batches(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    seq INTEGER NOT NULL,                     -- 登记先后（=id 顺序，冗余便于排序）
    target_id INTEGER NOT NULL UNIQUE,        -- 同一目标本班只能登记一批
    press_code TEXT NOT NULL,                 -- 取该工单控制网已指定的印机
    name TEXT,
    qty REAL NOT NULL,                        -- 本次开机用量（kg，排产不扣量）
    grams INTEGER,                            -- 受管委印目标的正整数克计量（可选）
    color TEXT NOT NULL,                      -- 该批色组
    duration INTEGER NOT NULL,                -- 连续印刷工时（格，不可拆分）
    earliest INTEGER NOT NULL,                -- 最早开机格（印刷开始）
    deadline INTEGER NOT NULL,                -- 最晚完工格（印刷结束 <= deadline 算按时）
    priority INTEGER NOT NULL DEFAULT 0,      -- 越大优先级越高
    state TEXT NOT NULL DEFAULT 'registered', -- registered / cancelled / printed
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shift_reports(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_key TEXT NOT NULL UNIQUE,              -- 洗车/开机报工办理号
    batch_id INTEGER NOT NULL REFERENCES shift_batches(id),
    kind TEXT NOT NULL,                       -- wash / print
    press_code TEXT NOT NULL,
    start INTEGER NOT NULL,                   -- 班表所列开始格（报工时 clock==start）
    end INTEGER NOT NULL,                     -- start + 登记工时
    duration INTEGER NOT NULL,
    color_from TEXT,                          -- 洗车前色组（print 为空）
    color_to TEXT NOT NULL,                   -- 洗成/本批色组
    print_id INTEGER,                         -- 开机成功后的 prints.id 回执
    detail TEXT NOT NULL DEFAULT '{}',        -- JSON：墨耗/委印回执等实绩
    created TEXT NOT NULL,
    UNIQUE(batch_id, kind)                    -- 每批每类动作只能报工一次
);
CREATE TABLE IF NOT EXISTS shift_idem(
    op_key TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    status INTEGER NOT NULL,
    response TEXT NOT NULL,
    created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_shift_batches_state ON shift_batches(state, priority);
CREATE INDEX IF NOT EXISTS idx_shift_reports_press ON shift_reports(press_code, start);
CREATE INDEX IF NOT EXISTS idx_shift_dt_press ON shift_downtimes(press_code);
CREATE INDEX IF NOT EXISTS idx_points_net ON points(net_id);
CREATE INDEX IF NOT EXISTS idx_tri_net ON triangles(net_id);
CREATE INDEX IF NOT EXISTS idx_targets_wo ON targets(wo_id);
CREATE INDEX IF NOT EXISTS idx_recipes_target ON recipes(target_id, state);
CREATE INDEX IF NOT EXISTS idx_alloc_batch ON allocations(batch_id, state);
CREATE INDEX IF NOT EXISTS idx_alloc_recipe ON allocations(recipe_id, state);
CREATE INDEX IF NOT EXISTS idx_prints_target ON prints(target_id);
CREATE INDEX IF NOT EXISTS idx_reports_wo ON reports(wo_id, id);
CREATE INDEX IF NOT EXISTS idx_fg_pkg_state ON fg_packages(state, id);
CREATE INDEX IF NOT EXISTS idx_fg_seg_pkg ON fg_segments(package_id, local_start);
CREATE INDEX IF NOT EXISTS idx_fg_seg_print ON fg_segments(print_id, origin_start);
CREATE INDEX IF NOT EXISTS idx_fg_problem_print ON fg_problems(print_id);
"""


def connect(path):
    conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    # 多连接并发写时等待写锁而不是立即 OperationalError
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    return conn


# 委印节点身份按连接注册（sqlite3.Connection 是 C 类型，不能挂自定义属性）。
# 直接以连接对象为键（字典持有其引用，连接存活期间键稳定且不会与别的连接
# 混淆）；进程重启后由 init_node 重新注册。
_NODE_CTX = {}


def set_node_ctx(conn, book):
    _NODE_CTX[conn] = book


def get_node_ctx(conn):
    return _NODE_CTX.get(conn)


def J(obj):
    return json.dumps(obj, ensure_ascii=False)


def r6(x):
    return round(float(x), 6)


def one(conn, sql, args=()):
    return conn.execute(sql, args).fetchone()


def all_(conn, sql, args=()):
    return conn.execute(sql, args).fetchall()
