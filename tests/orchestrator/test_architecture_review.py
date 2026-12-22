"""Only matching, complete AGY review evidence may enable a plugin approval."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from role_hub.adapters.architecture_review import _review_summary
from role_hub.orchestrator.architecture_review import approval_review_passed
from role_hub.orchestrator.dispatcher import ProjectConfig


class TestArchitectureReview(unittest.TestCase):
    def test_summary_rejects_incomplete_blocking_or_stale_evidence(self) -> None:
        base, head = "a" * 40, "b" * 40
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp) / "delegate-review"
            reports.mkdir()
            report_path = reports / "test.report.json"
            report = {
                "backend": "agy", "execution_status": "completed", "review_outcome": "no_findings_in_scope",
                "scope": {"baseline": {"from": base, "to": head}, "fingerprint": {"paths": ["a.py"]}},
                "reviewed": ["a.py"], "unreviewed": [], "findings": [],
            }
            summary = {"backend": "agy", "execution_status": "completed", "review_outcome": "no_findings_in_scope",
                       "report_path": str(report_path), "counts": {"blocking": 0, "other": 0}}
            with patch("role_hub.adapters.architecture_review.tempfile.gettempdir", return_value=tmp):
                report_path.write_text(json.dumps(report), encoding="utf-8")
                self.assertEqual(_review_summary(summary, base, head)["state"], "passed")
                self.assertEqual(_review_summary(summary, base, "c" * 40)["state"], "failed")
                report_path.write_text(json.dumps({**report, "unreviewed": ["b.py"]}), encoding="utf-8")
                self.assertEqual(_review_summary(summary, base, head)["state"], "failed")
                report_path.write_text(json.dumps({**report, "review_outcome": "findings",
                                                   "findings": [{"severity": "blocking"}]}), encoding="utf-8")
                blocked = {**summary, "review_outcome": "findings", "counts": {"blocking": 1, "other": 0}}
                self.assertEqual(_review_summary(blocked, base, head)["state"], "blocked")

    def test_live_base_or_head_change_invalidates_approval(self) -> None:
        base, head = "a" * 40, "b" * 40
        proj = ProjectConfig("plugin", -100, "owner/plugin", "/tmp", "/tmp", release_flow=True)
        evidence = {"state": "passed", "base": base, "head": head, "branch": "main"}
        store = Mock()
        store.get_poll_watermark.return_value = evidence
        dispatcher = SimpleNamespace(store=store)
        raw = {"number": 1, "baseRefOid": base, "headRefOid": head, "baseRefName": "main", "isCrossRepository": False}
        self.assertTrue(approval_review_passed(dispatcher, proj, raw))
        for change in ({"baseRefOid": "c" * 40}, {"headRefOid": "c" * 40}, {"baseRefName": "dev"},
                       {"isCrossRepository": True}, {"isCrossRepository": None}):
            self.assertFalse(approval_review_passed(dispatcher, proj, {**raw, **change}))
        store.get_poll_watermark.return_value = {**evidence, "state": "blocked"}
        self.assertFalse(approval_review_passed(dispatcher, proj, raw))


class TestArchitectureReviewIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_review_retries_are_bounded_and_approval_waits_for_exact_evidence(self) -> None:
        import asyncio
        from unittest.mock import AsyncMock

        from role_hub.adapters.store import RoleHubStore
        from role_hub.core.pr_approvals import ApprovalActionKind, ApprovalRuleConfig, PrApprovalPolicy
        from role_hub.orchestrator import architecture_review
        from role_hub.orchestrator.pr_approval_actions import execute_pr_approval_action
        from role_hub.orchestrator.pr_approval_poll import tick_pr_approval_poll

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RoleHubStore(Path(tmp.name) / "state.db")
        self.addCleanup(store.close)
        policy = PrApprovalPolicy(enabled=True, cold_start_seed=False, grace_period_sec=0,
                                  allowed_base_refs=frozenset({"main"}), rules=(ApprovalRuleConfig(
                                      "manual_merge_ready", actions=(ApprovalActionKind.MERGE_SQUASH,),
                                  ),))
        proj = ProjectConfig("plugin", -100, "owner/plugin", tmp.name, tmp.name,
                             release_flow=True, pr_approvals=policy)
        base, head = "a" * 40, "b" * 40
        raw = {"number": 1, "state": "OPEN", "isDraft": False, "isCrossRepository": False,
               "baseRefOid": base, "headRefOid": head, "baseRefName": "main", "mergeable": "MERGEABLE",
               "mergeStateStatus": "CLEAN", "statusCheckRollup": [{"context": "ci", "state": "SUCCESS"}]}
        d = SimpleNamespace(store=store, _architecture_review_lock=asyncio.Lock(), _architecture_review_inflight=set(),
                            _background_tasks=set(), _enqueue_tg_alert=Mock(), _audit=Mock(),
                            github=SimpleNamespace(aget_pr_with_status=AsyncMock(return_value=raw),
                                                   amerge_pr=AsyncMock()))
        with patch.object(architecture_review, "review_pr", return_value={"state": "failed"}) as review:
            self.assertEqual(await tick_pr_approval_poll(d, proj, now_ts=1000, open_prs=[raw]), [])
            architecture_review.request_review(d, proj, raw)
            await asyncio.gather(*d._background_tasks)
            self.assertEqual(review.call_count, 1)
            architecture_review.request_review(d, proj, raw)
            self.assertFalse(d._background_tasks)
            self.assertEqual(review.call_count, 1)
            evidence = store.get_poll_watermark("plugin", "pr_arch_review:1")
            store.set_poll_watermark("plugin", "pr_arch_review:1", {**evidence, "reviewed_at": 0})
            architecture_review.request_review(d, proj, raw)
            await asyncio.gather(*d._background_tasks)
            self.assertEqual(review.call_count, 2)
            evidence = store.get_poll_watermark("plugin", "pr_arch_review:1")
            store.set_poll_watermark("plugin", "pr_arch_review:1", {**evidence, "reviewed_at": 0})
            architecture_review.request_review(d, proj, raw)
            self.assertFalse(d._background_tasks)
            architecture_review.request_review(d, proj, {**raw, "number": 2, "isCrossRepository": True})
            self.assertFalse(d._background_tasks)
        store.set_poll_watermark("plugin", "pr_arch_review:1", {"state": "passed", "base": base,
                                                              "head": head, "branch": "main"})
        self.assertEqual(len(await tick_pr_approval_poll(d, proj, now_ts=1001, open_prs=[raw])), 1)
        payload = {"pr_number": 1, "rule_id": "manual_merge_ready", "action": "merge_squash",
                   "base_ref": "main", "base_sha": "c" * 40, "head_sha": head, "requested_by": 100}
        result = await execute_pr_approval_action(d, proj, -100, 1, "pr_merge_execute", payload, from_id=100)
        self.assertFalse(result["ok"])
        d.github.amerge_pr.assert_not_awaited()
        self.assertTrue(any(c.args[0] == "pr_action_rejected" for c in d._audit.call_args_list))
