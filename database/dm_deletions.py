"""
Durable queue for 6-hour auto-deletion of protected DM video copies.

Primary backend: Supabase Postgres `public.scheduled_message_deletions`
  (survives Koyeb ephemeral container restarts & redeploys!).
Automatic fallback: Local SQLite WAL (`cds.db`) whenever Supabase is
  unconfigured, temporarily unreachable, or migration 001 is not yet applied.
"""

import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

log = logging.getLogger("DMDeletions")

DB_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "cds.db")
_SUPABASE_BACKOFF_UNTIL = 0.0
_SUPABASE_BACKOFF_SEC = 60.0


def _get_supabase_cfg() -> Tuple[bool, str, str]:
    enabled = os.environ.get("USE_SUPABASE", "false").lower() == "true"
    url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    key = (os.environ.get("SUPABASE_KEY") or os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")).strip()
    if enabled and url and key and time.monotonic() >= _SUPABASE_BACKOFF_UNTIL:
        return True, url, key
    return False, url, key


def _sb_headers(key: str, prefer: str = "return=representation") -> dict:
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": prefer,
    }


def _sb_backoff(err: Exception) -> None:
    global _SUPABASE_BACKOFF_UNTIL
    _SUPABASE_BACKOFF_UNTIL = time.monotonic() + _SUPABASE_BACKOFF_SEC
    log.warning(f"[DMDeletions] Supabase unavailable ({err}); falling back to SQLite for {_SUPABASE_BACKOFF_SEC:.0f}s.")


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
    ttl = max(60, int(ttl_seconds))
    now = time.time()
    delete_at = now + ttl
    lec_id = int(lecture_msg_id) if lecture_msg_id else None

    use_sb, sb_url, sb_key = _get_supabase_cfg()
    if use_sb:
        try:
            import requests
            delete_at_iso = (datetime.now(timezone.utc) + timedelta(seconds=ttl)).isoformat()
            res = requests.post(
                f"{sb_url}/rest/v1/scheduled_message_deletions",
                json={
                    "chat_id": int(chat_id),
                    "message_id": int(message_id),
                    "lecture_msg_id": lec_id,
                    "delete_at": delete_at_iso,
                    "status": "pending",
                },
                headers=_sb_headers(sb_key, prefer="return=minimal"),
                timeout=6,
            )
            if res.status_code in (200, 201, 204):
                return delete_at
            _sb_backoff(RuntimeError(f"HTTP {res.status_code}"))
        except Exception as exc:
            _sb_backoff(exc)

    init_deletion_table()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO scheduled_message_deletions
            (chat_id, message_id, lecture_msg_id, created_at, delete_at, status)
            VALUES (?, ?, ?, ?, ?, 'pending')
            """,
            (int(chat_id), int(message_id), lec_id, now, delete_at),
        )
        conn.commit()
    return delete_at


def get_active_dm_copy(
    chat_id: int,
    lecture_msg_id: int,
    min_remaining_seconds: int = 300,
) -> Optional[Tuple[int, float]]:
    """Return (dm_message_id, delete_at) if student already has an unexpired DM copy."""
    min_rem = max(0, int(min_remaining_seconds))

    use_sb, sb_url, sb_key = _get_supabase_cfg()
    if use_sb:
        try:
            import requests
            cutoff_iso = (datetime.now(timezone.utc) + timedelta(seconds=min_rem)).isoformat()
            res = requests.get(
                f"{sb_url}/rest/v1/scheduled_message_deletions",
                params={
                    "chat_id": f"eq.{int(chat_id)}",
                    "lecture_msg_id": f"eq.{int(lecture_msg_id)}",
                    "status": "eq.pending",
                    "delete_at": f"gt.{cutoff_iso}",
                    "select": "message_id,delete_at",
                    "order": "delete_at.desc",
                    "limit": "1",
                },
                headers=_sb_headers(sb_key),
                timeout=5,
            )
            if res.status_code == 200:
                rows = res.json()
                if isinstance(rows, list) and rows:
                    row = rows[0]
                    dt = datetime.fromisoformat(str(row["delete_at"]).replace("Z", "+00:00"))
                    return int(row["message_id"]), float(dt.timestamp())
                return None
            _sb_backoff(RuntimeError(f"HTTP {res.status_code}"))
        except Exception as exc:
            _sb_backoff(exc)

    init_deletion_table()
    cutoff = time.time() + min_rem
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
    cutoff = float(now_ts if now_ts is not None else time.time())
    results: List[Tuple[int, int, int]] = []

    use_sb, sb_url, sb_key = _get_supabase_cfg()
    if use_sb:
        try:
            import requests
            cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat()
            res = requests.get(
                f"{sb_url}/rest/v1/scheduled_message_deletions",
                params={
                    "status": "eq.pending",
                    "delete_at": f"lte.{cutoff_iso}",
                    "select": "id,chat_id,message_id",
                    "order": "delete_at.asc",
                    "limit": "100",
                },
                headers=_sb_headers(sb_key),
                timeout=6,
            )
            if res.status_code == 200:
                rows = res.json()
                if isinstance(rows, list):
                    return [(int(r["id"]), int(r["chat_id"]), int(r["message_id"])) for r in rows]
            _sb_backoff(RuntimeError(f"HTTP {res.status_code}"))
        except Exception as exc:
            _sb_backoff(exc)

    init_deletion_table()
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
    results.extend((int(r["id"]), int(r["chat_id"]), int(r["message_id"])) for r in rows)
    return results


def mark_deletion_status(row_id: int, status: str = "deleted") -> None:
    safe_status = status if status in ("pending", "deleted", "gone", "failed") else "deleted"

    use_sb, sb_url, sb_key = _get_supabase_cfg()
    if use_sb:
        try:
            import requests
            res = requests.patch(
                f"{sb_url}/rest/v1/scheduled_message_deletions?id=eq.{int(row_id)}",
                json={"status": safe_status},
                headers=_sb_headers(sb_key, prefer="return=minimal"),
                timeout=5,
            )
            if res.status_code in (200, 204):
                return
            _sb_backoff(RuntimeError(f"HTTP {res.status_code}"))
        except Exception as exc:
            _sb_backoff(exc)

    init_deletion_table()
    with _connect() as conn:
        conn.execute(
            "UPDATE scheduled_message_deletions SET status = ? WHERE id = ?",
            (safe_status, int(row_id)),
        )
        conn.commit()
