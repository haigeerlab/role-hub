"""Parameterized persistence for registered managed worktrees."""

from __future__ import annotations

import sqlite3
from typing import Any


def register(
    conn: sqlite3.Connection, project_id: str, issue_id: int, lane: str, path: str, branch: str, now: int,
) -> None:
    conn.execute(
        "INSERT INTO managed_worktrees "
        "(project_id, issue_id, lane, worktree_path, branch_name, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?) "
        "ON CONFLICT(project_id, worktree_path) DO UPDATE SET "
        "status = 'ACTIVE', branch_name = excluded.branch_name, updated_at = excluded.updated_at",
        (project_id, issue_id, lane, path, branch, now, now),
    )


def is_registered(conn: sqlite3.Connection, project_id: str, path: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM managed_worktrees WHERE project_id = ? AND worktree_path = ? AND status = 'ACTIVE'",
        (project_id, path),
    ).fetchone() is not None


def list_active(conn: sqlite3.Connection, project_id: str, issue_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM managed_worktrees WHERE project_id = ? AND issue_id = ? AND status = 'ACTIVE'",
        (project_id, issue_id),
    ).fetchall()
    return [dict(row) for row in rows]


def mark_cleaned(conn: sqlite3.Connection, project_id: str, path: str, now: int) -> None:
    conn.execute(
        "UPDATE managed_worktrees SET status = 'CLEANED', updated_at = ? WHERE project_id = ? AND worktree_path = ?",
        (now, project_id, path),
    )
