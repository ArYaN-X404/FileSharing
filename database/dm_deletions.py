"""
Persistent SQLite queue for 6-hour auto-deletion of protected DM video copies.
Survives bot crashes, power loss, and container restarts (zero in-memory sleep timers).
"""

import os
import sqlite3
import time
from typing import List, Optional, Tuple

DB_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "cds.db")


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_FILE, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_deletion_table() -> None:
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scheduled_message_deletions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                lecture_msg_id INTEGER,
                created_at REAL NOT NULL,
                delete_at REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_dm_deletions_pending
            ON scheduled_message_deletions (status, delete_at)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_dm_deletions_reuse
            ON scheduled_message_deletions (chat_id, lecture_msg_id, status, delete_at)
            """
        )
        conn.commit()


def schedule_dm_deletion(
    chat_id: int,
    message_id: int,
    ttl_seconds: int = 21600,
    lecture_msg_id: Optional[int] = None,
) -> float:
    init_deletion_table()
    now = time.time()
    delete_at = now + max(60, int(ttl_seconds))
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO scheduled_message_deletions
            (chat_id, message_id, lecture_msg_id, created_at, delete_at, status)
            VALUES (?, ?, ?, ?, ?, 'pending')
            """,
            (int(chat_id), int(message_id), int(lecture_msg_id) if lecture_msg_id else None, now, delete_at),
        )
        conn.commit()
    return delete_at


def get_active_dm_copy(
    chat_id: int,
    lecture_msg_id: int,
    min_remaining_seconds: int = 300,
) -> Optional[Tuple[int, float]]:
    """Return (dm_message_id, delete_at) if student already has an unexpired DM copy."""
    init_deletion_table()
    cutoff = time.time() + max(0, int(min_remaining_seconds))
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT message_id, delete_at
            FROM scheduled_message_deletions
            WHERE chat_id = ?
              AND lecture_msg_id = ?
              AND status = 'pending'
              AND delete_at > ?
            ORDER BY delete_at DESC
            LIMIT 1
            """,
            (int(chat_id), int(lecture_msg_id), cutoff),
        ).fetchone()
    if not row:
        return None
    return int(row["message_id"]), float(row["delete_at"])


def get_due_deletions(now_ts: Optional[float] = None) -> List[Tuple[int, int, int]]:
    init_deletion_table()
    cutoff = float(now_ts if now_ts is not None else time.time())
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT id, chat_id, message_id
            FROM scheduled_message_deletions
            WHERE status = 'pending' AND delete_at <= ?
            ORDER BY delete_at ASC
            LIMIT 100
            """,
            (cutoff,),
        ).fetchall()
    return [(int(r["id"]), int(r["chat_id"]), int(r["message_id"])) for r in rows]


def mark_deletion_status(row_id: int, status: str = "deleted") -> None:
    init_deletion_table()
    with _connect() as conn:
        conn.execute(
            "UPDATE scheduled_message_deletions SET status = ? WHERE id = ?",
            (status, int(row_id)),
        )
        conn.commit()
