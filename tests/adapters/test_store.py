"""L2 tests for SQLite WAL store adapter."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path

from role_hub.adapters.store import RoleHubStore
from role_hub.core.models import (
    CloseReason,
    ErrorCode,
    IdemState,
    ProcessFingerprint,
    SignoffRecord,
    SignoffStatus,
    TaskStatus,
)


class TestRoleHubStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "state.db"
        self.store = RoleHubStore(self.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_tables_created(self) -> None:
        tables = set(self.store.list_tables())
        required = {
            "idempotency_keys",
            "sessions",
            "tasks",
            "circuit_breakers",
            "project_cursors",
            "tg_bot_cursors",
            "deploy_batches",
            "signoffs",
            "outbox_events",
            "tg_issue_creation_notices",
            "issue_closures",
            "checklist_items",
            "managed_worktrees",
            "tg_status_cards",
            "poll_watermarks",
        }
        self.assertTrue(required.issubset(tables))

    def test_concurrent_idempotency_and_payload_mismatch(self) -> None:
        results: list[str] = []
        lock = threading.Lock()

        def worker() -> None:
            res = self.store.claim_idempotency_key("bridge:p:1:i1", "hashA")
            with lock:
                results.append(res["action"])

        threads = [threading.Thread(target=worker) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(results.count("PROCEED"), 1)
        self.assertEqual(results.count("IN_FLIGHT"), 4)

        # AB-05: same key with tampered payload hash must fail with ERR_CONTRACT_INVALID.
        conflict = self.store.claim_idempotency_key("bridge:p:1:i1", "hashTAMPERED")
        self.assertEqual(conflict["action"], "CONFLICT")
        self.assertEqual(conflict["error_code"], ErrorCode.ERR_CONTRACT_INVALID)

        self.store.complete_idempotency_key("bridge:p:1:i1", IdemState.SUCCEEDED, response={"ok": True})
        replay = self.store.claim_idempotency_key("bridge:p:1:i1", "hashA")
        self.assertEqual(replay["action"], "REPLAY")
        self.assertEqual(replay["response"], {"ok": True})

    def test_running_partial_unique_index(self) -> None:
        t1 = self.store.create_task(
            project_id="p", issue_id=10, from_role="owner", to_role="qa", mode="tg_mention", payload={}
        )
        t2 = self.store.create_task(
            project_id="p", issue_id=10, from_role="owner", to_role="qa", mode="tg_mention", payload={}
        )
        self.assertTrue(self.store.try_mark_task_running(t1))
        self.assertFalse(self.store.try_mark_task_running(t2))
        self.store.complete_task(t1, TaskStatus.PASS, result={"status": "PASS"})
        self.assertTrue(self.store.try_mark_task_running(t2))

    def test_tg_cursor_persists_task_atomically(self) -> None:
        res = self.store.enqueue_task_and_advance_tg_cursor(
            bot_id="main-bot",
            update_id=42,
            idem_key="tg:-100:5",
            request_hash="h42",
            task_spec={
                "project_id": "p",
                "issue_id": 1,
                "from_role": "owner",
                "to_role": "designer",
                "mode": "tg_mention",
                "payload": {"text": "@designer check"},
            },
        )
        self.assertEqual(res["action"], "PROCEED")
        self.assertIsNotNone(res["task_id"])
        self.assertEqual(self.store.get_tg_cursor("main-bot"), 42)
        dup = self.store.enqueue_task_and_advance_tg_cursor(
            bot_id="main-bot",
            update_id=43,
            idem_key="tg:-100:5",
            request_hash="h42",
            task_spec=None,
        )
        self.assertEqual(dup["action"], "IN_FLIGHT")
        self.assertEqual(self.store.get_tg_cursor("main-bot"), 43)

        # FAILED_RETRYABLE re-entry must transition back to IN_PROGRESS and enqueue task
        self.store.complete_idempotency_key("tg:-100:5", IdemState.FAILED_RETRYABLE)
        retry = self.store.enqueue_task_and_advance_tg_cursor(
            bot_id="main-bot",
            update_id=44,
            idem_key="tg:-100:5",
            request_hash="h42",
            task_spec={
                "task_id": "t_retry_44",
                "project_id": "p",
                "issue_id": 1,
                "from_role": "owner",
                "to_role": "designer",
                "mode": "tg_mention",
                "payload": {"text": "@designer retry"},
            },
        )
        self.assertEqual(retry["action"], "PROCEED")
        self.assertEqual(retry["task_id"], "t_retry_44")
        self.assertIsNotNone(self.store.get_task("t_retry_44"))
        idem_after = self.store.get_idempotency_key("tg:-100:5")
        assert idem_after is not None
        self.assertEqual(idem_after["state"], "IN_PROGRESS")

        # Task constraint error must roll back the idempotency insert and cursor advance
        import sqlite3

        with self.assertRaises(sqlite3.IntegrityError):
            self.store.enqueue_task_and_advance_tg_cursor(
                bot_id="main-bot",
                update_id=99,
                idem_key="tg:-100:99",
                request_hash="h99",
                task_spec={
                    "task_id": "t_retry_44",
                    "project_id": "p",
                    "issue_id": 1,
                    "from_role": "owner",
                    "to_role": "designer",
                    "mode": "tg_mention",
                    "payload": {},
                },
            )
        self.assertIsNone(self.store.get_idempotency_key("tg:-100:99"))
        self.assertEqual(self.store.get_tg_cursor("main-bot"), 44)

    def test_outbox_retry_and_dead(self) -> None:
        eid = self.store.enqueue_outbox("telegram", "send_message", {"text": "hi"})
        due = self.store.fetch_due_outbox()
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0]["event_id"], eid)
        self.assertEqual(self.store.mark_outbox_retry_or_dead(eid, "err1", max_attempts=2, now_ts=100), "PENDING")
        self.assertEqual(self.store.mark_outbox_retry_or_dead(eid, "err2", max_attempts=2, now_ts=200), "DEAD")
        eid2 = self.store.enqueue_outbox("github", "add_label", {"label": "x"})
        self.store.mark_outbox_sent(eid2)
        self.assertEqual(self.store.fetch_due_outbox(), [])

    def test_crash_recovery_and_closure_and_worktree(self) -> None:
        self.store.claim_idempotency_key("idem:crash", "h1", task_id="t_match")
        self.store.create_task(
            task_id="t_match",
            project_id="p",
            issue_id=1,
            from_role="owner",
            to_role="qa",
            mode="tg_mention",
            payload={},
        )
        self.store.try_mark_task_running("t_match", fingerprint=ProcessFingerprint(500, 1000, "fp_match"))
        self.store.create_task(
            task_id="t_reused",
            project_id="p",
            issue_id=2,
            from_role="owner",
            to_role="qa",
            mode="tg_mention",
            payload={},
        )
        self.store.try_mark_task_running("t_reused", fingerprint=ProcessFingerprint(600, 2000, "fp_old"))

        killed: list[int] = []

        def fake_inspect(pgid: int) -> ProcessFingerprint | None:
            if pgid == 500:
                return ProcessFingerprint(500, 1000, "fp_match")
            return ProcessFingerprint(600, 9999, "fp_reused_unrelated")

        report = self.store.recover_in_progress_on_startup(fake_inspect, killed.append)
        self.assertEqual(killed, [500])
        self.assertEqual(report["skipped_mismatch_pgids"], [600])
        task_row = self.store.get_task("t_match")
        idem_row = self.store.get_idempotency_key("idem:crash")
        assert task_row is not None and idem_row is not None
        self.assertEqual(task_row["status"], "FAILED_RETRYABLE")
        self.assertEqual(idem_row["state"], "FAILED_RETRYABLE")

        # Re-claim succeeds as PROCEED after crash recovery
        reclaim = self.store.claim_idempotency_key("idem:crash", "h1")
        self.assertEqual(reclaim["action"], "PROCEED")

        self.store.upsert_signoff(SignoffRecord("p", 1, "qa", "t_match", "a" * 40, SignoffStatus.PASS, 1))
        self.assertIn("qa", self.store.get_signoffs("p", 1))
        self.store.record_issue_closure("p", 1, CloseReason.QA_PASS, task_id="t_match")
        self.assertTrue(self.store.has_issue_closure("p", 1))
        self.assertFalse(self.store.has_issue_closure("p", 999))

        self.store.register_worktree("p", 1, "dev-hotfix", "/tmp/wt1", "fix-1")
        self.assertTrue(self.store.is_worktree_registered("p", "/tmp/wt1"))
        self.store.mark_worktree_cleaned("p", "/tmp/wt1")
        self.assertFalse(self.store.is_worktree_registered("p", "/tmp/wt1"))

    def test_status_cards_and_poll_watermarks(self) -> None:
        self.assertIsNone(self.store.get_tg_status_card("p", 10))
        self.store.upsert_tg_status_card("p", 10, -1001, 5, 101, "hash1")
        card = self.store.get_tg_status_card("p", 10)
        assert card is not None
        self.assertEqual(card["message_id"], 101)
        self.assertEqual(card["last_text_hash"], "hash1")
        self.store.upsert_tg_status_card("p", 10, -1001, 5, 102, "hash2")
        updated = self.store.get_tg_status_card("p", 10)
        assert updated is not None
        self.assertEqual(updated["message_id"], 102)
        self.assertEqual(updated["last_text_hash"], "hash2")

        self.assertIsNone(self.store.get_poll_watermark("p", "release"))
        self.store.set_poll_watermark("p", "release", {"seen_tags": ["v0.1.0"]})
        self.assertEqual(self.store.get_poll_watermark("p", "release"), {"seen_tags": ["v0.1.0"]})
        self.store.set_poll_watermark("p", "release", {"seen_tags": ["v0.2.0", "v0.1.0"]})
        self.assertEqual(self.store.get_poll_watermark("p", "release"), {"seen_tags": ["v0.2.0", "v0.1.0"]})

    def test_outbox_deduplication_by_delivery_identity(self) -> None:
        payload = {"chat_id": -1001, "text": "PR", "dedupe_key": "delivery:p:1:2:head"}
        first = self.store.enqueue_outbox("telegram", "send_message", payload)
        self.assertEqual(self.store.enqueue_outbox("telegram", "send_message", payload), first)
        self.store.mark_outbox_sent(first)
        self.assertEqual(self.store.enqueue_outbox("telegram", "send_message", payload), first)
        next_head = self.store.enqueue_outbox(
            "telegram", "send_message", {**payload, "dedupe_key": "delivery:p:1:2:new"},
        )
        self.assertNotEqual(next_head, first)

    def test_callback_action_requester_mismatch_keeps_token_pending(self) -> None:
        aid = self.store.create_callback_action(
            -1001, "p", "pr_merge_confirm", {"pr_number": 9, "requested_by": 100}, ttl_sec=60, now_ts=1000
        )
        denied = self.store.consume_callback_action(aid, -1001, 200, allowed_project_ids={"p"}, now_ts=1010)
        self.assertEqual(denied, {"ok": False, "reason": "requester_mismatch"})
        ok = self.store.consume_callback_action(aid, -1001, 100, allowed_project_ids={"p"}, now_ts=1020)
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["payload"]["pr_number"], 9)

        # Revoking a pending confirm token prevents later consumption
        aid2 = self.store.create_callback_action(
            -1001, "p", "pr_merge_confirm", {"pr_number": 10, "requested_by": 100}, ttl_sec=60, now_ts=1000
        )
        self.assertTrue(self.store.revoke_callback_action(aid2, -1001))
        self.assertFalse(self.store.revoke_callback_action(aid2, -1001))
        revoked_res = self.store.consume_callback_action(aid2, -1001, 100, allowed_project_ids={"p"}, now_ts=1010)
        self.assertEqual(revoked_res, {"ok": False, "reason": "already_consumed"})
