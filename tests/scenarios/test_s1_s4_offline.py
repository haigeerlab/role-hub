"""Offline deterministic scenario replay covering S1-S4 (0 Token)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from role_hub.adapters.store import RoleHubStore
from role_hub.core.circuit import evaluate_circuit_event, evaluate_session_rotation
from role_hub.core.models import (
    CloseReason,
    ErrorCode,
    IssueSnapshot,
    ProcessFingerprint,
    ResultStatus,
    SignoffRecord,
    SignoffStatus,
    TransitionEvent,
)
from role_hub.core.signoff import evaluate_signoff_invalidation
from role_hub.core.state_machine import evaluate_transition, should_advance_last_green_sha

SHA_DEPLOY = "a" * 40
SHA_FIX = "b" * 40


class TestScenariosS1ToS4(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = RoleHubStore(Path(self._tmp.name) / "state.db")

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_s1_full_feature_lifecycle_and_last_green_sha(self) -> None:
        project = "pilot-app"
        issue_id = 128
        labels = frozenset({"type:feature", "needs:qa", "ui-change", "needs:arch", "stage:prep"})

        # prep -> in-dev
        d1 = evaluate_transition(IssueSnapshot(project, issue_id, labels), TransitionEvent("start_dev", "owner"))
        self.assertTrue(d1.allowed)
        labels = (labels - set(d1.labels_to_remove)) | set(d1.labels_to_add)

        # arch signoff
        d2 = evaluate_transition(IssueSnapshot(project, issue_id, labels), TransitionEvent("arch_signoff", "architect"))
        self.assertTrue(d2.allowed)
        labels = labels | set(d2.labels_to_add)
        self.store.upsert_signoff(
            SignoffRecord(project, issue_id, "architect", "t_arch", SHA_DEPLOY, SignoffStatus.PASS, 1)
        )

        # deploy staging (generation 1)
        gen = self.store.bump_project_generation(project, SHA_DEPLOY)
        self.store.upsert_deploy_batch(
            deploy_key=f"deploy:haigeerlab/pilot-app:{SHA_DEPLOY}",
            project_id=project,
            deploy_sha=SHA_DEPLOY,
            generation=gen,
            issue_ids=[issue_id, 129],
        )
        d3 = evaluate_transition(
            IssueSnapshot(project, issue_id, labels, generation=gen),
            TransitionEvent("deploy_staging", "gateway", target_sha=SHA_DEPLOY, pr_has_arch_signoff=True),
        )
        self.assertTrue(d3.allowed)
        labels = (labels - set(d3.labels_to_remove)) | set(d3.labels_to_add)

        # designer signoff (must not close)
        d4 = evaluate_transition(
            IssueSnapshot(project, issue_id, labels, deploy_sha=SHA_DEPLOY, generation=gen),
            TransitionEvent("design_signoff", "designer", task_generation=gen),
        )
        self.assertTrue(d4.allowed)
        self.assertFalse(d4.close_issue)
        labels = labels | set(d4.labels_to_add)
        self.store.upsert_signoff(
            SignoffRecord(project, issue_id, "designer", "t_des", SHA_DEPLOY, SignoffStatus.PASS, gen)
        )

        # qa two-step close
        self.store.upsert_signoff(SignoffRecord(project, issue_id, "qa", "t_qa", SHA_DEPLOY, SignoffStatus.PASS, gen))
        d5 = evaluate_transition(
            IssueSnapshot(project, issue_id, labels, deploy_sha=SHA_DEPLOY, generation=gen),
            TransitionEvent(
                "qa_close",
                "qa",
                target_sha=SHA_DEPLOY,
                task_generation=gen,
                trusted_signoffs=self.store.get_signoffs(project, issue_id),
                unchecked_items=tuple(self.store.get_unchecked_checklists(project, issue_id)),
            ),
        )
        self.assertTrue(d5.allowed)
        self.assertTrue(d5.close_issue)
        self.assertEqual(d5.close_reason, CloseReason.QA_PASS)
        self.store.record_issue_closure(project, issue_id, CloseReason.QA_PASS, task_id="t_qa")
        self.store.retire_sessions_for_issue(project, issue_id)

        # Single issue PASS must NOT advance last_green_sha while issue 129 is still pending.
        self.assertFalse(
            should_advance_last_green_sha(
                [128, 129], {128: ResultStatus.PASS}, current_generation=gen, batch_generation=gen
            )
        )
        self.assertIsNone(self.store.get_project_cursor(project)["last_green_sha"])

        # Once entire batch passes, advance atomically.
        self.assertTrue(
            should_advance_last_green_sha(
                [128, 129],
                {128: ResultStatus.PASS, 129: ResultStatus.PASS},
                current_generation=gen,
                batch_generation=gen,
            )
        )
        self.assertTrue(self.store.advance_last_green_sha(project, SHA_DEPLOY, gen))
        self.assertEqual(self.store.get_project_cursor(project)["last_green_sha"], SHA_DEPLOY)

    def test_s2_signoff_invalidation_blocks_qa_close(self) -> None:
        project = "pilot-app"
        issue_id = 200
        self.store.upsert_signoff(
            SignoffRecord(project, issue_id, "designer", "t_d", SHA_DEPLOY, SignoffStatus.PASS, 1)
        )
        self.store.upsert_signoff(SignoffRecord(project, issue_id, "qa", "t_q", SHA_FIX, SignoffStatus.PASS, 2))
        invalidated = evaluate_signoff_invalidation(
            self.store.get_signoffs(project, issue_id),
            ["apps/web/src/ExportModal.tsx"],
            ["apps/*/src/**/*.tsx"],
            ["CONSTRAINTS.md"],
        )
        self.assertIn("designer", invalidated)
        self.store.set_signoff_status(project, issue_id, "designer", SignoffStatus.STALE)

        decision = evaluate_transition(
            IssueSnapshot(
                project, issue_id, frozenset({"ui-change", "stage:in-staging"}), deploy_sha=SHA_FIX, generation=2
            ),
            TransitionEvent(
                "qa_close",
                "qa",
                target_sha=SHA_FIX,
                task_generation=2,
                trusted_signoffs=self.store.get_signoffs(project, issue_id),
            ),
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.error_code, ErrorCode.ERR_SIGNOFF_MISSING)

    def test_s3_circuit_breaker_and_session_rotation(self) -> None:
        project = "pilot-app"
        issue_id = 300
        pair = "designer:developer"

        c1 = evaluate_circuit_event(
            self.store.get_circuit(project, issue_id, pair)["round_count"], outcome="FAIL", summary="round 1"
        )
        self.store.save_circuit(project, issue_id, pair, c1.round_count, c1.is_open, c1.last_summary)
        self.assertFalse(c1.is_open)

        c2 = evaluate_circuit_event(
            self.store.get_circuit(project, issue_id, pair)["round_count"], outcome="FAIL", summary="round 2"
        )
        self.store.save_circuit(project, issue_id, pair, c2.round_count, c2.is_open, c2.last_summary)
        self.assertTrue(c2.is_open)
        self.assertEqual(c2.error_code, ErrorCode.ERR_CIRCUIT_OPEN)

        c3 = evaluate_circuit_event(
            self.store.get_circuit(project, issue_id, pair)["round_count"], outcome="PASS", summary="resolved"
        )
        self.store.save_circuit(project, issue_id, pair, c3.round_count, c3.is_open, c3.last_summary)
        self.assertEqual(self.store.get_circuit(project, issue_id, pair)["round_count"], 0)

        self.store.upsert_session(project, issue_id, "designer", "conv-old", 12, "ACTIVE")
        sess = self.store.get_session(project, issue_id, "designer")
        assert sess is not None
        self.assertEqual(evaluate_session_rotation(sess["turn_count"]), "FLUSH_AND_RESTART")
        self.store.upsert_session(project, issue_id, "designer", None, 0, "RETIRED")
        retired = self.store.get_session(project, issue_id, "designer")
        assert retired is not None
        self.assertEqual(retired["status"], "RETIRED")

    def test_s4_crash_recovery_prevents_pid_reuse_kill(self) -> None:
        self.store.claim_idempotency_key("tg:-100:77", "h77", task_id="t_own")
        self.store.create_task(
            task_id="t_own", project_id="p", issue_id=1, from_role="owner", to_role="qa", mode="tg_mention", payload={}
        )
        self.store.try_mark_task_running("t_own", fingerprint=ProcessFingerprint(801, 5000, "agy-qa-1"))
        self.store.create_task(
            task_id="t_other",
            project_id="p",
            issue_id=2,
            from_role="owner",
            to_role="qa",
            mode="tg_mention",
            payload={},
        )
        self.store.try_mark_task_running("t_other", fingerprint=ProcessFingerprint(802, 5001, "agy-qa-2"))

        killed: list[int] = []
        res = self.store.recover_in_progress_on_startup(
            lambda pgid: (
                ProcessFingerprint(801, 5000, "agy-qa-1")
                if pgid == 801
                else ProcessFingerprint(802, 9999, "unrelated-daemon")
            ),
            killed.append,
        )
        self.assertEqual(killed, [801])
        self.assertNotIn(802, killed)
        self.assertEqual(res["skipped_mismatch_pgids"], [802])
        recovered_idem = self.store.get_idempotency_key("tg:-100:77")
        assert recovered_idem is not None
        self.assertEqual(recovered_idem["state"], "FAILED_RETRYABLE")
        self.assertEqual(self.store.claim_idempotency_key("tg:-100:77", "h77")["action"], "PROCEED")
