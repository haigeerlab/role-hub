"""SQLite WAL state store serialized on a dedicated single-thread executor (C06, C11)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, TypeVar

from role_hub.adapters import intake_store, tg_store
from role_hub.core.circuit import (
    DEFAULT_OUTBOX_MAX_ATTEMPTS,
    compute_outbox_backoff,
    evaluate_idempotency_claim,
    should_kill_recovered_process,
)
from role_hub.core.models import (
    CloseReason,
    ErrorCode,
    IdemState,
    ProcessFingerprint,
    SignoffRecord,
    SignoffStatus,
    TaskStatus,
)

T = TypeVar("T")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS idempotency_keys (
  idem_key      TEXT PRIMARY KEY,
  request_hash  TEXT NOT NULL,
  task_id       TEXT,
  state         TEXT NOT NULL,
  response_json TEXT,
  started_at    INTEGER NOT NULL,
  created_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  project_id      TEXT NOT NULL,
  issue_id        INTEGER NOT NULL,
  role_id         TEXT NOT NULL,
  conversation_id TEXT,
  turn_count      INTEGER NOT NULL DEFAULT 0,
  status          TEXT NOT NULL,
  updated_at      INTEGER NOT NULL,
  PRIMARY KEY (project_id, issue_id, role_id)
);

CREATE TABLE IF NOT EXISTS tasks (
  task_id         TEXT PRIMARY KEY,
  project_id      TEXT NOT NULL,
  issue_id        INTEGER NOT NULL,
  from_role       TEXT NOT NULL,
  to_role         TEXT NOT NULL,
  mode            TEXT NOT NULL,
  status          TEXT NOT NULL,
  generation      INTEGER NOT NULL DEFAULT 0,
  pgid            INTEGER,
  proc_start_time INTEGER,
  cmd_fingerprint TEXT,
  payload_json    TEXT NOT NULL,
  result_json     TEXT,
  error_code      TEXT,
  is_read         INTEGER NOT NULL DEFAULT 0,
  created_at      INTEGER NOT NULL,
  updated_at      INTEGER NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_running_unique
  ON tasks(project_id, issue_id, to_role) WHERE status = 'RUNNING';

CREATE TABLE IF NOT EXISTS circuit_breakers (
  project_id   TEXT NOT NULL,
  issue_id     INTEGER NOT NULL,
  pair_key     TEXT NOT NULL,
  round_count  INTEGER NOT NULL DEFAULT 0,
  is_open      INTEGER NOT NULL DEFAULT 0,
  last_summary TEXT,
  updated_at   INTEGER NOT NULL,
  PRIMARY KEY (project_id, issue_id, pair_key)
);

CREATE TABLE IF NOT EXISTS project_cursors (
  project_id         TEXT PRIMARY KEY,
  last_green_sha     TEXT,
  last_deploy_sha    TEXT,
  current_generation INTEGER NOT NULL DEFAULT 0,
  last_patrol_date   TEXT
);

CREATE TABLE IF NOT EXISTS tg_bot_cursors (
  bot_id         TEXT PRIMARY KEY,
  last_update_id INTEGER NOT NULL DEFAULT 0,
  updated_at     INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS deploy_batches (
  deploy_key     TEXT PRIMARY KEY,
  project_id     TEXT NOT NULL,
  deploy_sha     TEXT NOT NULL,
  generation     INTEGER NOT NULL,
  issue_ids_json TEXT NOT NULL,
  status         TEXT NOT NULL,
  created_at     INTEGER NOT NULL,
  updated_at     INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS signoffs (
  project_id  TEXT NOT NULL,
  issue_id    INTEGER NOT NULL,
  role_id     TEXT NOT NULL,
  task_id     TEXT NOT NULL,
  deploy_sha  TEXT NOT NULL,
  generation  INTEGER NOT NULL DEFAULT 0,
  status      TEXT NOT NULL,
  updated_at  INTEGER NOT NULL,
  PRIMARY KEY (project_id, issue_id, role_id)
);

CREATE TABLE IF NOT EXISTS outbox_events (
  event_id      INTEGER PRIMARY KEY AUTOINCREMENT,
  target        TEXT NOT NULL,
  action        TEXT NOT NULL,
  payload_json  TEXT NOT NULL,
  status        TEXT NOT NULL DEFAULT 'PENDING',
  attempts      INTEGER NOT NULL DEFAULT 0,
  next_retry_at INTEGER NOT NULL,
  last_error    TEXT,
  created_at    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tg_issue_creation_notices (
  project_id  TEXT NOT NULL,
  issue_id    INTEGER NOT NULL,
  event_id    INTEGER NOT NULL REFERENCES outbox_events(event_id),
  message_id  INTEGER,
  PRIMARY KEY (project_id, issue_id)
);

CREATE TABLE IF NOT EXISTS issue_closures (
  project_id   TEXT NOT NULL,
  issue_id     INTEGER NOT NULL,
  close_reason TEXT NOT NULL,
  task_id      TEXT,
  closed_at    INTEGER NOT NULL,
  PRIMARY KEY (project_id, issue_id)
);

CREATE TABLE IF NOT EXISTS checklist_items (
  project_id TEXT NOT NULL,
  issue_id   INTEGER NOT NULL,
  item_id    TEXT NOT NULL,
  prefix     TEXT NOT NULL,
  checked    INTEGER NOT NULL DEFAULT 0,
  text       TEXT NOT NULL,
  updated_at INTEGER NOT NULL,
  PRIMARY KEY (project_id, issue_id, item_id)
);

CREATE TABLE IF NOT EXISTS managed_worktrees (
  project_id    TEXT NOT NULL,
  issue_id      INTEGER NOT NULL,
  lane          TEXT NOT NULL,
  worktree_path TEXT NOT NULL,
  branch_name   TEXT NOT NULL,
  status        TEXT NOT NULL,
  created_at    INTEGER NOT NULL,
  updated_at    INTEGER NOT NULL,
  PRIMARY KEY (project_id, worktree_path)
);

CREATE TABLE IF NOT EXISTS topic_bindings (
  tg_chat_id  INTEGER NOT NULL,
  thread_id   INTEGER NOT NULL,
  project_id  TEXT NOT NULL,
  lane        TEXT NOT NULL DEFAULT 'dev-hotfix',
  updated_at  INTEGER NOT NULL,
  PRIMARY KEY (tg_chat_id, thread_id)
);

CREATE TABLE IF NOT EXISTS tg_status_cards (
  project_id     TEXT NOT NULL,
  issue_id       INTEGER NOT NULL,
  chat_id        INTEGER NOT NULL,
  thread_id      INTEGER,
  message_id     INTEGER NOT NULL,
  last_text_hash TEXT NOT NULL,
  updated_at     INTEGER NOT NULL,
  PRIMARY KEY (project_id, issue_id)
);

CREATE TABLE IF NOT EXISTS poll_watermarks (
  project_id     TEXT NOT NULL,
  feed_kind      TEXT NOT NULL,
  watermark_json TEXT NOT NULL,
  updated_at     INTEGER NOT NULL,
  PRIMARY KEY (project_id, feed_kind)
);
"""


