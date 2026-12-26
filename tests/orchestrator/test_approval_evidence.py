"""Verify that preauthorized actions use live rules and matching review evidence."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import patch

from role_hub.core.pr_approvals import ApprovalExecutionMode
from role_hub.orchestrator import architecture_review
from role_hub.orchestrator.pr_approval_auto import execute_auto_pr_approval
from tests.orchestrator.test_pr_approvals_auto import CI_GREEN, SHA_A, SHA_B, T4_PENDING, PrAutoFixture


class TestApprovalEvidence(PrAutoFixture):
    async def test_matching_delivery_reroutes_legacy_review_only_once(self) -> None:
        pr = self._ready_pr(number=12, statusCheckRollup=[CI_GREEN, T4_PENDING])
        self._seed_arch_pass("arch-harness", 12, ["src/a.py"])
        key = "pr_arch_review:12"
        result = self.store.get_poll_watermark("arch-harness", key)
        self.store.set_poll_watermark("arch-harness", key, {
            "state": "passed", "base": SHA_B, "head": SHA_A, "branch": "main",
        })
        result.update(reviewed=1, suggestions=0)
        with patch.object(architecture_review, "review_pr", return_value=result) as review:
            architecture_review.request_review(self.dispatcher, self.proj, pr)
            await asyncio.gather(*self.dispatcher._background_tasks)
            self.assertEqual(review.call_args.kwargs["author_host"], "agy")
            architecture_review.request_review(self.dispatcher, self.proj, pr)
            self.assertFalse(self.dispatcher._background_tasks)
            review.assert_called_once()
        proof = architecture_review.get_passed_review_evidence(self.dispatcher, self.proj, pr)
        self.assertTrue(proof["cross_vendor_verified"])
        comments = [event["payload"]["body"] for event in self.store.fetch_due_outbox()
                    if event["action"] == "review_comment"]
        self.assertEqual(len(comments), 1)
        self.assertIn("Codex", comments[0])
        self.assertIn("异厂商已验证", comments[0])

    async def test_legacy_arch_pass_cannot_approve_or_merge_t4(self) -> None:
        for number, context in ((37, T4_PENDING), (38, {"context": "autopilot/t4-guard", "state": "SUCCESS",
                                                        "description": "t4-guard [t4-approved]"})):
            self.store.set_poll_watermark("arch-harness", f"pr_arch_review:{number}", {
                "state": "passed", "base": SHA_B, "head": SHA_A, "branch": "main", "changed_paths": ["a.py"],
            })
            self.open_prs = [self._ready_pr(number=number, statusCheckRollup=[CI_GREEN, context])]
            alerts = await self.sched.tick_pr_approval_poll(self.proj, now_ts=1000)
            self.assertNotIn("auto_action", alerts[0])
            self.assertEqual(await self.sched.tick_pr_approval_poll(self.proj, now_ts=1010), [])
        self.assertFalse(any(c[1:3] in (["pr", "comment"], ["pr", "merge"]) for c in self.gh_calls))

    async def test_cross_vendor_result_is_bound_to_current_managed_delivery(self) -> None:
        self._seed_arch_pass("arch-harness", 36, ["src/a.py"])
        self.open_prs = [self._ready_pr(number=36, statusCheckRollup=[CI_GREEN, T4_PENDING])]
        self.store.set_poll_watermark("arch-harness", "development_pr:36", {
            "pr": 36, "head": "d" * 40, "base": "main", "author_host": "agy",
        })
        alerts = await self.sched.tick_pr_approval_poll(self.proj, now_ts=1000)
        self.assertNotIn("auto_action", alerts[0])
        self.assertFalse(any(c[1:3] == ["pr", "comment"] for c in self.gh_calls))
        await self.dispatcher.flush_outbox_once()
        self.assertFalse(any("异厂商已验证" in str(p.get("text")) for _, p in self.tg_calls))

    async def test_ordinary_non_t4_keeps_single_arch_review(self) -> None:
        self.store.set_poll_watermark("arch-harness", "pr_arch_review:39", {
            "state": "passed", "base": SHA_B, "head": SHA_A, "branch": "main", "changed_paths": ["src/a.py"],
        })
        non_t4 = {"context": "autopilot/t4-guard", "state": "SUCCESS", "description": "t4-guard [non-t4]"}
        self.open_prs = [self._ready_pr(number=39, statusCheckRollup=[CI_GREEN, non_t4])]
        alerts = await self.sched.tick_pr_approval_poll(self.proj, now_ts=1000)
        self.assertEqual(alerts[0]["auto_action"], "merge")

    async def test_auto_action_needs_live_authorization_and_verified_status(self) -> None:
        proj = self.proj
        merge = proj.pr_approvals.rules[1]
        manual = replace(merge, execution_mode=ApprovalExecutionMode.MANUAL)
        withdrawn = replace(proj, pr_approvals=replace(proj.pr_approvals, rules=(manual,)))
        self._seed_arch_pass("arch-harness", 40, ["src/a.py"])
        green = self._ready_pr(number=40)
        unknown = self._ready_pr(number=40, statusCheckRollup=[CI_GREEN, {"context": "autopilot/t4-guard",
                                                                        "state": "SUCCESS"}])
        merge_only = replace(proj, pr_approvals=replace(proj.pr_approvals, rules=(merge,)))
        missing_guard = self._ready_pr(number=40, statusCheckRollup=[CI_GREEN])
        for project, live in ((withdrawn, green), (proj, unknown), (merge_only, missing_guard)):
            with self.subTest(live=live):
                self.pr_view_override = live
                result = await execute_auto_pr_approval(
                    self.dispatcher, project, pr_number=40, rule=merge, expected_base="main",
                    expected_base_sha=SHA_B, expected_head_sha=SHA_A, now_ts=1000,
                )
                self.assertNotEqual(result["status"], "auto_merged")
        self.assertFalse(any(c[1:3] == ["pr", "merge"] for c in self.gh_calls))
