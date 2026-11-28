"""SQLite 连接与表结构。

所有日期均为 UTC 日，文本格式 ``YYYY-MM-DD``，按字典序排序即时间序。
数据库文件路径由环境变量 ``INSPECTION_DB`` 指定，默认 ``./inspection.db``。
"""
from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS inspection_detail (
    id        INTEGER PRIMARY KEY,
    day       TEXT NOT NULL,
    machine   TEXT NOT NULL,
    fabric    TEXT NOT NULL,
    meters    REAL NOT NULL CHECK (meters >= 0),
    defects   INTEGER NOT NULL CHECK (defects >= 0)
);
CREATE INDEX IF NOT EXISTS ix_detail_day ON inspection_detail(day);

-- 每天只允许导入一份 CSV：该表每天最多一行
CREATE TABLE IF NOT EXISTS import_batch (
    day         TEXT PRIMARY KEY,
    row_count   INTEGER NOT NULL,
    imported_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_summary (
    id        INTEGER PRIMARY KEY,
    day       TEXT NOT NULL,
    dimension TEXT NOT NULL CHECK (dimension IN ('machine','fabric')),
    key_name  TEXT NOT NULL,
    meters    REAL NOT NULL CHECK (meters >= 0),
    defects   INTEGER NOT NULL CHECK (defects >= 0),
    UNIQUE (day, dimension, key_name)
);
CREATE INDEX IF NOT EXISTS ix_summary_day ON daily_summary(day);

CREATE TABLE IF NOT EXISTS sealed_day (
    day       TEXT PRIMARY KEY,
    dimension TEXT NOT NULL CHECK (dimension IN ('machine','fabric')),
    sealed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS registered_report (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    start_day  TEXT NOT NULL,
    end_day    TEXT NOT NULL,
    machine    TEXT,
    fabric     TEXT,
    created_at TEXT NOT NULL
);
-- 封存供数校验按“区间覆盖某日”检索报表
CREATE INDEX IF NOT EXISTS ix_report_range
    ON registered_report(start_day, end_day);
"""


def db_path() -> str:
    return os.environ.get("INSPECTION_DB", os.path.join(os.getcwd(), "inspection.db"))


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), timeout=5.0)
    conn.row_factory = sqlite3.Row
    # 多线程/并发写入时等待锁，而不是立刻报错
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    """初始化表结构（应用启动时调用一次）。"""
    conn = connect()
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    """请求级连接，结束时统一关闭（WAL 下读写可并发，写自动排队）。"""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()
