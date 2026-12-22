"""Parameterized SQL helpers for TG Phase 2 intake drafts and issue topics (C06)."""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

INTAKE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tg_intake_drafts (
  req_key            TEXT PRIMARY KEY,
  chat_id            INTEGER NOT NULL,
  thread_id          INTEGER,
  owner_id           INTEGER NOT NULL,
  main_project       TEXT NOT NULL,
  anchor_message_id  INTEGER NOT NULL,
  raw_text           TEXT NOT NULL,
  status             TEXT NOT NULL,
  confirm_version    INTEGER NOT NULL DEFAULT 1,
  plan_json          TEXT,
  created_state_json TEXT,
  preview_message_id INTEGER,
  updated_at         INTEGER NOT NULL,
  created_at         INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tg_issue_topics (
  project_id    TEXT NOT NULL,
  issue_id      INTEGER NOT NULL,
  chat_id       INTEGER NOT NULL,
  thread_id     INTEGER NOT NULL,
  title         TEXT NOT NULL,
  is_cross_repo INTEGER NOT NULL DEFAULT 0,
  rename_count  INTEGER NOT NULL DEFAULT 1,
  status        TEXT NOT NULL DEFAULT 'OPEN',
  updated_at    INTEGER NOT NULL,
  PRIMARY KEY (project_id, issue_id)
);
"""


def _now_ts() -> int:
    return int(time.time())


def _decode_draft(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    out["plan"] = json.loads(out["plan_json"]) if out.get("plan_json") else None
    out["created_state"] = json.loads(out["created_state_json"]) if out.get("created_state_json") else {}
    return out


def upsert_intake_draft(
    conn: sqlite3.Connection,
    req_key: str,
    chat_id: int,
    thread_id: int | None,
    owner_id: int,
    main_project: str,
    anchor_message_id: int,
    raw_text: str,
    *,
    status: str = "ANALYZING",
    confirm_version: int = 1,
    plan: dict[str, Any] | None = None,
    created_state: dict[str, Any] | None = None,
    preview_message_id: int | None = None,
) -> None:
    now = _now_ts()
    plan_json = json.dumps(plan, ensure_ascii=False) if plan is not None else None
    state_json = json.dumps(created_state or {}, ensure_ascii=False)
    conn.execute(
        "INSERT INTO tg_intake_drafts "
        "(req_key, chat_id, thread_id, owner_id, main_project, anchor_message_id, raw_text, "
        "status, confirm_version, plan_json, created_state_json, preview_message_id, updated_at, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(req_key) DO UPDATE SET "
        "raw_text = excluded.raw_text, status = excluded.status, confirm_version = excluded.confirm_version, "
        "plan_json = excluded.plan_json, created_state_json = excluded.created_state_json, "
        "preview_message_id = excluded.preview_message_id, updated_at = excluded.updated_at",
        (
            req_key,
            chat_id,
            thread_id,
            owner_id,
            main_project,
            anchor_message_id,
            raw_text,
            status,
            confirm_version,
            plan_json,
            state_json,
            preview_message_id,
            now,
            now,
        ),
    )


def get_intake_draft(conn: sqlite3.Connection, req_key: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM tg_intake_drafts WHERE req_key = ?", (req_key,)).fetchone()
    return _decode_draft(row)


def find_intake_mother(conn: sqlite3.Connection, project_id: str, issue_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM tg_intake_drafts WHERE status IN ('CREATED', 'PARTIAL', 'CANCELLED') "
        "AND json_extract(plan_json, '$.main_project') = ? "
        "AND json_extract(created_state_json, '$.mother_number') = ?",
        (project_id, issue_id),
    ).fetchone()
    return _decode_draft(row)


def update_intake_draft_state(
    conn: sqlite3.Connection,
    req_key: str,
    *,
    status: str | None = None,
    plan: dict[str, Any] | None = None,
    created_state: dict[str, Any] | None = None,
    confirm_version: int | None = None,
    preview_message_id: int | None = None,
    raw_text: str | None = None,
) -> None:
    updates: list[str] = ["updated_at = ?"]
    params: list[Any] = [_now_ts()]
    if status is not None:
        updates.append("status = ?")
        params.append(status)
    if plan is not None:
        updates.append("plan_json = ?")
        params.append(json.dumps(plan, ensure_ascii=False))
    if created_state is not None:
        updates.append("created_state_json = ?")
        params.append(json.dumps(created_state, ensure_ascii=False))
    if confirm_version is not None:
        updates.append("confirm_version = ?")
        params.append(confirm_version)
    if preview_message_id is not None:
        updates.append("preview_message_id = ?")
        params.append(preview_message_id)
    if raw_text is not None:
        updates.append("raw_text = ?")
        params.append(raw_text)
    params.append(req_key)
    conn.execute(f"UPDATE tg_intake_drafts SET {', '.join(updates)} WHERE req_key = ?", tuple(params))


def get_issue_topic(conn: sqlite3.Connection, project_id: str, issue_id: int) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM tg_issue_topics WHERE project_id = ? AND issue_id = ?",
        (project_id, issue_id),
    ).fetchone()
    return dict(row) if row is not None else None


def upsert_issue_topic(
    conn: sqlite3.Connection,
    project_id: str,
    issue_id: int,
    chat_id: int,
    thread_id: int,
    title: str,
    *,
    is_cross_repo: bool = False,
    rename_count: int = 1,
    status: str = "OPEN",
) -> None:
    now = _now_ts()
    conn.execute(
        "INSERT INTO tg_issue_topics "
        "(project_id, issue_id, chat_id, thread_id, title, is_cross_repo, rename_count, status, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(project_id, issue_id) DO UPDATE SET "
        "chat_id = excluded.chat_id, thread_id = excluded.thread_id, title = excluded.title, "
        "is_cross_repo = excluded.is_cross_repo, rename_count = excluded.rename_count, "
        "status = excluded.status, updated_at = excluded.updated_at",
        (project_id, issue_id, chat_id, thread_id, title, 1 if is_cross_repo else 0, rename_count, status, now),
    )


def mark_issue_topic_closed(
    conn: sqlite3.Connection,
    project_id: str,
    issue_id: int,
    *,
    title: str | None = None,
) -> None:
    now = _now_ts()
    if title is not None:
        conn.execute(
            "UPDATE tg_issue_topics SET status = 'CLOSED', title = ?, rename_count = rename_count + 1, "
            "updated_at = ? WHERE project_id = ? AND issue_id = ?",
            (title, now, project_id, issue_id),
        )
    else:
        conn.execute(
            "UPDATE tg_issue_topics SET status = 'CLOSED', updated_at = ? "
            "WHERE project_id = ? AND issue_id = ?",
            (now, project_id, issue_id),
        )


def claim_intake_draft_for_creation(conn: sqlite3.Connection, req_key: str) -> bool:
    """Atomically transition PREVIEW or PARTIAL draft to CREATING (prevents concurrent double-create)."""
    now = _now_ts()
    cur = conn.execute(
        "UPDATE tg_intake_drafts SET status = 'CREATING', updated_at = ? "
        "WHERE req_key = ? AND status IN ('PREVIEW', 'PARTIAL')",
        (now, req_key),
    )
    return cur.rowcount == 1


def mark_issue_topic_renamed(conn: sqlite3.Connection, project_id: str, issue_id: int, title: str) -> None:
    """Persist renamed title and bump rename_count immediately so retries never exceed 2 renames."""
    now = _now_ts()
    conn.execute(
        "UPDATE tg_issue_topics SET title = ?, rename_count = rename_count + 1, updated_at = ? "
        "WHERE project_id = ? AND issue_id = ?",
        (title, now, project_id, issue_id),
    )