def _now_ts() -> int:
    return int(time.time())


def _new_task_id() -> str:
    return f"tsk_{uuid.uuid4().hex[:12]}"


class RoleHubStore:
    """Thread-safe SQLite WAL store backed by a single-thread executor."""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            parent = Path(self._db_path).parent
            parent.mkdir(parents=True, exist_ok=True)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="role-hub-sqlite")
        self._conn: sqlite3.Connection | None = None
        self._call(self._init_conn)

    def _init_conn(self) -> None:
        conn = sqlite3.connect(self._db_path, isolation_level=None, check_same_thread=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.executescript(_SCHEMA_SQL)
        conn.executescript(tg_store.TG_SCHEMA_SQL)
        conn.executescript(intake_store.INTAKE_SCHEMA_SQL)
        self._conn = conn

    def _conn_or_raise(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("store connection is closed")
        return self._conn

    def _call(self, fn: Callable[[], T]) -> T:
        return self._executor.submit(fn).result()

    async def _acall(self, fn: Callable[[], T]) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, fn)

    def close(self) -> None:
        def _close() -> None:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

        self._call(_close)
        self._executor.shutdown(wait=True)

    # --- Table inspection helper (used by tests/doctor) ---
    def list_tables(self) -> list[str]:
        def _op() -> list[str]:
            rows = (
                self._conn_or_raise()
                .execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
                .fetchall()
            )
            return [str(row["name"]) for row in rows]

        return self._call(_op)

    # --- 1. Idempotency keys ---
    def claim_idempotency_key(
        self,
        idem_key: str,
        request_hash: str,
        *,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            conn = self._conn_or_raise()
            now = _now_ts()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO idempotency_keys "
                    "(idem_key, request_hash, task_id, state, response_json, started_at, created_at) "
                    "VALUES (?, ?, ?, ?, NULL, ?, ?)",
                    (idem_key, request_hash, task_id, IdemState.IN_PROGRESS.value, now, now),
                )
                conn.execute("COMMIT")
                return {"action": "PROCEED", "error_code": None, "response": None, "task_id": task_id}
            except sqlite3.IntegrityError:
                row = conn.execute(
                    "SELECT request_hash, task_id, state, response_json FROM idempotency_keys WHERE idem_key = ?",
                    (idem_key,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise
                action, err_code = evaluate_idempotency_claim(row["state"], row["request_hash"], request_hash)
                if action == "PROCEED":
                    conn.execute(
                        "UPDATE idempotency_keys SET state = ?, task_id = ?, started_at = ? WHERE idem_key = ?",
                        (IdemState.IN_PROGRESS.value, task_id or row["task_id"], now, idem_key),
                    )
                conn.execute("COMMIT")
                parsed_resp = json.loads(row["response_json"]) if row["response_json"] else None
                return {
                    "action": action,
                    "error_code": err_code,
                    "response": parsed_resp,
                    "task_id": row["task_id"],
                }
            except Exception:
                conn.execute("ROLLBACK")
                raise

        return self._call(_op)

    async def aclaim_idempotency_key(
        self,
        idem_key: str,
        request_hash: str,
        *,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        return await asyncio.get_running_loop().run_in_executor(
            None, lambda: self.claim_idempotency_key(idem_key, request_hash, task_id=task_id)
        )

    def complete_idempotency_key(
        self,
        idem_key: str,
        state: IdemState,
        *,
        response: dict[str, Any] | None = None,
        task_id: str | None = None,
    ) -> None:
        def _op() -> None:
            conn = self._conn_or_raise()
            resp_json = json.dumps(response, ensure_ascii=False) if response is not None else None
            conn.execute(
                "UPDATE idempotency_keys SET state = ?, response_json = ?, task_id = COALESCE(?, task_id) "
                "WHERE idem_key = ?",
                (state.value, resp_json, task_id, idem_key),
            )

        self._call(_op)

    def get_idempotency_key(self, idem_key: str) -> dict[str, Any] | None:
        def _op() -> dict[str, Any] | None:
            row = (
                self._conn_or_raise()
                .execute("SELECT * FROM idempotency_keys WHERE idem_key = ?", (idem_key,))
                .fetchone()
            )
            return dict(row) if row is not None else None

        return self._call(_op)

    # --- 2. Sessions ---
    def get_session(self, project_id: str, issue_id: int, role_id: str) -> dict[str, Any] | None:
        def _op() -> dict[str, Any] | None:
            row = (
                self._conn_or_raise()
                .execute(
                    "SELECT * FROM sessions WHERE project_id = ? AND issue_id = ? AND role_id = ?",
                    (project_id, issue_id, role_id),
                )
                .fetchone()
            )
            return dict(row) if row is not None else None

        return self._call(_op)

    def upsert_session(
        self,
        project_id: str,
        issue_id: int,
        role_id: str,
        conversation_id: str | None,
        turn_count: int,
        status: str = "ACTIVE",
    ) -> None:
        def _op() -> None:
            now = _now_ts()
            self._conn_or_raise().execute(
                "INSERT INTO sessions (project_id, issue_id, role_id, conversation_id, turn_count, status, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(project_id, issue_id, role_id) DO UPDATE SET "
                "conversation_id = excluded.conversation_id, turn_count = excluded.turn_count, "
                "status = excluded.status, updated_at = excluded.updated_at",
                (project_id, issue_id, role_id, conversation_id, turn_count, status, now),
            )

        self._call(_op)

    def retire_sessions_for_issue(self, project_id: str, issue_id: int) -> int:
        def _op() -> int:
            cur = self._conn_or_raise().execute(
                "UPDATE sessions SET conversation_id = NULL, status = 'RETIRED', updated_at = ? "
                "WHERE project_id = ? AND issue_id = ?",
                (_now_ts(), project_id, issue_id),
            )
            return cur.rowcount

        return self._call(_op)

    # --- 3. Tasks ---
    def create_task(
        self,
        *,
        project_id: str,
        issue_id: int,
        from_role: str,
        to_role: str,
        mode: str,
        payload: dict[str, Any],
        status: TaskStatus = TaskStatus.QUEUED,
        generation: int = 0,
        task_id: str | None = None,
    ) -> str:
        tid = task_id or _new_task_id()

        def _op() -> str:
            now = _now_ts()
            self._conn_or_raise().execute(
                "INSERT INTO tasks (task_id, project_id, issue_id, from_role, to_role, mode, status, "
                "generation, payload_json, is_read, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (
                    tid,
                    project_id,
                    issue_id,
                    from_role,
                    to_role,
                    mode,
                    status.value,
                    generation,
                    json.dumps(payload, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            return tid

        return self._call(_op)

    def try_mark_task_running(
        self,
        task_id: str,
        *,
        fingerprint: ProcessFingerprint | None = None,
    ) -> bool:
        def _op() -> bool:
            conn = self._conn_or_raise()
            try:
                cur = conn.execute(
                    "UPDATE tasks SET status = ?, pgid = ?, proc_start_time = ?, cmd_fingerprint = ?, updated_at = ? "
                    "WHERE task_id = ?",
                    (
                        TaskStatus.RUNNING.value,
                        fingerprint.pgid if fingerprint else None,
                        fingerprint.proc_start_time if fingerprint else None,
                        fingerprint.cmd_fingerprint if fingerprint else None,
                        _now_ts(),
                        task_id,
                    ),
                )
                return cur.rowcount == 1
            except sqlite3.IntegrityError:
                return False

        return self._call(_op)

    def update_task_fingerprint(self, task_id: str, fingerprint: ProcessFingerprint) -> None:
        def _op() -> None:
            self._conn_or_raise().execute(
                "UPDATE tasks SET pgid = ?, proc_start_time = ?, cmd_fingerprint = ?, updated_at = ? WHERE task_id = ?",
                (fingerprint.pgid, fingerprint.proc_start_time, fingerprint.cmd_fingerprint, _now_ts(), task_id),
            )

        self._call(_op)

    def complete_task(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        result: dict[str, Any] | None = None,
        error_code: ErrorCode | str | None = None,
    ) -> None:
        def _op() -> None:
            err = error_code.value if isinstance(error_code, ErrorCode) else error_code
            self._conn_or_raise().execute(
                "UPDATE tasks SET status = ?, result_json = ?, error_code = ?, pgid = NULL, "
                "proc_start_time = NULL, cmd_fingerprint = NULL, updated_at = ? WHERE task_id = ?",
                (
                    status.value,
                    json.dumps(result, ensure_ascii=False) if result is not None else None,
                    err,
                    _now_ts(),
                    task_id,
                ),
            )

        self._call(_op)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        def _op() -> dict[str, Any] | None:
            row = self._conn_or_raise().execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                return None
            data = dict(row)
            data["payload"] = json.loads(data["payload_json"])
            data["result"] = json.loads(data["result_json"]) if data["result_json"] else None
            return data

        return self._call(_op)

    def list_inbox(
        self,
        project_id: str,
        *,
        issue_id: int | None = None,
        unread_only: bool = False,
        mark_read: bool = False,
    ) -> list[dict[str, Any]]:
        def _op() -> list[dict[str, Any]]:
            conn = self._conn_or_raise()
            clauses = ["project_id = ?", "status NOT IN ('QUEUED', 'RUNNING')"]
            params: list[Any] = [project_id]
            if issue_id is not None:
                clauses.append("issue_id = ?")
                params.append(issue_id)
            if unread_only:
                clauses.append("is_read = 0")
            sql = "SELECT * FROM tasks WHERE " + " AND ".join(clauses) + " ORDER BY updated_at ASC"
            rows = conn.execute(sql, tuple(params)).fetchall()
            items: list[dict[str, Any]] = []
            task_ids: list[str] = []
            for row in rows:
                data = dict(row)
                data["payload"] = json.loads(data["payload_json"])
                data["result"] = json.loads(data["result_json"]) if data["result_json"] else None
                items.append(data)
                task_ids.append(str(data["task_id"]))
            if mark_read and task_ids:
                placeholders = ",".join("?" for _ in task_ids)
                conn.execute(f"UPDATE tasks SET is_read = 1 WHERE task_id IN ({placeholders})", tuple(task_ids))
            return items

        return self._call(_op)

    def has_active_issue_tasks(self, project_id: str, issue_id: int) -> bool:
        return self._call(lambda: self._conn_or_raise().execute(
            "SELECT 1 FROM tasks WHERE project_id = ? AND issue_id = ? AND status IN ('QUEUED', 'RUNNING') LIMIT 1",
            (project_id, issue_id),
        ).fetchone() is not None)

    def count_active_tasks(self) -> int:
        def _op() -> int:
            row = (
                self._conn_or_raise()
                .execute("SELECT COUNT(*) AS cnt FROM tasks WHERE status IN ('QUEUED', 'RUNNING')")
                .fetchone()
            )
            return int(row["cnt"]) if row else 0

        return self._call(_op)

    # --- Crash recovery (C05) ---
    def recover_in_progress_on_startup(
        self,
        live_inspector: Callable[[int], ProcessFingerprint | None],
        kill_pgid: Callable[[int], None],
    ) -> dict[str, Any]:
        """Verify (pgid, proc_start_time, cmd_fingerprint) before killing orphans; reset to FAILED_RETRYABLE."""

        def _op() -> dict[str, Any]:
            conn = self._conn_or_raise()
            killed: list[int] = []
            skipped_mismatch: list[int] = []
            reset_tasks: list[str] = []
            reset_idem: list[str] = []

            conn.execute("BEGIN IMMEDIATE")
            try:
                rows = conn.execute(
                    "SELECT task_id, pgid, proc_start_time, cmd_fingerprint FROM tasks WHERE status = 'RUNNING'"
                ).fetchall()
                for row in rows:
                    tid = str(row["task_id"])
                    if row["pgid"] is not None and row["proc_start_time"] is not None and row["cmd_fingerprint"]:
                        recorded = ProcessFingerprint(
                            pgid=int(row["pgid"]),
                            proc_start_time=int(row["proc_start_time"]),
                            cmd_fingerprint=str(row["cmd_fingerprint"]),
                        )
                        live = live_inspector(recorded.pgid)
                        if should_kill_recovered_process(recorded, live):
                            kill_pgid(recorded.pgid)
                            killed.append(recorded.pgid)
                        else:
                            skipped_mismatch.append(recorded.pgid)
                    conn.execute(
                        "UPDATE tasks SET status = ?, pgid = NULL, proc_start_time = NULL, "
                        "cmd_fingerprint = NULL, updated_at = ? WHERE task_id = ?",
                        (TaskStatus.FAILED_RETRYABLE.value, _now_ts(), tid),
                    )
                    reset_tasks.append(tid)

                idem_rows = conn.execute(
                    "SELECT idem_key FROM idempotency_keys WHERE state = ?",
                    (IdemState.IN_PROGRESS.value,),
                ).fetchall()
                for irow in idem_rows:
                    ikey = str(irow["idem_key"])
                    conn.execute(
                        "UPDATE idempotency_keys SET state = ? WHERE idem_key = ?",
                        (IdemState.FAILED_RETRYABLE.value, ikey),
                    )
                    reset_idem.append(ikey)

                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return {
                "killed_pgids": killed,
                "skipped_mismatch_pgids": skipped_mismatch,
                "reset_tasks": reset_tasks,
                "reset_idempotency_keys": reset_idem,
            }

        return self._call(_op)

    # --- 4. Circuit breakers ---
    def get_circuit(self, project_id: str, issue_id: int, pair_key: str) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            row = (
                self._conn_or_raise()
                .execute(
                    "SELECT * FROM circuit_breakers WHERE project_id = ? AND issue_id = ? AND pair_key = ?",
                    (project_id, issue_id, pair_key),
                )
                .fetchone()
            )
            if row is None:
                return {"round_count": 0, "is_open": 0, "last_summary": None}
            return dict(row)

        return self._call(_op)

    def save_circuit(
        self,
        project_id: str,
        issue_id: int,
        pair_key: str,
        round_count: int,
        is_open: bool,
        last_summary: str | None,
    ) -> None:
        def _op() -> None:
            self._conn_or_raise().execute(
                "INSERT INTO circuit_breakers "
                "(project_id, issue_id, pair_key, round_count, is_open, last_summary, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(project_id, issue_id, pair_key) DO UPDATE SET "
                "round_count = excluded.round_count, is_open = excluded.is_open, "
                "last_summary = excluded.last_summary, updated_at = excluded.updated_at",
                (project_id, issue_id, pair_key, round_count, 1 if is_open else 0, last_summary, _now_ts()),
            )

        self._call(_op)

    # --- 5. Project cursors ---
    def get_project_cursor(self, project_id: str) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            row = (
                self._conn_or_raise()
                .execute("SELECT * FROM project_cursors WHERE project_id = ?", (project_id,))
                .fetchone()
            )
            if row is None:
                return {
                    "project_id": project_id,
                    "last_green_sha": None,
                    "last_deploy_sha": None,
                    "current_generation": 0,
                    "last_patrol_date": None,
                }
            return dict(row)

        return self._call(_op)

    def bump_project_generation(self, project_id: str, deploy_sha: str) -> int:
        def _op() -> int:
            conn = self._conn_or_raise()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT current_generation FROM project_cursors WHERE project_id = ?", (project_id,)
                ).fetchone()
                new_gen = (int(row["current_generation"]) if row else 0) + 1
                conn.execute(
                    "INSERT INTO project_cursors (project_id, last_deploy_sha, current_generation) "
                    "VALUES (?, ?, ?) "
                    "ON CONFLICT(project_id) DO UPDATE SET "
                    "last_deploy_sha = excluded.last_deploy_sha, current_generation = excluded.current_generation",
                    (project_id, deploy_sha, new_gen),
                )
                conn.execute("COMMIT")
                return new_gen
            except Exception:
                conn.execute("ROLLBACK")
                raise

        return self._call(_op)

    def advance_last_green_sha(self, project_id: str, deploy_sha: str, generation: int) -> bool:
        def _op() -> bool:
            conn = self._conn_or_raise()
            cur = conn.execute(
                "UPDATE project_cursors SET last_green_sha = ? WHERE project_id = ? AND current_generation = ?",
                (deploy_sha, project_id, generation),
            )
            return cur.rowcount == 1

        return self._call(_op)

    def set_last_patrol_date(self, project_id: str, date_str: str) -> None:
        def _op() -> None:
            self._conn_or_raise().execute(
                "INSERT INTO project_cursors (project_id, last_patrol_date) VALUES (?, ?) "
                "ON CONFLICT(project_id) DO UPDATE SET last_patrol_date = excluded.last_patrol_date",
                (project_id, date_str),
            )

        self._call(_op)

    # --- 6. Bot-level TG cursors (persist task FIRST, advance cursor in SAME tx) ---
    def get_tg_cursor(self, bot_id: str) -> int:
        def _op() -> int:
            row = (
                self._conn_or_raise()
                .execute("SELECT last_update_id FROM tg_bot_cursors WHERE bot_id = ?", (bot_id,))
                .fetchone()
            )
            return int(row["last_update_id"]) if row else 0

        return self._call(_op)

    def advance_tg_cursor(self, bot_id: str, update_id: int) -> None:
        """Advance Bot-level TG update cursor for terminally discarded updates (poison-pill/unbound)."""

        def _op() -> None:
            conn = self._conn_or_raise()
            now = _now_ts()
            conn.execute(
                "INSERT INTO tg_bot_cursors (bot_id, last_update_id, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(bot_id) DO UPDATE SET "
                "last_update_id = MAX(tg_bot_cursors.last_update_id, excluded.last_update_id), "
                "updated_at = excluded.updated_at",
                (bot_id, update_id, now),
            )
            conn.commit()

        self._call(_op)

    def enqueue_task_and_advance_tg_cursor(
        self,
        *,
        bot_id: str,
        update_id: int,
        idem_key: str,
        request_hash: str,
        task_spec: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Atomically persist idempotency claim + optional task BEFORE advancing Bot-level update cursor."""

        def _op() -> dict[str, Any]:
            conn = self._conn_or_raise()
            now = _now_ts()
            conn.execute("BEGIN IMMEDIATE")
            try:
                task_id: str | None = None
                action = "PROCEED"
                err_code: ErrorCode | None = None
                parsed_resp: dict[str, Any] | None = None
                inserted_new_key = False
                try:
                    if task_spec is not None:
                        task_id = task_spec.get("task_id") or _new_task_id()
                    conn.execute(
                        "INSERT INTO idempotency_keys "
                        "(idem_key, request_hash, task_id, state, response_json, started_at, created_at) "
                        "VALUES (?, ?, ?, ?, NULL, ?, ?)",
                        (idem_key, request_hash, task_id, IdemState.IN_PROGRESS.value, now, now),
                    )
                    inserted_new_key = True
                except sqlite3.IntegrityError:
                    row = conn.execute(
                        "SELECT request_hash, task_id, state, response_json FROM idempotency_keys WHERE idem_key = ?",
                        (idem_key,),
                    ).fetchone()
                    if row is not None:
                        action, err_code = evaluate_idempotency_claim(row["state"], row["request_hash"], request_hash)
                        task_id = task_id or row["task_id"]
                        if row["response_json"]:
                            parsed_resp = json.loads(row["response_json"])

                if action == "PROCEED":
                    if not inserted_new_key:
                        if task_spec is not None and task_id is None:
                            task_id = task_spec.get("task_id") or _new_task_id()
                        conn.execute(
                            "UPDATE idempotency_keys SET state = ?, task_id = ?, started_at = ? WHERE idem_key = ?",
                            (IdemState.IN_PROGRESS.value, task_id, now, idem_key),
                        )
                    if task_spec is not None and task_id is not None:
                        conn.execute(
                            "INSERT INTO tasks (task_id, project_id, issue_id, from_role, to_role, mode, status, "
                            "generation, payload_json, is_read, created_at, updated_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                            (
                                task_id,
                                task_spec["project_id"],
                                task_spec["issue_id"],
                                task_spec["from_role"],
                                task_spec["to_role"],
                                task_spec["mode"],
                                TaskStatus.QUEUED.value,
                                task_spec.get("generation", 0),
                                json.dumps(task_spec.get("payload", {}), ensure_ascii=False),
                                now,
                                now,
                            ),
                        )

                conn.execute(
                    "INSERT INTO tg_bot_cursors (bot_id, last_update_id, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(bot_id) DO UPDATE SET "
                    "last_update_id = MAX(tg_bot_cursors.last_update_id, excluded.last_update_id), "
                    "updated_at = excluded.updated_at",
                    (bot_id, update_id, now),
                )
                conn.execute("COMMIT")
                return {"action": action, "error_code": err_code, "task_id": task_id, "response": parsed_resp}
            except Exception:
                conn.execute("ROLLBACK")
                raise

        return self._call(_op)

    # --- 7. Deploy batches ---
    def upsert_deploy_batch(
        self,
        *,
        deploy_key: str,
        project_id: str,
        deploy_sha: str,
        generation: int,
        issue_ids: list[int],
        status: str = "PENDING",
    ) -> list[int]:
        def _op() -> list[int]:
            conn = self._conn_or_raise()
            now = _now_ts()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT issue_ids_json FROM deploy_batches WHERE deploy_key = ?", (deploy_key,)
                ).fetchone()
                merged = sorted(set(issue_ids) | (set(json.loads(row["issue_ids_json"])) if row else set()))
                conn.execute(
                    "INSERT INTO deploy_batches "
                    "(deploy_key, project_id, deploy_sha, generation, issue_ids_json, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(deploy_key) DO UPDATE SET "
                    "issue_ids_json = excluded.issue_ids_json, generation = excluded.generation, "
                    "status = excluded.status, updated_at = excluded.updated_at",
                    (deploy_key, project_id, deploy_sha, generation, json.dumps(merged), status, now, now),
                )
                conn.execute("COMMIT")
                return merged
            except Exception:
                conn.execute("ROLLBACK")
                raise

        return self._call(_op)

    def get_deploy_batch(self, deploy_key: str) -> dict[str, Any] | None:
        def _op() -> dict[str, Any] | None:
            row = (
                self._conn_or_raise()
                .execute("SELECT * FROM deploy_batches WHERE deploy_key = ?", (deploy_key,))
                .fetchone()
            )
            if row is None:
                return None
            data = dict(row)
            data["issue_ids"] = json.loads(data["issue_ids_json"])
            return data

        return self._call(_op)

    def supersede_older_batches(self, project_id: str, current_generation: int) -> int:
        def _op() -> int:
            cur = self._conn_or_raise().execute(
                "UPDATE deploy_batches SET status = 'SUPERSEDED', updated_at = ? "
                "WHERE project_id = ? AND generation < ? AND status IN ('PENDING', 'RUNNING')",
                (_now_ts(), project_id, current_generation),
            )
            return cur.rowcount

        return self._call(_op)

    # --- 8. Trusted signoffs ---
    def upsert_signoff(self, record: SignoffRecord) -> None:
        def _op() -> None:
            self._conn_or_raise().execute(
                "INSERT INTO signoffs "
                "(project_id, issue_id, role_id, task_id, deploy_sha, generation, status, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(project_id, issue_id, role_id) DO UPDATE SET "
                "task_id = excluded.task_id, deploy_sha = excluded.deploy_sha, "
                "generation = excluded.generation, status = excluded.status, updated_at = excluded.updated_at",
                (
                    record.project_id,
                    record.issue_id,
                    record.role_id,
                    record.task_id,
                    record.deploy_sha,
                    record.generation,
                    record.status.value,
                    _now_ts(),
                ),
            )

        self._call(_op)

    def set_signoff_status(self, project_id: str, issue_id: int, role_id: str, status: SignoffStatus) -> None:
        def _op() -> None:
            self._conn_or_raise().execute(
                "UPDATE signoffs SET status = ?, updated_at = ? WHERE project_id = ? AND issue_id = ? AND role_id = ?",
                (status.value, _now_ts(), project_id, issue_id, role_id),
            )

        self._call(_op)

    def get_signoffs(self, project_id: str, issue_id: int) -> dict[str, SignoffRecord]:
        def _op() -> dict[str, SignoffRecord]:
            rows = (
                self._conn_or_raise()
                .execute("SELECT * FROM signoffs WHERE project_id = ? AND issue_id = ?", (project_id, issue_id))
                .fetchall()
            )
            out: dict[str, SignoffRecord] = {}
            for row in rows:
                out[str(row["role_id"])] = SignoffRecord(
                    project_id=str(row["project_id"]),
                    issue_id=int(row["issue_id"]),
                    role_id=str(row["role_id"]),
                    task_id=str(row["task_id"]),
                    deploy_sha=str(row["deploy_sha"]),
                    status=SignoffStatus(str(row["status"])),
                    generation=int(row["generation"]),
                )
            return out

        return self._call(_op)

    # --- 9. Outbox events ---
    def enqueue_outbox(
        self, target: str, action: str, payload: dict[str, Any], *,
        notice_refs: tuple[tuple[str, int], ...] = (),
    ) -> int:
        def _op() -> int:
            conn = self._conn_or_raise()
            now = _now_ts()
            conn.execute("BEGIN IMMEDIATE")
            try:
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

        return self._call(_op)

    def get_issue_creation_notice(self, project_id: str, issue_id: int) -> dict[str, Any] | None:
        def _op() -> dict[str, Any] | None:
            row = self._conn_or_raise().execute(
                "SELECT n.*, e.status, e.payload_json FROM tg_issue_creation_notices n "
                "JOIN outbox_events e ON e.event_id = n.event_id WHERE n.project_id = ? AND n.issue_id = ?",
                (project_id, issue_id),
            ).fetchone()
            if row is None or row["status"] == "DEAD":
                return None
            result = dict(row)
            result["payload"] = json.loads(result.pop("payload_json"))
            return result

        return self._call(_op)

    def fetch_due_outbox(self, *, now_ts: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        ts = _now_ts() if now_ts is None else now_ts

        def _op() -> list[dict[str, Any]]:
            rows = (
                self._conn_or_raise()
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

        return self._call(_op)

    def mark_outbox_sent(self, event_id: int, *, message_id: int | None = None) -> None:
        def _op() -> None:
            conn = self._conn_or_raise()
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

        self._call(_op)

    def mark_outbox_retry_or_dead(
        self,
        event_id: int,
        error_msg: str,
        *,
        max_attempts: int = DEFAULT_OUTBOX_MAX_ATTEMPTS,
        now_ts: int | None = None,
    ) -> str:
        ts = _now_ts() if now_ts is None else now_ts

        def _op() -> str:
            conn = self._conn_or_raise()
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

        return self._call(_op)

    # --- 10. Issue closures (sole closure authorization source) ---
    def record_issue_closure(
        self,
        project_id: str,
        issue_id: int,
        close_reason: CloseReason | str,
        *,
        task_id: str | None = None,
    ) -> None:
        reason = close_reason.value if isinstance(close_reason, CloseReason) else str(close_reason)

        def _op() -> None:
            self._conn_or_raise().execute(
                "INSERT INTO issue_closures (project_id, issue_id, close_reason, task_id, closed_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(project_id, issue_id) DO UPDATE SET "
                "close_reason = excluded.close_reason, task_id = excluded.task_id, closed_at = excluded.closed_at",
                (project_id, issue_id, reason, task_id, _now_ts()),
            )

        self._call(_op)

    def enqueue_issue_cancellation(self, project_id: str, repo: str, issue_id: int) -> bool:
        """Persist owner cancellation, retire sessions and queue both GitHub actions in one transaction."""
        def _op() -> bool:
            conn = self._conn_or_raise()
            now = _now_ts()
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO issue_closures (project_id, issue_id, close_reason, closed_at) "
                    "VALUES (?, ?, ?, ?)",
                    (project_id, issue_id, CloseReason.CANCELLED.value, now),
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
                for action, payload in (
                    ("add_label", {**shared, "labels": ["cancelled"]}),
                    ("close_issue", {**shared, "reason": "cancelled"}),
                ):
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

        return self._call(_op)

    def has_issue_closure(self, project_id: str, issue_id: int) -> bool:
        def _op() -> bool:
            row = (
                self._conn_or_raise()
                .execute(
                    "SELECT 1 FROM issue_closures WHERE project_id = ? AND issue_id = ?",
                    (project_id, issue_id),
                )
                .fetchone()
            )
            return row is not None

        return self._call(_op)

    # --- 11. Checklist items (authoritative ledger) ---
    def upsert_checklist_items(
        self,
        project_id: str,
        issue_id: int,
        items: list[dict[str, Any]],
    ) -> None:
        def _op() -> None:
            conn = self._conn_or_raise()
            now = _now_ts()
            conn.execute("BEGIN IMMEDIATE")
            try:
                for item in items:
                    conn.execute(
                        "INSERT INTO checklist_items "
                        "(project_id, issue_id, item_id, prefix, checked, text, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(project_id, issue_id, item_id) DO UPDATE SET "
                        "checked = excluded.checked, text = excluded.text, updated_at = excluded.updated_at",
                        (
                            project_id,
                            issue_id,
                            item["item_id"],
                            item["prefix"],
                            1 if item["checked"] else 0,
                            item["text"],
                            now,
                        ),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

        self._call(_op)

    def get_unchecked_checklists(self, project_id: str, issue_id: int) -> list[str]:
        def _op() -> list[str]:
            rows = (
                self._conn_or_raise()
                .execute(
                    "SELECT item_id FROM checklist_items WHERE project_id = ? AND issue_id = ? AND checked = 0 "
                    "ORDER BY item_id ASC",
                    (project_id, issue_id),
                )
                .fetchall()
            )
            return [str(row["item_id"]) for row in rows]

        return self._call(_op)

    # --- 12. Managed worktrees ---
    def register_worktree(
        self,
        project_id: str,
        issue_id: int,
        lane: str,
        worktree_path: str,
        branch_name: str,
    ) -> None:
        def _op() -> None:
            now = _now_ts()
            self._conn_or_raise().execute(
                "INSERT INTO managed_worktrees "
                "(project_id, issue_id, lane, worktree_path, branch_name, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?) "
                "ON CONFLICT(project_id, worktree_path) DO UPDATE SET "
                "status = 'ACTIVE', branch_name = excluded.branch_name, updated_at = excluded.updated_at",
                (project_id, issue_id, lane, worktree_path, branch_name, now, now),
            )

        self._call(_op)

    def is_worktree_registered(self, project_id: str, worktree_path: str) -> bool:
        def _op() -> bool:
            row = (
                self._conn_or_raise()
                .execute(
                    "SELECT 1 FROM managed_worktrees WHERE project_id = ? AND worktree_path = ? AND status = 'ACTIVE'",
                    (project_id, worktree_path),
                )
                .fetchone()
            )
            return row is not None

        return self._call(_op)

    def list_active_worktrees(self, project_id: str, issue_id: int) -> list[dict[str, Any]]:
        def _op() -> list[dict[str, Any]]:
            rows = (
                self._conn_or_raise()
                .execute(
                    "SELECT * FROM managed_worktrees WHERE project_id = ? AND issue_id = ? AND status = 'ACTIVE'",
                    (project_id, issue_id),
                )
                .fetchall()
            )
            return [dict(row) for row in rows]

        return self._call(_op)

    def mark_worktree_cleaned(self, project_id: str, worktree_path: str) -> None:
        def _op() -> None:
            self._conn_or_raise().execute(
                "UPDATE managed_worktrees SET status = 'CLEANED', updated_at = ? "
                "WHERE project_id = ? AND worktree_path = ?",
                (_now_ts(), project_id, worktree_path),
            )

        self._call(_op)

    # --- 13. Dynamic multi-project topic bindings ---
    def upsert_topic_binding(
        self,
        tg_chat_id: int,
        thread_id: int,
        project_id: str,
        lane: str = "dev-hotfix",
    ) -> None:
        def _op() -> None:
            self._conn_or_raise().execute(
                "INSERT INTO topic_bindings (tg_chat_id, thread_id, project_id, lane, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(tg_chat_id, thread_id) DO UPDATE SET "
                "project_id = excluded.project_id, lane = excluded.lane, updated_at = excluded.updated_at",
                (tg_chat_id, thread_id, project_id, lane, _now_ts()),
            )

        self._call(_op)

    def get_topic_binding(self, tg_chat_id: int, thread_id: int) -> dict[str, Any] | None:
        def _op() -> dict[str, Any] | None:
            row = (
                self._conn_or_raise()
                .execute(
                    "SELECT * FROM topic_bindings WHERE tg_chat_id = ? AND thread_id = ?",
                    (tg_chat_id, thread_id),
                )
                .fetchone()
            )
            return dict(row) if row is not None else None

        return self._call(_op)

    def list_topic_bindings(self, tg_chat_id: int) -> list[dict[str, Any]]:
        def _op() -> list[dict[str, Any]]:
            rows = (
                self._conn_or_raise()
                .execute(
                    "SELECT * FROM topic_bindings WHERE tg_chat_id = ? ORDER BY thread_id ASC",
                    (tg_chat_id,),
                )
                .fetchall()
            )
            return [dict(row) for row in rows]

        return self._call(_op)

    # --- 14. In-place TG status cards (P2 updates) ---
    def get_tg_status_card(self, project_id: str, issue_id: int) -> dict[str, Any] | None:
        def _op() -> dict[str, Any] | None:
            row = (
                self._conn_or_raise()
                .execute(
                    "SELECT * FROM tg_status_cards WHERE project_id = ? AND issue_id = ?",
                    (project_id, issue_id),
                )
                .fetchone()
            )
            return dict(row) if row is not None else None

        return self._call(_op)

    def upsert_tg_status_card(
        self,
        project_id: str,
        issue_id: int,
        chat_id: int,
        thread_id: int | None,
        message_id: int,
        last_text_hash: str,
    ) -> None:
        def _op() -> None:
            self._conn_or_raise().execute(
                "INSERT INTO tg_status_cards "
                "(project_id, issue_id, chat_id, thread_id, message_id, last_text_hash, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(project_id, issue_id) DO UPDATE SET "
                "chat_id = excluded.chat_id, thread_id = excluded.thread_id, "
                "message_id = excluded.message_id, last_text_hash = excluded.last_text_hash, "
                "updated_at = excluded.updated_at",
                (project_id, issue_id, chat_id, thread_id, message_id, last_text_hash, _now_ts()),
            )

        self._call(_op)

    # --- 15. Zero-token poll watermarks ---
    def get_poll_watermark(self, project_id: str, feed_kind: str) -> dict[str, Any] | None:
        def _op() -> dict[str, Any] | None:
            row = (
                self._conn_or_raise()
                .execute(
                    "SELECT watermark_json FROM poll_watermarks WHERE project_id = ? AND feed_kind = ?",
                    (project_id, feed_kind),
                )
                .fetchone()
            )
            if row is None:
                return None
            return json.loads(str(row["watermark_json"]))

        return self._call(_op)

    def set_poll_watermark(self, project_id: str, feed_kind: str, data: dict[str, Any]) -> None:
        def _op() -> None:
            self._conn_or_raise().execute(
                "INSERT INTO poll_watermarks (project_id, feed_kind, watermark_json, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(project_id, feed_kind) DO UPDATE SET "
                "watermark_json = excluded.watermark_json, updated_at = excluded.updated_at",
                (project_id, feed_kind, json.dumps(data, ensure_ascii=False), _now_ts()),
            )

        self._call(_op)

    # --- 16. Pinned TG dashboards & one-shot callback actions (delegated to tg_store) ---
    def get_pinned_dashboard(self, chat_id: int, board_kind: str) -> dict[str, Any] | None:
        return self._call(lambda: tg_store.get_pinned_dashboard(self._conn_or_raise(), chat_id, board_kind))

    def upsert_pinned_dashboard(
        self,
        chat_id: int,
        board_kind: str,
        thread_id: int | None,
        message_id: int,
        business_hash: str,
        *,
        last_edited_at: int | None = None,
    ) -> None:
        self._call(
            lambda: tg_store.upsert_pinned_dashboard(
                self._conn_or_raise(),
                chat_id,
                board_kind,
                thread_id,
                message_id,
                business_hash,
                last_edited_at=last_edited_at,
            )
        )

    def create_callback_action(
        self,
        chat_id: int,
        project_id: str,
        action_type: str,
        payload: dict[str, Any],
        *,
        ttl_sec: int = 86400,
        action_id: str | None = None,
        now_ts: int | None = None,
    ) -> str:
        return self._call(
            lambda: tg_store.create_callback_action(
                self._conn_or_raise(),
                chat_id,
                project_id,
                action_type,
                payload,
                ttl_sec=ttl_sec,
                action_id=action_id,
                now_ts=now_ts,
            )
        )

    def consume_callback_action(
        self,
        action_id: str,
        chat_id: int,
        user_id: int,
        *,
        allowed_project_ids: frozenset[str] | set[str] | None = None,
        now_ts: int | None = None,
    ) -> dict[str, Any]:
        return self._call(
            lambda: tg_store.consume_callback_action(
                self._conn_or_raise(),
                action_id,
                chat_id,
                user_id,
                allowed_project_ids=allowed_project_ids,
                now_ts=now_ts,
            )
        )

    def list_open_circuit_breakers(self) -> list[dict[str, Any]]:
        return self._call(lambda: tg_store.list_open_circuit_breakers(self._conn_or_raise()))

    def count_running_tasks(self) -> int:
        return self._call(lambda: tg_store.count_running_tasks(self._conn_or_raise()))

    def upsert_intake_draft(self, *args: Any, **kwargs: Any) -> None:
        self._call(lambda: intake_store.upsert_intake_draft(self._conn_or_raise(), *args, **kwargs))

    def get_intake_draft(self, req_key: str) -> dict[str, Any] | None:
        return self._call(lambda: intake_store.get_intake_draft(self._conn_or_raise(), req_key))

    def find_intake_mother(self, project_id: str, issue_id: int) -> dict[str, Any] | None:
        return self._call(lambda: intake_store.find_intake_mother(self._conn_or_raise(), project_id, issue_id))

    def update_intake_draft_state(self, req_key: str, **kwargs: Any) -> None:
        self._call(lambda: intake_store.update_intake_draft_state(self._conn_or_raise(), req_key, **kwargs))

    def get_issue_topic(self, project_id: str, issue_id: int) -> dict[str, Any] | None:
        return self._call(lambda: intake_store.get_issue_topic(self._conn_or_raise(), project_id, issue_id))
    def upsert_issue_topic(self, *args: Any, **kwargs: Any) -> None:
        self._call(lambda: intake_store.upsert_issue_topic(self._conn_or_raise(), *args, **kwargs))
    def claim_intake_draft_for_creation(self, req_key: str) -> bool:
        return self._call(lambda: intake_store.claim_intake_draft_for_creation(self._conn_or_raise(), req_key))
    def mark_issue_topic_renamed(self, project_id: str, issue_id: int, title: str) -> None:
        self._call(lambda: intake_store.mark_issue_topic_renamed(self._conn_or_raise(), project_id, issue_id, title))
    def mark_issue_topic_closed(self, project_id: str, issue_id: int, *, title: str | None = None) -> None:
        self._call(
            lambda: intake_store.mark_issue_topic_closed(self._conn_or_raise(), project_id, issue_id, title=title)
        )
