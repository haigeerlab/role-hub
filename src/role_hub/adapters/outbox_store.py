"""Parameterized outbox SQL and transactional issue cancellation (C06)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from role_hub.core.circuit import compute_outbox_backoff
from role_hub.core.models import CloseReason


def enqueue_outbox(
    conn: sqlite3.Connection, target: str, action: str, payload: dict[str, Any],
    notice_refs: tuple[tuple[str, int], ...], now: int,
) -> int:
    conn.execute("BEGIN IMMEDIATE")
    try:
        key = payload.get("dedupe_key")
        if isinstance(key, str) and key:
            existing = conn.execute(
                "SELECT event_id FROM outbox_events WHERE target = ? AND action = ? AND status != 'DEAD' "
                "AND json_extract(payload_json, '$.dedupe_key') = ? LIMIT 1", (target, action, key),
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT")
                return int(existing["event_id"])
        if notice_refs:
            existing = conn.execute(
                "SELECT e.event_id FROM tg_issue_creation_notices n JOIN outbox_events e "
                "ON e.event_id = n.event_id WHERE n.project_id = ? AND n.issue_id = ? AND e.status != 'DEAD'",
                notice_refs[0],
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT")
                return int(existing["event_id"])
        cur = conn.execute(
            "INSERT INTO outbox_events (target, action, payload_json, status, attempts, "
            "next_retry_at, created_at) VALUES (?, ?, ?, 'PENDING', 0, ?, ?)",
            (target, action, json.dumps(payload, ensure_ascii=False), now, now),
        )
        event_id = int(cur.lastrowid or 0)
        for project_id, issue_id in notice_refs:
            if issue_id > 0:
                conn.execute(
                    "INSERT INTO tg_issue_creation_notices (project_id, issue_id, event_id) VALUES (?, ?, ?) "
                    "ON CONFLICT(project_id, issue_id) DO UPDATE SET "
                    "event_id = excluded.event_id, message_id = NULL",
                    (project_id, issue_id, event_id),
                )
        conn.execute("COMMIT")
        return event_id
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_issue_creation_notice(conn: sqlite3.Connection, project_id: str, issue_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT n.*, e.status, e.payload_json FROM tg_issue_creation_notices n "
        "JOIN outbox_events e ON e.event_id = n.event_id WHERE n.project_id = ? AND n.issue_id = ?",
        (project_id, issue_id),
    ).fetchone()
    if row is None or row["status"] == "DEAD":
        return None
    result = dict(row)
    result["payload"] = json.loads(result.pop("payload_json"))
    return result


def fetch_due_outbox(conn: sqlite3.Connection, ts: int, limit: int) -> list[dict[str, Any]]:
    rows = (
        conn
        .execute(
            "SELECT * FROM outbox_events WHERE status = 'PENDING' AND next_retry_at <= ? "
            "ORDER BY event_id ASC LIMIT ?",
            (ts, limit),
        )
        .fetchall()
    )
    items: list[dict[str, Any]] = []
    for row in rows:
        data = dict(row)
        data["payload"] = json.loads(data["payload_json"])
        items.append(data)
    return items


def mark_outbox_sent(conn: sqlite3.Connection, event_id: int, message_id: int | None) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "UPDATE outbox_events SET status = 'SENT', last_error = NULL WHERE event_id = ?",
            (event_id,),
        )
        if message_id is not None:
            conn.execute(
                "UPDATE tg_issue_creation_notices SET message_id = ? WHERE event_id = ?",
                (message_id, event_id),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def mark_outbox_retry_or_dead(
    conn: sqlite3.Connection, event_id: int, error_msg: str, max_attempts: int, ts: int,
) -> str:
    row = conn.execute("SELECT attempts FROM outbox_events WHERE event_id = ?", (event_id,)).fetchone()
    attempts = (int(row["attempts"]) if row else 0) + 1
    if attempts >= max_attempts:
        conn.execute(
            "UPDATE outbox_events SET status = 'DEAD', attempts = ?, last_error = ? WHERE event_id = ?",
            (attempts, error_msg[:500], event_id),
        )
        return "DEAD"
    backoff = compute_outbox_backoff(attempts)
    conn.execute(
        "UPDATE outbox_events SET attempts = ?, next_retry_at = ?, last_error = ? WHERE event_id = ?",
        (attempts, ts + backoff, error_msg[:500], event_id),
    )
    return "PENDING"


def enqueue_issue_cancellation(conn: sqlite3.Connection, project_id: str, repo: str, issue_id: int, now: int) -> bool:
    return enqueue_issue_closure(conn, project_id, repo, issue_id, CloseReason.CANCELLED, now, label="cancelled")


def enqueue_issue_closure(
    conn: sqlite3.Connection, project_id: str, repo: str, issue_id: int, reason: CloseReason, now: int,
    *, label: str = "", comment: str = "",
) -> bool:
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO issue_closures (project_id, issue_id, close_reason, closed_at) "
            "VALUES (?, ?, ?, ?)",
            (project_id, issue_id, reason.value, now),
        )
        if not cur.rowcount:
            conn.execute("COMMIT")
            return False
        conn.execute(
            "UPDATE sessions SET conversation_id = NULL, status = 'RETIRED', updated_at = ? "
            "WHERE project_id = ? AND issue_id = ?",
            (now, project_id, issue_id),
        )
        shared = {"project_id": project_id, "repo": repo, "issue_id": issue_id}
        actions = []
        if label:
            actions.append(("add_label", {**shared, "labels": [label]}))
        if comment:
            actions.append(("comment", {**shared, "body": comment}))
        actions.append(("close_issue", {**shared, "reason": reason.value}))
        for action, payload in actions:
            conn.execute(
                "INSERT INTO outbox_events (target, action, payload_json, status, attempts, "
                "next_retry_at, created_at) VALUES ('github', ?, ?, 'PENDING', 0, ?, ?)",
                (action, json.dumps(payload, ensure_ascii=False), now, now),
            )
        conn.execute("COMMIT")
        return True
    except Exception:
        conn.execute("ROLLBACK")
        raise
