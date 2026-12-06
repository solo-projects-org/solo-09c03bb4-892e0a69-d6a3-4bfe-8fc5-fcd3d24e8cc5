"""SQLite 连接与建表。

- 每个请求一个连接，请求结束自动关闭。
- 开启 WAL 与外键约束；所有写操作由 web 层的全局锁串行化。
"""
from __future__ import annotations

import os
import sqlite3
from flask import Flask, current_app, g


SCHEMA = """
CREATE TABLE IF NOT EXISTS versions (
    version    TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS string_mappings (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    version   TEXT NOT NULL REFERENCES versions(version),
    string_no TEXT NOT NULL,
    serial    TEXT NOT NULL,
    UNIQUE(version, string_no)
);

CREATE TABLE IF NOT EXISTS batches (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    filename        TEXT NOT NULL,
    declared_version TEXT,
    known_versions  TEXT NOT NULL,          -- 上传时已登记版号，JSON 数组
    status          TEXT NOT NULL DEFAULT 'pending',  -- pending / warehoused
    outcome         TEXT,                   -- ready / ambiguous / infeasible
    note            TEXT,
    uploaded_at     TEXT NOT NULL,
    confirmed_at    TEXT
);

CREATE TABLE IF NOT EXISTS batch_rows (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id  INTEGER NOT NULL REFERENCES batches(id),
    line_no   INTEGER NOT NULL,
    string_no TEXT NOT NULL,
    date      TEXT NOT NULL,
    wh        INTEGER NOT NULL,
    UNIQUE(batch_id, line_no)
);

CREATE TABLE IF NOT EXISTS batch_analysis_views (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id      INTEGER NOT NULL REFERENCES batches(id),
    version       TEXT NOT NULL,
    feasible      INTEGER NOT NULL,
    reason        TEXT,
    wh_conflict   INTEGER NOT NULL DEFAULT 0,
    string_no     TEXT NOT NULL,
    serial        TEXT,
    date          TEXT,
    wh            INTEGER,
    row_id        INTEGER REFERENCES batch_rows(id)
);

CREATE TABLE IF NOT EXISTS warehouse (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    serial       TEXT NOT NULL,
    date         TEXT NOT NULL,
    wh           INTEGER NOT NULL,
    batch_id     INTEGER NOT NULL REFERENCES batches(id),
    warehoused_at TEXT NOT NULL,
    UNIQUE(serial, date)
);

CREATE TABLE IF NOT EXISTS op_logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    event      TEXT NOT NULL,
    batch_id   INTEGER,
    detail     TEXT
);

CREATE INDEX IF NOT EXISTS idx_mapping_version ON string_mappings(version);
CREATE INDEX IF NOT EXISTS idx_views_batch ON batch_analysis_views(batch_id);
CREATE INDEX IF NOT EXISTS idx_wh_serial_date ON warehouse(serial, date);
"""


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        conn = sqlite3.connect(current_app.config["DATABASE"], timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 30000")
        g.db = conn
    return g.db


def close_db(_exc=None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db(app: Flask) -> None:
    path = app.config["DATABASE"]
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def init_app(app: Flask) -> None:
    app.teardown_appcontext(close_db)
    with app.app_context():
        init_db(app)
