"""Poll watermark persistence and transactional architecture review receipts."""

from __future__ import annotations

import json
import sqlite3
from typing import Any


def get_watermark(conn: sqlite3.Connection, project_id: str, key: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT watermark_json FROM poll_watermarks WHERE project_id = ? AND feed_kind = ?",
                       (project_id, key)).fetchone()
    return json.loads(str(row["watermark_json"])) if row is not None else None


def set_watermark(conn: sqlite3.Connection, project_id: str, key: str, data: dict[str, Any], now: int) -> None:
    conn.execute("INSERT INTO poll_watermarks (project_id, feed_kind, watermark_json, updated_at) "
                 "VALUES (?, ?, ?, ?) ON CONFLICT(project_id, feed_kind) DO UPDATE SET "
                 "watermark_json = excluded.watermark_json, updated_at = excluded.updated_at",
                 (project_id, key, json.dumps(data, ensure_ascii=False), now))


def record_architecture_review(conn: sqlite3.Connection, project_id: str, repo: str, pr_number: int,
                               evidence: dict[str, Any], body: str, now: int) -> None:
    key = f"pr_arch_review:{pr_number}"
    payload = {"project_id": project_id, "repo": repo, "issue_id": pr_number, "body": body}
    conn.execute("BEGIN IMMEDIATE")
    try:
        old = get_watermark(conn, project_id, key) or {}
        fields = ("base", "head", "branch", "state", "author_host", "backend", "cross_vendor_verified")
        if not all(old.get(field) == evidence.get(field) for field in fields):
            conn.execute("INSERT INTO outbox_events (target, action, payload_json, status, attempts, "
                         "next_retry_at, created_at) VALUES ('github', 'review_comment', ?, 'PENDING', 0, ?, ?)",
                         (json.dumps(payload, ensure_ascii=False), now, now))
        set_watermark(conn, project_id, key, evidence, now)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
