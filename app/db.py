"""SQLite 持久化层。

所有排图状态都落在一个 SQLite 文件里：
* ``batches``     批次及其标定（正对读数、读数增大时转向）
* ``photos``      照片元数据与原始度盘读数
* ``placements``  12 个固定角位 -> 照片的排图结果与确认标记
* ``meta``        单行键值：状态版本号、并列选法

写操作使用显式 ``BEGIN IMMEDIATE`` 短事务，配合 WAL 与 busy_timeout。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from .geometry import SLOT_ANGLES, TIE_STABILITY

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL UNIQUE,
    ref_reading  INTEGER NOT NULL,
    direction    TEXT NOT NULL CHECK (direction IN ('cw', 'ccw')),
    created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at   TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS photos (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id      INTEGER NOT NULL REFERENCES batches(id) ON DELETE RESTRICT,
    reading       INTEGER NOT NULL,
    stored_name   TEXT NOT NULL,
    original_name TEXT NOT NULL,
    content_type  TEXT NOT NULL DEFAULT '',
    size          INTEGER NOT NULL DEFAULT 0,
    thumb_name    TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_photos_batch ON photos(batch_id);

CREATE TABLE IF NOT EXISTS placements (
    slot_angle    INTEGER PRIMARY KEY
                  CHECK (slot_angle IN (0,30,60,90,120,150,180,210,240,270,300,330)),
    photo_id      INTEGER UNIQUE REFERENCES photos(id) ON DELETE SET NULL,
    confirmed     INTEGER NOT NULL DEFAULT 0 CHECK (confirmed IN (0,1)),
    confirmed_at  TEXT,
    updated_at    TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
"""

META_DEFAULTS: dict[str, str] = {
    "state_version": "1",
    "tie_break": TIE_STABILITY,
}


def resolve_data_dir(data_dir: str | Path | None) -> Path:
    if data_dir is None:
        data_dir = Path(__file__).resolve().parent.parent / "data"
    path = Path(data_dir)
    path.mkdir(parents=True, exist_ok=True)
    (path / "uploads").mkdir(parents=True, exist_ok=True)
    (path / "thumbs").mkdir(parents=True, exist_ok=True)
    return path


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    for key, value in META_DEFAULTS.items():
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES(?, ?)", (key, value)
        )
    # 保证 12 个角位行始终存在
    for angle in SLOT_ANGLES:
        conn.execute(
            "INSERT OR IGNORE INTO placements(slot_angle) VALUES (?)", (angle,)
        )


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def bump_version(conn: sqlite3.Connection) -> int:
    """状态版本 +1 并返回新版本号。任何排图/标定/确认变更都必须调用。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='state_version'"
        ).fetchone()
        version = int(row["value"]) + 1 if row else 1
        set_meta(conn, "state_version", str(version))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return version


def now_str() -> str:
    """本地时间字符串，与 SQLite datetime('now','localtime') 风格一致。"""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
