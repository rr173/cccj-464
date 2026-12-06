# -*- coding: utf-8 -*-
"""委印模块的 SQLite 表结构。

印厂库（在原有 spotink 表之外追加 comm_* 表）与总部库（只有 hq_* 表）
各自独立建表，互不引用外键——节点间只通过签名凭据交换事实。

设计要点：
- 份额以“拨付/转交凭据粒度”记账（comm_grants / hq_grants），每条凭据
  一行，用量、转出、回收都落在具体来源行上，杜绝一份额度被重复使用；
- 凭据 id（cred_id）在各节点唯一，天然防重放；
- 开机、交接只增不改：prints / handoffs / events 均为追加事实；
- 办理号 op_key 唯一索引保证写操作重送返回原结果、改内容被拒。
"""

# ---------------------------------------------------------------------------
# 印厂侧
# ---------------------------------------------------------------------------
FACTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS comm_orders(
    order_id INTEGER PRIMARY KEY,          -- 总部委印单号（由凭据携带）
    box_lo TEXT NOT NULL,                  -- JSON [3] 固定允许盒下界
    box_hi TEXT NOT NULL,                  -- JSON [3] 固定允许盒上界
    total_grams INTEGER,                   -- 总部总量；导入转交时可能尚不可知
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS comm_grants(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    cred_id TEXT NOT NULL UNIQUE,          -- 来源凭据 id（防重放）
    kind TEXT NOT NULL,                    -- allocation / transfer
    from_node TEXT NOT NULL,
    grams INTEGER NOT NULL,                -- 凭据原始克数（正整数）
    used_grams INTEGER NOT NULL DEFAULT 0, -- 已实印扣减
    sent_grams INTEGER NOT NULL DEFAULT 0, -- 已转出/回交扣减
    basis TEXT,                            -- JSON 来源信封（转交内嵌链）
    envelope TEXT NOT NULL,                -- JSON 凭据信封本身
    received TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS comm_bindings(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL UNIQUE,      -- 一厂一单只用一项本地专色
    target_id INTEGER NOT NULL UNIQUE,     -- 一项本地专色只绑一张委印单
    bound TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS comm_handoffs(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_key TEXT NOT NULL UNIQUE,
    order_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                    -- transfer / return
    to_node TEXT NOT NULL,
    cred_id TEXT NOT NULL UNIQUE,
    grams INTEGER NOT NULL,
    envelope TEXT NOT NULL,                -- JSON 转出凭据（可人工递送）
    issued TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS comm_handoff_parts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    handoff_id INTEGER NOT NULL REFERENCES comm_handoffs(id),
    grant_id INTEGER NOT NULL REFERENCES comm_grants(id),
    grams INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS comm_prints(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_key TEXT NOT NULL UNIQUE,
    order_id INTEGER NOT NULL,
    target_id INTEGER NOT NULL,
    print_id INTEGER NOT NULL,             -- 本地原系统 prints 事实行
    grams INTEGER NOT NULL,
    receipt_id TEXT NOT NULL UNIQUE,       -- 回执凭据 id
    envelope TEXT NOT NULL,                -- JSON 回执（送总部核账）
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS comm_print_parts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    comm_print_id INTEGER NOT NULL REFERENCES comm_prints(id),
    grant_id INTEGER NOT NULL REFERENCES comm_grants(id),
    grams INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS comm_outbox(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                    -- transfer / return / print
    cred_id TEXT NOT NULL,
    envelope TEXT NOT NULL,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS comm_idem(
    op_key TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    status INTEGER NOT NULL,
    response TEXT NOT NULL,
    created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cg_order ON comm_grants(order_id);
CREATE INDEX IF NOT EXISTS idx_cg_avail
    ON comm_grants(order_id, grams, used_grams, sent_grams);
CREATE INDEX IF NOT EXISTS idx_outbox_cred ON comm_outbox(cred_id);
"""

# ---------------------------------------------------------------------------
# 总部侧
# ---------------------------------------------------------------------------
HQ_SCHEMA = """
CREATE TABLE IF NOT EXISTS hq_orders(
    order_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    box_lo TEXT NOT NULL,
    box_hi TEXT NOT NULL,
    total_grams INTEGER NOT NULL,
    op_key TEXT UNIQUE,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hq_grants(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    cred_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,                    -- allocation / transfer / return
    from_node TEXT,                        -- 拨付为空；转交/回收为来源节点
    holder TEXT NOT NULL,                  -- 当前持有节点
    grams INTEGER NOT NULL,
    used_grams INTEGER NOT NULL DEFAULT 0,
    sent_grams INTEGER NOT NULL DEFAULT 0, -- 该持有人再转出的量
    returned_grams INTEGER NOT NULL DEFAULT 0,
    envelope TEXT,
    verified TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hq_prints(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL,
    cred_id TEXT NOT NULL UNIQUE,
    factory TEXT NOT NULL,
    local_print_id INTEGER NOT NULL,
    grams INTEGER NOT NULL,
    envelope TEXT NOT NULL,
    verified TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hq_events(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_uid TEXT NOT NULL UNIQUE,        -- 重送去重（默认取 cred_id）
    cred_id TEXT NOT NULL,
    kind TEXT NOT NULL,                    -- allocation/transfer/return/print
    envelope TEXT NOT NULL,
    status TEXT NOT NULL,                  -- verified / pending / rejected
    note TEXT,
    received TEXT NOT NULL,
    processed TEXT
);
CREATE TABLE IF NOT EXISTS hq_idem(
    op_key TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    status INTEGER NOT NULL,
    response TEXT NOT NULL,
    created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hqg_order ON hq_grants(order_id);
CREATE INDEX IF NOT EXISTS idx_hqg_holder ON hq_grants(order_id, holder);
CREATE INDEX IF NOT EXISTS idx_hqp_order ON hq_prints(order_id);
CREATE INDEX IF NOT EXISTS idx_hqe_status ON hq_events(status);
"""


def ensure_factory_schema(conn):
    conn.executescript(FACTORY_SCHEMA)


def ensure_hq_schema(conn):
    conn.executescript(HQ_SCHEMA)
