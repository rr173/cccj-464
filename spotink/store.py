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
CREATE INDEX IF NOT EXISTS idx_points_net ON points(net_id);
CREATE INDEX IF NOT EXISTS idx_tri_net ON triangles(net_id);
CREATE INDEX IF NOT EXISTS idx_targets_wo ON targets(wo_id);
CREATE INDEX IF NOT EXISTS idx_recipes_target ON recipes(target_id, state);
CREATE INDEX IF NOT EXISTS idx_alloc_batch ON allocations(batch_id, state);
CREATE INDEX IF NOT EXISTS idx_alloc_recipe ON allocations(recipe_id, state);
CREATE INDEX IF NOT EXISTS idx_prints_target ON prints(target_id);
CREATE INDEX IF NOT EXISTS idx_reports_wo ON reports(wo_id, id);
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
