"""Only matching, complete Delegate review evidence may enable a plugin approval."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from role_hub.adapters.architecture_review import _review_summary, review_pr
from role_hub.adapters.github import GitHubAdapter
from role_hub.orchestrator.architecture_review import approval_review_passed
from role_hub.orchestrator.dispatcher import ProjectConfig


class TestArchitectureReview(unittest.TestCase):
    def test_malformed_pr_number_does_not_start_review(self) -> None:
        from role_hub.orchestrator.architecture_review import request_review

        raw = {"state": "OPEN", "isCrossRepository": False, "baseRefOid": "a" * 40,
               "headRefOid": "b" * 40, "baseRefName": "main"}
        dispatcher = Mock()
        for number in (None, "invalid", "12", False, -1):
            with self.subTest(number=number):
                request_review(dispatcher, Mock(), {**raw, "number": number})
        request_review(dispatcher, Mock(), raw)
        dispatcher.store.get_poll_watermark.assert_not_called()

    def test_reviewer_relationship_comes_from_full_report_and_trusted_author(self) -> None:
        base, head = "a" * 40, "b" * 40
        for author, backend, vendor, same, verified in (
            ("agy", "codex", "openai", False, True),
            ("codex", "agy", "google", False, True),
            ("claude-code", "agy", "google", False, True),
            ("agy", "agy", "google", False, False),
            ("agy", "agy", "google", True, False),
            ("agy", "codex", "openai", None, False),
            ("agy", "codex", "openai", 0, False),
            ("agy", "codex", "google", False, False),
            (None, "agy", "google", False, False),
        ):
            with self.subTest(author=author, backend=backend, vendor=vendor, same=same):
                summary = {"execution_status": "completed", "backend": backend, "report_path": "test.report.json",
                           "criteria": "delivery-v2", "review_outcome": "no_findings_in_scope",
                           "counts": {"blocking": 0}}
                report = {**summary, "reviewed": ["a.py"], "unreviewed": [], "findings": [],
                          "scope": {"baseline": {"from": base, "to": head}, "fingerprint": {"paths": ["a.py"]}},
                          "reviewer": {"vendor": vendor, "backend": backend, "same_vendor": same}}
                with patch("role_hub.adapters.architecture_review._read_report", return_value=(report, "d" * 64)):
                    evidence = _review_summary(summary, base, head, author_host=author)
                    self.assertEqual(evidence["state"], "passed")
                    self.assertIs(evidence["cross_vendor_verified"], verified)
                    for reviewer in (None, {**report["reviewer"], "backend": "other"}):
                        report["reviewer"] = reviewer
                        self.assertFalse(_review_summary(summary, base, head, author_host=author)
                                         ["cross_vendor_verified"])

    def test_native_previous_report_used_for_same_scope(self) -> None:
        import subprocess

        base, first, head = "a" * 40, "b" * 40, "c" * 40
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp) / "delegate-review"
            reports.mkdir()
            path = reports / "first.report.json"
            prior_report = {"backend": "agy", "execution_status": "completed", "scope": {
                "baseline": {"from": base, "to": first}, "paths": {"include": ["src", "tests"], "exclude": []}}}
            path.write_text(json.dumps(prior_report), encoding="utf-8")
            prior = {"report_path": str(path), "report_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                     "review_base": base, "head": first, "blocking": 1}
            def git(_repo, args):
                if args[0] == "ls-tree":
                    return "src\0tests\0"
                if args[0] == "diff":
                    return "src/a.py\0tests/test_a.py\0"
                if args == ["merge-base", base, head]:
                    return base
                return ""
            module = "role_hub.adapters.architecture_review"
            with (patch(f"{module}.tempfile.gettempdir", return_value=tmp),
                  patch(f"{module}.inspect_git_repo_identity",
                        return_value=({"origin_slug": "owner/plugin", "main_repo_root": tmp}, None)),
                  patch(f"{module}.Path.is_file", return_value=True), patch(f"{module}._git", side_effect=git),
                  patch(f"{module}.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "{}", "")) as run,
                  patch(f"{module}._review_summary", return_value={"state": "passed"}) as summary):
                self.assertEqual(review_pr(tmp, "owner/plugin", base, head, prior)["state"], "passed")
                command = run.call_args.args[0]
                self.assertIn("--previous-report", command)
                self.assertIn("--paths=tests", command)
                self.assertIn("--paths=src", command)
                self.assertEqual(summary.call_args.kwargs["previous_count"], 1)
                self.assertEqual(summary.call_args.kwargs["expected_paths"], ["src/a.py", "tests/test_a.py"])
                run.side_effect = [subprocess.CompletedProcess([], 1, "", ""),
                                   subprocess.CompletedProcess([], 0, "{}", "")]
                self.assertEqual(review_pr(tmp, "owner/plugin", base, head, prior)["state"], "passed")
                self.assertNotIn("--previous-report", run.call_args.args[0])
                self.assertEqual(summary.call_args.kwargs["previous_count"], 0)
                run.side_effect = None
                prior_report["backend"] = "codex"
                prior_report["reviewer"] = {"backend": "codex", "vendor": "openai", "same_vendor": False}
                path.write_text(json.dumps(prior_report), encoding="utf-8")
                prior.update(report_sha256=hashlib.sha256(path.read_bytes()).hexdigest(), author_host="agy",
                             backend="codex")
                review_pr(tmp, "owner/plugin", base, head, prior, author_host="agy")
                command = run.call_args.args[0]
                self.assertNotIn("--backend", command)
                self.assertEqual(command[command.index("--author-host") + 1], "agy")
                self.assertIn("--previous-report", command)
                review_pr(tmp, "owner/plugin", base, head, prior, author_host="codex")
                self.assertNotIn("--previous-report", run.call_args.args[0])
                path.unlink()
                run.side_effect = None
                self.assertEqual(review_pr(tmp, "owner/plugin", base, head, prior)["state"], "passed")
                self.assertNotIn("--previous-report", run.call_args.args[0])

    def test_review_comment_is_deduplicated_by_authenticated_author(self) -> None:
        import subprocess

        body = "RoleHub architecture review passed"
        for viewer_author in (True, False):
            runner = Mock(side_effect=[subprocess.CompletedProcess([], 0, json.dumps({"isCrossRepository": False,
                "comments": [{"viewerDidAuthor": viewer_author, "body": body}]}), ""),
                subprocess.CompletedProcess([], 0, "", "")])
            github = GitHubAdapter(runner=runner)
            github.comment_pr_review_once("owner/plugin", 42, body)
            self.assertEqual(runner.call_count, 1 if viewer_author else 2)
            if not viewer_author:
                self.assertIn("--body-file", runner.call_args.args[0])

    def test_recheck_unresolved_previous_blocker_is_not_a_pass(self) -> None:
        base, head = "a" * 40, "b" * 40
        prior_digest = "d" * 64
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp) / "delegate-review"
            reports.mkdir()
            path = reports / "recheck.report.json"
            finding = {"severity": "blocking", "title": "contract failure", "file": "a.py", "line": 1}
            report = {"backend": "agy", "execution_status": "completed", "review_outcome": "findings",
                      "criteria": "delivery-v2",
                      "scope": {"baseline": {"from": base, "to": head}, "fingerprint": {"paths": ["a.py"]}},
                      "reviewed": ["a.py"], "unreviewed": [], "findings": [],
                      "recheck": {"previous_report_sha256": prior_digest,
                                  "items": [{"index": 1, "status": "unresolved", "finding": finding}]}}
            summary = {"backend": "agy", "execution_status": "completed", "review_outcome": "findings",
                       "criteria": "delivery-v2",
                       "report_path": str(path), "counts": {"blocking": 0, "suggestion": 0, "other": 0}}
            with patch("role_hub.adapters.architecture_review.tempfile.gettempdir", return_value=tmp):
                path.write_text(json.dumps(report), encoding="utf-8")
                evidence = _review_summary(summary, base, head, previous_digest=prior_digest, previous_count=1)
                self.assertEqual((evidence["state"], evidence["blocking"], evidence["mode"]), ("blocked", 1, "recheck"))
                self.assertEqual(evidence["report_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
                report["recheck"]["items"][0]["status"] = "resolved"
                report["review_outcome"] = summary["review_outcome"] = "no_findings_in_scope"
                path.write_text(json.dumps(report), encoding="utf-8")
                self.assertEqual(_review_summary(summary, base, head, previous_digest=prior_digest,
                                                 previous_count=1)["state"], "passed")
                self.assertEqual(_review_summary(summary, base, head, previous_digest="e" * 64,
                                                 previous_count=1)["state"], "failed")
                self.assertEqual(_review_summary(summary, base, head, previous_digest=prior_digest,
                                                 previous_count=2)["state"], "failed")

    def test_summary_rejects_incomplete_blocking_or_stale_evidence(self) -> None:
        base, head = "a" * 40, "b" * 40
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp) / "delegate-review"
            reports.mkdir()
            report_path = reports / "test.report.json"
            report = {
                "backend": "agy", "execution_status": "completed", "review_outcome": "no_findings_in_scope",
                "criteria": "delivery-v2",
                "scope": {"baseline": {"from": base, "to": head}, "fingerprint": {"paths": ["a.py"]}},
                "reviewed": ["a.py"], "unreviewed": [], "findings": [],
            }
            summary = {"backend": "agy", "execution_status": "completed", "review_outcome": "no_findings_in_scope",
                       "criteria": "delivery-v2",
                       "report_path": str(report_path), "counts": {"blocking": 0, "other": 0}}
            with patch("role_hub.adapters.architecture_review.tempfile.gettempdir", return_value=tmp):
                report_path.write_text(json.dumps(report), encoding="utf-8")
                evidence = _review_summary(summary, base, head)
                self.assertEqual(evidence["state"], "passed")
                self.assertEqual(evidence["changed_paths"], ["a.py"])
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
    async def test_blocked_review_rechecks_and_queues_safe_comment_per_head(self) -> None:
        import asyncio
        from unittest.mock import AsyncMock

        from role_hub.adapters.store import RoleHubStore
        from role_hub.orchestrator import architecture_review

        with tempfile.TemporaryDirectory() as tmp:
            store = RoleHubStore(Path(tmp) / "state.db")
            self.addCleanup(store.close)
            proj = ProjectConfig("plugin", -100, "owner/plugin", tmp, tmp, release_flow=True)
            d = SimpleNamespace(store=store, _architecture_review_lock=asyncio.Lock(),
                                _architecture_review_inflight=set(),
                                _background_tasks=set(), _enqueue_tg_alert=Mock())
            base, first, head = "a" * 40, "b" * 40, "c" * 40
            raw = {"number": 42, "state": "OPEN", "isCrossRepository": False, "baseRefOid": base,
                   "headRefOid": first, "baseRefName": "main"}
            blocked = {"state": "blocked", "mode": "full", "reviewed": 2, "blocking": 1, "suggestions": 0,
                       "report_path": "/private/secret.report.json", "report_sha256": "d" * 64,
                       "findings": [{"title": "private raw finding"}]}
            passed = {"state": "passed", "mode": "recheck", "reviewed": 2, "blocking": 0, "suggestions": 1}
            with (patch.object(architecture_review, "review_pr", side_effect=[blocked, passed]) as review,
                  patch.object(architecture_review.architecture_remediation, "schedule_remediation",
                               AsyncMock(return_value=True))):
                architecture_review.request_review(d, proj, raw)
                await asyncio.gather(*d._background_tasks)
                self.assertFalse(approval_review_passed(d, proj, raw))
                current = {**raw, "headRefOid": head}
                architecture_review.request_review(d, proj, current)
                await asyncio.gather(*d._background_tasks)
                prior = review.call_args.args[-1]
                self.assertEqual(prior["head"], first)
                self.assertTrue(approval_review_passed(d, proj, current))
                architecture_review.request_review(d, proj, current)
                self.assertEqual(review.call_count, 2)
                events = store.fetch_due_outbox()
                self.assertEqual([event["action"] for event in events], ["review_comment", "review_comment"])
                bodies = [event["payload"]["body"] for event in events]
                self.assertIn(first, bodies[0])
                self.assertIn("定向复审", bodies[1])
                self.assertIn(head, bodies[1])
                self.assertNotIn("private raw finding", " ".join(bodies))
                self.assertNotIn("/private/", " ".join(bodies))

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

    async def test_require_arch_review_decoupled_allows_review_comment_delivery(self) -> None:
        from unittest.mock import AsyncMock

        from role_hub.adapters.store import RoleHubStore
        from role_hub.core.pr_approvals import PrApprovalPolicy
        from role_hub.orchestrator import github_outbox

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RoleHubStore(Path(tmp.name) / "state.db")
        self.addCleanup(store.close)
        base, head = "a" * 40, "b" * 40
        proj = ProjectConfig(
            "service",
            -100,
            "owner/service",
            tmp.name,
            tmp.name,
            release_flow=False,
            pr_approvals=PrApprovalPolicy(enabled=True, require_arch_review=True),
        )
        self.assertTrue(proj.requires_arch_review)
        store.set_poll_watermark(
            "service",
            "pr_arch_review:7",
            {"state": "passed", "base": base, "head": head, "branch": "main", "changed_paths": ["src/a.py"]},
        )
        d = SimpleNamespace(
            store=store,
            projects={"service": proj},
            github=SimpleNamespace(acomment_pr_review_once=AsyncMock()),
        )
        raw = {
            "number": 7,
            "baseRefOid": base,
            "headRefOid": head,
            "baseRefName": "main",
            "isCrossRepository": False,
        }
        self.assertTrue(approval_review_passed(d, proj, raw))
        await github_outbox.deliver(
            d,
            "review_comment",
            {"project_id": "service", "repo": "owner/service", "body": "ok"},
            7,
        )
        d.github.acomment_pr_review_once.assert_awaited_once_with("owner/service", 7, "ok")
