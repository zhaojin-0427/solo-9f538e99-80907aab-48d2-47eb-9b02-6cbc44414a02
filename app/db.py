"""SQLite 存储：工单、段排列、纱筒、续绕单版本、步骤、实绕记录与事件。

所有进度与实绕记录只追加、不物理删除；重报通过 reports 上的
(order_id, rev, seq_in_rev) 唯一约束保证只记一笔。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_PATH = os.environ.get("WEAVING_DB", str(PROJECT_ROOT / "data" / "weaving.db"))

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS orders (
    id               TEXT PRIMARY KEY,
    title            TEXT,
    status           TEXT NOT NULL,             -- planned? 使用 in_progress|break_open|awaiting_decision|completed|no_solution
    required_blocks  INTEGER NOT NULL,
    total_cm         INTEGER NOT NULL,
    cursor_cm        INTEGER NOT NULL DEFAULT 0,
    plan_rev         INTEGER NOT NULL DEFAULT 0,
    gap_json         TEXT,
    decision_json    TEXT,
    config_json      TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS segments (
    uid          TEXT PRIMARY KEY,
    order_id     TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    ord          INTEGER NOT NULL,
    client_id    TEXT,
    kind         TEXT NOT NULL CHECK (kind IN ('waste','sample')),
    name         TEXT,
    length_cm    INTEGER NOT NULL CHECK (length_cm > 0),
    start_cm     INTEGER NOT NULL,
    end_cm       INTEGER NOT NULL,
    scrapped     INTEGER NOT NULL DEFAULT 0,
    scrap_reason TEXT,
    scraped_at   TEXT,
    UNIQUE(order_id, ord)
);

CREATE TABLE IF NOT EXISTS cones (
    uid           TEXT PRIMARY KEY,
    order_id      TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    ord           INTEGER NOT NULL,              -- 给定筒序（0 起）
    client_id     TEXT,
    label         TEXT,
    declared_cm   INTEGER NOT NULL CHECK (declared_cm > 0),
    consumed_cm   INTEGER NOT NULL DEFAULT 0,    -- 已从该筒拉出的毛长度（含拆下不回用部分）
    exhausted     INTEGER NOT NULL DEFAULT 0,
    exhausted_at  TEXT,
    UNIQUE(order_id, ord)
);

CREATE TABLE IF NOT EXISTS plan_revisions (
    order_id              TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    rev                   INTEGER NOT NULL,
    reason                TEXT NOT NULL,       -- initial|report_exhausted|rewind|scrap
    origin_cm             INTEGER NOT NULL,
    origin_seam_required INTEGER NOT NULL DEFAULT 0,
    created_at            TEXT NOT NULL,
    PRIMARY KEY (order_id, rev)
);

CREATE TABLE IF NOT EXISTS steps (
    order_id          TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    global_step_no    INTEGER NOT NULL,         -- 工单内全局单调步骤号
    rev               INTEGER NOT NULL,
    seq_in_rev        INTEGER NOT NULL,         -- 当前续绕单上的步骤号（绕工凭此报数）
    cone_uid          TEXT NOT NULL REFERENCES cones(uid),
    cone_ord          INTEGER NOT NULL,
    start_cm          INTEGER NOT NULL,
    end_cm            INTEGER NOT NULL,
    planned_cm        INTEGER NOT NULL CHECK (planned_cm > 0),
    joint_position_cm INTEGER,                  -- 行末接头；最后一步为 NULL
    joint_segment_uid TEXT,
    status            TEXT NOT NULL,            -- pending|active|done|broken|disabled
    created_at        TEXT NOT NULL,
    PRIMARY KEY (order_id, global_step_no),
    UNIQUE(order_id, rev, seq_in_rev)
);

CREATE TABLE IF NOT EXISTS reports (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id         TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    rev              INTEGER NOT NULL,
    seq_in_rev       INTEGER NOT NULL,
    global_step_no   INTEGER NOT NULL,
    actual_cm        INTEGER NOT NULL CHECK (actual_cm >= 0),
    created_at       TEXT NOT NULL,
    UNIQUE(order_id, rev, seq_in_rev),       -- 同一版续绕单同一步骤重报只记一笔
    UNIQUE(order_id, global_step_no)         -- 全局步骤号同样只允许一笔实绕
);

CREATE TABLE IF NOT EXISTS windings (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id       TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    global_step_no INTEGER NOT NULL,
    cone_uid       TEXT NOT NULL,
    from_cm        INTEGER NOT NULL,
    to_cm          INTEGER NOT NULL,
    length_cm      INTEGER NOT NULL CHECK (length_cm >= 0),
    kind           TEXT NOT NULL,                -- report|break
    ref_kind       TEXT,                        -- report|incident
    ref_id         TEXT,
    removed        INTEGER NOT NULL DEFAULT 0,-- 回拆时该段纱是否已拆下报废（不回用）
    created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS incidents (
    id            TEXT PRIMARY KEY,             -- brk_...
    order_id      TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    rev           INTEGER NOT NULL,
    seq_in_rev    INTEGER NOT NULL,
    global_step_no INTEGER NOT NULL,
    cone_uid      TEXT NOT NULL,
    wound_cm      INTEGER NOT NULL,
    at_cm         INTEGER NOT NULL,
    segment_uid   TEXT NOT NULL,
    status        TEXT NOT NULL,                -- open|resolved_rewind|resolved_scrap
    created_at    TEXT NOT NULL,
    resolved_at   TEXT,
    resolution_json TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id     TEXT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    seq          INTEGER NOT NULL,
    type         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    UNIQUE(order_id, seq)
);

-- 待核复核结果：历史报废确认与短报用尽点对不上时，在不动原台账的前提下留档。
-- 单独建表（CREATE TABLE IF NOT EXISTS），旧 SQLite 卷无需 ALTER 即可平滑升级。
CREATE TABLE IF NOT EXISTS order_reviews (
    order_id        TEXT PRIMARY KEY REFERENCES orders(id) ON DELETE CASCADE,
    previous_status TEXT NOT NULL,           -- 转入待核前的状态（如 completed）
    findings_json   TEXT NOT NULL,           -- 逐次短报的比对结果
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_segments_order ON segments(order_id, ord);
CREATE INDEX IF NOT EXISTS idx_cones_order ON cones(order_id, ord);
CREATE INDEX IF NOT EXISTS idx_steps_order_rev ON steps(order_id, rev, seq_in_rev);
CREATE INDEX IF NOT EXISTS idx_events_order ON events(order_id, seq);
CREATE INDEX IF NOT EXISTS idx_windings_order ON windings(order_id);
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    """打开一个 SQLite 连接（Row 工厂、外键开启）。"""
    path = db_path or DB_PATH
    Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(db_path: str | None = None) -> None:
    """建表（幂等）。"""
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()
