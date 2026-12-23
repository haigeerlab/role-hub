"""Parameterized outbox SQL and transactional issue cancellation (C06)."""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

from role_hub.adapters import poll_store
from role_hub.core.circuit import DEFAULT_OUTBOX_MAX_ATTEMPTS, compute_outbox_backoff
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
        if target == "telegram" and action == "send_message":
            refs = issue_card_refs(conn, payload)
            if len(refs) == 1:
                project_id, issue_id = refs[0]
                state = poll_store.get_watermark(conn, project_id, f"issue_cards:{issue_id}") or {}
                payload = {**payload, "enqueued_card_revision": state.get("revision", 0)}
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
            conn.execute(
                "UPDATE outbox_events SET payload_json = json_set(payload_json, '$.message_id', ?) "
                "WHERE event_id = ? AND target = 'telegram' AND action = 'send_message'",
                (message_id, event_id),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise



def issue_card_refs(conn: sqlite3.Connection, payload: dict[str, Any]) -> list[tuple[str, int]]:
    """Resolve issue-card ownership only from recorded callback actions, never message text."""
    rows = conn.execute(
        "SELECT DISTINCT a.project_id, json_extract(a.payload_json, '$.issue_id') AS issue_id "
        "FROM json_each(?, '$.reply_markup.inline_keyboard') r JOIN json_each(r.value) b "
        "JOIN tg_callback_actions a ON 'act:' || a.action_id = json_extract(b.value, '$.callback_data') "
        "WHERE a.chat_id = ? AND a.action_type IN ('issue_pause', 'issue_resume', 'issue_cancel_request', "
        "'issue_cancel_confirm', 'issue_retry', 'issue_error_details', 'trigger_role') "
        "AND json_type(a.payload_json, '$.issue_id') = 'integer'",
        (json.dumps(payload), payload.get("chat_id")),
    ).fetchall()
    return [(str(r["project_id"]), int(r["issue_id"])) for r in rows if r["issue_id"] > 0]


def issue_card_links(conn: sqlite3.Connection, payload: dict[str, Any]) -> list:
    """Keep navigation and existing review details alongside the shared issue controls."""
    rows = []
    for buttons in (payload.get("reply_markup") or {}).get("inline_keyboard", []):
        fixed = []
        for button in buttons:
            if "url" in button:
                fixed.append(button)
            elif (data := button.get("callback_data", "")).startswith("act:"):
                if conn.execute("SELECT 1 FROM tg_callback_actions WHERE action_id = ? AND chat_id = ? "
                                "AND action_type = 'review_details'", (data[4:], payload.get("chat_id"))).fetchone():
                    fixed.append(button)
        if fixed:
            rows.append(fixed)
    return rows


def get_issue_cards(conn: sqlite3.Connection, project_id: str, issue_id: int, chat_id: int) -> dict[int, list]:
    """Recover every addressable issue card, including legacy creation and edited cards."""
    rows = conn.execute(
        "SELECT DISTINCT e.event_id, e.payload_json, COALESCE(json_extract(e.payload_json, '$.message_id'), "
        "n.message_id) AS message_id FROM outbox_events e "
        "LEFT JOIN tg_issue_creation_notices n ON n.event_id = e.event_id "
        "AND n.project_id = ? AND n.issue_id = ? "
        "WHERE e.target = 'telegram' AND e.action IN ('send_message', 'edit_reply_markup') "
        "AND json_extract(e.payload_json, '$.chat_id') = ? AND "
        "COALESCE(json_extract(e.payload_json, '$.message_id'), n.message_id) > 0 "
        "AND (e.action = 'edit_reply_markup' OR e.status = 'SENT') "
        "AND (json_type(e.payload_json, '$.reply_markup.inline_keyboard') = 'array' "
        "OR json_type(e.payload_json, '$.issue_card') = 'array') ORDER BY e.event_id",
        (project_id, issue_id, chat_id),
    ).fetchall()
    cards: dict[int, list] = {}
    for row in rows:
        payload = json.loads(row["payload_json"])
        refs = issue_card_refs(conn, payload)
        if (refs != [(project_id, issue_id)] and payload.get("issue_card") != [project_id, issue_id]
                and payload.get("creation_mother") != [project_id, issue_id]):
            continue
        message_id = int(row["message_id"])
        links = issue_card_links(conn, payload)
        if links or message_id not in cards:
            cards[message_id] = links
    return cards



def sync_issue_cards(conn: sqlite3.Connection, project_id: str, issue_id: int, chat_id: int,
                     message_id: int | None, rows: list, now: int) -> None:
    """Commit the latest keyboard and every known card edit in the same transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        key = f"issue_cards:{issue_id}"
        state = {"revision": (poll_store.get_watermark(conn, project_id, key) or {}).get("revision", 0) + 1,
                 "rows": rows}
        poll_store.set_watermark(conn, project_id, key, state, now)
        cards = get_issue_cards(conn, project_id, issue_id, chat_id)
        if message_id is not None:
            cards.setdefault(message_id, [])
        for mid, fixed in cards.items():
            payload = {"project_id": project_id, "chat_id": chat_id, "message_id": mid,
                       "issue_card": [project_id, issue_id], "card_revision": state["revision"],
                       "reply_markup": {"inline_keyboard": rows + fixed}}
            conn.execute("INSERT INTO outbox_events (target, action, payload_json, status, attempts, "
                         "next_retry_at, created_at) VALUES ('telegram', 'edit_reply_markup', ?, 'PENDING', 0, ?, ?)",
                         (json.dumps(payload, ensure_ascii=False), now, now))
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


class OutboxMethods:
    """Outbox operations on the owning store’s serialized SQLite connection."""

    # --- 9. Outbox events ---
    def enqueue_outbox(
        self, target: str, action: str, payload: dict[str, Any], *,
        notice_refs: tuple[tuple[str, int], ...] = (),
    ) -> int:
        return self._call(lambda: enqueue_outbox(
            self._conn_or_raise(), target, action, payload, notice_refs, int(time.time()),
        ))

    def get_issue_creation_notice(self, project_id: str, issue_id: int) -> dict[str, Any] | None:
        return self._call(lambda: get_issue_creation_notice(self._conn_or_raise(), project_id, issue_id))

    def issue_card_refs(self, payload: dict[str, Any]) -> list[tuple[str, int]]:
        return self._call(lambda: issue_card_refs(self._conn_or_raise(), payload))

    def issue_card_links(self, payload: dict[str, Any]) -> list:
        return self._call(lambda: issue_card_links(self._conn_or_raise(), payload))

    def sync_issue_cards(self, project_id: str, issue_id: int, chat_id: int,
                         message_id: int | None, rows: list) -> None:
        self._call(lambda: sync_issue_cards(self._conn_or_raise(), project_id, issue_id, chat_id,
                                            message_id, rows, int(time.time())))

    def fetch_due_outbox(self, *, now_ts: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        ts = int(time.time()) if now_ts is None else now_ts
        return self._call(lambda: fetch_due_outbox(self._conn_or_raise(), ts, limit))

    def mark_outbox_sent(self, event_id: int, *, message_id: int | None = None) -> None:
        self._call(lambda: mark_outbox_sent(self._conn_or_raise(), event_id, message_id))

    def mark_outbox_retry_or_dead(
        self,
        event_id: int,
        error_msg: str,
        *,
        max_attempts: int = DEFAULT_OUTBOX_MAX_ATTEMPTS,
        now_ts: int | None = None,
    ) -> str:
        ts = int(time.time()) if now_ts is None else now_ts
        return self._call(lambda: mark_outbox_retry_or_dead(
            self._conn_or_raise(), event_id, error_msg, max_attempts, ts,
        ))
