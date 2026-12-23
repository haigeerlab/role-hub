"""Pure parameterized SQL helpers for pinned TG dashboards and callback actions (C06)."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any

TG_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tg_pinned_dashboards (
  chat_id        INTEGER NOT NULL,
  board_kind     TEXT NOT NULL,
  thread_id      INTEGER,
  message_id     INTEGER NOT NULL,
  business_hash  TEXT NOT NULL,
  last_edited_at INTEGER NOT NULL,
  updated_at     INTEGER NOT NULL,
  PRIMARY KEY (chat_id, board_kind)
);

CREATE TABLE IF NOT EXISTS tg_callback_actions (
  action_id    TEXT PRIMARY KEY,
  chat_id      INTEGER NOT NULL,
  project_id   TEXT NOT NULL,
  action_type  TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  status       TEXT NOT NULL DEFAULT 'PENDING',
  expires_at   INTEGER NOT NULL,
  created_at   INTEGER NOT NULL,
  consumed_at  INTEGER,
  consumed_by  INTEGER
);
"""


def _now_ts() -> int:
    return int(time.time())


def get_pinned_dashboard(conn: sqlite3.Connection, chat_id: int, board_kind: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM tg_pinned_dashboards WHERE chat_id = ? AND board_kind = ?",
        (chat_id, board_kind),
    ).fetchone()
    return dict(row) if row is not None else None


def upsert_pinned_dashboard(
    conn: sqlite3.Connection,
    chat_id: int,
    board_kind: str,
    thread_id: int | None,
    message_id: int,
    business_hash: str,
    *,
    last_edited_at: int | None = None,
) -> None:
    now = _now_ts()
    edited = now if last_edited_at is None else last_edited_at
    conn.execute(
        "INSERT INTO tg_pinned_dashboards "
        "(chat_id, board_kind, thread_id, message_id, business_hash, last_edited_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(chat_id, board_kind) DO UPDATE SET "
        "thread_id = excluded.thread_id, message_id = excluded.message_id, "
        "business_hash = excluded.business_hash, last_edited_at = excluded.last_edited_at, "
        "updated_at = excluded.updated_at",
        (chat_id, board_kind, thread_id, message_id, business_hash, edited, now),
    )


def create_callback_action(
    conn: sqlite3.Connection,
    chat_id: int,
    project_id: str,
    action_type: str,
    payload: dict[str, Any],
    *,
    ttl_sec: int = 86400,
    action_id: str | None = None,
    now_ts: int | None = None,
) -> str:
    now = _now_ts() if now_ts is None else now_ts
    aid = action_id or f"cb_{uuid.uuid4().hex[:12]}"
    conn.execute(
        "INSERT INTO tg_callback_actions "
        "(action_id, chat_id, project_id, action_type, payload_json, status, expires_at, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?)",
        (aid, chat_id, project_id, action_type, json.dumps(payload, ensure_ascii=False), now + ttl_sec, now),
    )
    return aid


def consume_callback_action(
    conn: sqlite3.Connection,
    action_id: str,
    chat_id: int,
    user_id: int,
    *,
    allowed_project_ids: frozenset[str] | set[str] | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Atomically consume a one-shot callback action with chat, owner-project, TTL, and replay guards."""
    now = _now_ts() if now_ts is None else now_ts
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT * FROM tg_callback_actions WHERE action_id = ?",
            (action_id,),
        ).fetchone()
        if row is None or int(row["chat_id"]) != chat_id:
            conn.execute("ROLLBACK")
            return {"ok": False, "reason": "not_found"}
        if allowed_project_ids is not None and str(row["project_id"]) not in allowed_project_ids:
            conn.execute("ROLLBACK")
            return {"ok": False, "reason": "auth_denied"}
        if str(row["status"]) != "PENDING":
            conn.execute("ROLLBACK")
            return {"ok": False, "reason": "already_consumed"}
        payload = json.loads(str(row["payload_json"]))
        req_by = payload.get("requested_by") if isinstance(payload, dict) else None
        if req_by is not None and int(req_by) != user_id:
            conn.execute("ROLLBACK")
            return {"ok": False, "reason": "requester_mismatch"}
        if int(row["expires_at"]) <= now:
            conn.execute(
                "UPDATE tg_callback_actions SET status = 'EXPIRED' WHERE action_id = ?",
                (action_id,),
            )
            conn.execute("COMMIT")
            result = {"ok": False, "reason": "expired"}
            # Only issue cancellation may renew an expired token, never execute it.
            if str(row["action_type"]) in {"issue_cancel_request", "issue_cancel_confirm"}:
                result.update(project_id=str(row["project_id"]), payload=payload, renew_cancel=True)
            return result
        conn.execute(
            "UPDATE tg_callback_actions SET status = 'CONSUMED', consumed_at = ?, consumed_by = ? "
            "WHERE action_id = ?",
            (now, user_id, action_id),
        )
        conn.execute("COMMIT")
        return {
            "ok": True,
            "action_id": action_id,
            "project_id": str(row["project_id"]),
            "action_type": str(row["action_type"]),
            "payload": payload,
        }
    except Exception:
        conn.execute("ROLLBACK")
        raise


def revoke_callback_action(conn: sqlite3.Connection, action_id: str, chat_id: int) -> bool:
    """Atomically revoke a pending callback action (e.g. when a two-step merge is cancelled)."""
    cur = conn.execute(
        "UPDATE tg_callback_actions SET status = 'REVOKED' "
        "WHERE action_id = ? AND chat_id = ? AND status = 'PENDING'",
        (action_id, chat_id),
    )
    return cur.rowcount > 0


def list_open_circuit_breakers(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT project_id, issue_id, pair_key, round_count, last_summary, updated_at "
        "FROM circuit_breakers WHERE is_open = 1 ORDER BY updated_at DESC"
    ).fetchall()
    return [dict(row) for row in rows]


def count_running_tasks(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS cnt FROM tasks WHERE status = 'RUNNING'").fetchone()
    return int(row["cnt"]) if row is not None else 0
