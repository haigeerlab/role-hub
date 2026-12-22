"""Regression coverage for plugin release closure without a QA handoff."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from role_hub.adapters.store import RoleHubStore
from role_hub.core.cards import derive_next_handoff_roles
from role_hub.orchestrator import release_flow
from role_hub.orchestrator.dispatcher import ProjectConfig
from role_hub.orchestrator.issue_control import set_control_state


class TestReleaseFlow(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = RoleHubStore(Path(self.tmp.name) / "state.db")
        self.addCleanup(self.store.close)
        self.proj = ProjectConfig("plugin", -100, "owner/plugin", self.tmp.name, self.tmp.name, release_flow=True)
        self.pr = {
            "number": 7, "state": "MERGED", "baseRefName": "main", "headRefOid": "b" * 40,
            "isCrossRepository": False, "body": "Refs #1", "mergeCommit": {"oid": "a" * 40},
            "statusCheckRollup": [{"name": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        }
        self.github = SimpleNamespace(
            aresolve_release_commit=AsyncMock(return_value="c" * 40),
            alist_merged_prs=AsyncMock(return_value=[self.pr]),
            alist_open_prs_with_status=AsyncMock(return_value=[]),
            aincludes_commit=AsyncMock(return_value=True),
            aget_issue=AsyncMock(return_value={"number": 1, "state": "OPEN", "title": "fixture"}),
        )
        self.d = SimpleNamespace(store=self.store, github=self.github)
        self.release = {"tagName": "v1.0.0", "isDraft": False, "isPrerelease": False, "publishedAt": "2026-12-20"}
        self.store.enqueue_outbox("telegram", "send_message", {"text": "fixture"}, notice_refs=(("plugin", 1),))

    def test_profile_handoff_has_no_designer_or_qa(self) -> None:
        for role in ("designer", "qa", "security"):
            self.assertFalse(self.proj.enables_role(role))
        self.assertEqual(derive_next_handoff_roles(["stage:prep", "needs:qa", "ui-change"], release_flow=True),
                         ["developer"])
        self.assertEqual(derive_next_handoff_roles(["stage:in-staging", "needs:qa"], release_flow=True), [])

    async def test_release_closure_requires_proof_and_is_idempotent(self) -> None:
        for overrides in ({"body": "Overview #1"}, {"isCrossRepository": True}, {"baseRefName": "dev"},
                          {"statusCheckRollup": []}, {"mergeCommit": {"oid": "missing"}}):
            with self.subTest(overrides=overrides):
                self.github.alist_merged_prs.return_value = [{**self.pr, **overrides}]
                result, _ = await release_flow.close_released_issues(self.d, self.proj, self.release)
                self.assertEqual(result, [])
                self.assertFalse(self.store.has_issue_closure("plugin", 1))
        self.github.alist_merged_prs.return_value = [self.pr]
        self.github.aincludes_commit.return_value = False
        self.assertEqual((await release_flow.close_released_issues(self.d, self.proj, self.release))[0], [])
        self.github.aincludes_commit.return_value = True
        self.github.alist_open_prs_with_status.return_value = [
            {"baseRefName": "main", "isCrossRepository": False, "body": "Refs #1"},
        ]
        self.assertEqual((await release_flow.close_released_issues(self.d, self.proj, self.release))[0], [])
        self.github.alist_open_prs_with_status.return_value = []
        set_control_state(self.d, self.proj, 1, {"state": "paused"})
        self.assertEqual(await release_flow.close_released_issues(self.d, self.proj, self.release), ([], True))
        set_control_state(self.d, self.proj, 1, {"state": "active"})
        self.assertEqual(
            await release_flow.close_released_issues(self.d, self.proj, self.release), ([(1, "fixture")], False),
        )
        self.assertEqual(self.store.get_issue_close_reason("plugin", 1), "released")
        self.assertEqual((await release_flow.close_released_issues(self.d, self.proj, self.release))[0], [])
        events = self.store.fetch_due_outbox()
        actions = [e["action"] for e in events if e["target"] == "github"]
        self.assertEqual(actions, ["comment", "close_issue"])

    async def test_external_or_prerelease_does_not_authorize_closure(self) -> None:
        self.github.alist_merged_prs.return_value = [{**self.pr, "body": "Refs #2"}]
        self.assertEqual((await release_flow.close_released_issues(self.d, self.proj, self.release))[0], [])
        self.github.alist_merged_prs.return_value = [self.pr]
        self.assertEqual(
            await release_flow.close_released_issues(self.d, self.proj, {**self.release, "isPrerelease": True}),
            ([], False),
        )
        self.assertFalse(self.store.has_issue_closure("plugin", 1))

    async def test_crlf_reference_and_unrelated_ci_do_not_stick_release_pending(self) -> None:
        self.pr["body"] = "Summary\r\n\r\nRefs #1\r\n"
        self.assertEqual(await release_flow.close_released_issues(self.d, self.proj, self.release),
                         ([(1, "fixture")], False))

    async def test_closed_issue_or_unreleased_merge_does_not_trigger_retry(self) -> None:
        self.pr["statusCheckRollup"] = []
        self.github.aget_issue.return_value = {"state": "CLOSED"}
        self.assertEqual(await release_flow.close_released_issues(self.d, self.proj, self.release), ([], False))
        self.github.aget_issue.return_value = {"state": "OPEN"}
        self.github.aincludes_commit.return_value = False
        self.assertEqual(await release_flow.close_released_issues(self.d, self.proj, self.release), ([], False))

    async def test_historical_retry_failure_does_not_block_fresh_release(self) -> None:
        from unittest.mock import Mock

        from role_hub.orchestrator.scheduler import RoleHubScheduler

        self.github.alist_issues = AsyncMock(return_value=[])
        self.github.alist_releases = AsyncMock(return_value=[self.release])
        self.github.aget_release = AsyncMock(side_effect=lambda repo, tag: (
            {**self.release, "body": "Overview #999", "url": "https://example.invalid/release"}
            if tag == self.release["tagName"] else (_ for _ in ()).throw(RuntimeError("tag unavailable"))
        ))
        self.d._enqueue_tg_alert = Mock()
        self.store.set_poll_watermark("plugin", "release", {
            "seen_tags": ["v0.1.0"], "pending_tags": ["v0.1.0"],
        })
        sched = RoleHubScheduler(self.d, Mock())
        self.assertEqual(await sched.tick_release_poll(self.proj), [self.release["tagName"]])
        self.assertTrue(self.store.has_issue_closure("plugin", 1))
        self.assertFalse(self.store.has_issue_closure("plugin", 999))

    async def test_cross_repo_mother_waits_for_child_release_and_its_own_pr(self) -> None:
        child = ProjectConfig("child", -100, "owner/child", self.tmp.name, self.tmp.name, release_flow=True)
        self.d.projects = {"plugin": self.proj, "child": child}
        self.store.upsert_intake_draft(
            "draft", -100, 1, 1, "plugin", 1, "test", status="CREATED",
            plan={"main_project": "plugin", "sub_tasks": [{"key": "sub", "project_id": "child"}]},
            created_state={"mother_number": 1, "sub_numbers": {"sub": 2}},
        )
        self.github.alist_issues = AsyncMock(return_value=[{"number": 1, "state": "OPEN"}])
        await release_flow.close_completed_mothers(self.d, self.proj)
        self.assertFalse(self.store.has_issue_closure("plugin", 1))
        self.store.enqueue_release_closure("child", child.repo, 2, "fixture release")
        self.github.aget_issue.side_effect = lambda repo, num: {"state": "CLOSED" if num == 2 else "OPEN"}
        await release_flow.close_completed_mothers(self.d, self.proj)
        self.assertFalse(self.store.has_issue_closure("plugin", 1))
        self.github.alist_merged_prs.return_value.append({**self.pr, "number": 8, "isCrossRepository": True})
        self.assertEqual(await release_flow.close_released_issues(self.d, self.proj, self.release), ([], False))
        await release_flow.close_completed_mothers(self.d, self.proj)
        self.assertEqual(self.store.get_issue_close_reason("plugin", 1), "released")

    async def test_multi_pr_requires_every_local_merge_and_ci_to_be_included(self) -> None:
        second = {**self.pr, "number": 8, "mergeCommit": {"oid": "d" * 40}}
        self.github.alist_merged_prs.return_value = [self.pr, second]
        self.github.aincludes_commit.side_effect = lambda repo, sha, target: sha != "d" * 40
        self.assertEqual(await release_flow.close_released_issues(self.d, self.proj, self.release), ([], False))
        self.github.aincludes_commit.side_effect = None
        second["statusCheckRollup"] = [{"status": "COMPLETED", "conclusion": "FAILURE"}]
        self.assertEqual(await release_flow.close_released_issues(self.d, self.proj, self.release), ([], False))
        second["statusCheckRollup"] = [{"status": "IN_PROGRESS", "conclusion": ""}]
        self.assertEqual(await release_flow.close_released_issues(self.d, self.proj, self.release), ([], True))
        second["statusCheckRollup"] = self.pr["statusCheckRollup"]
        self.github.alist_open_prs_with_status.return_value = [
            {"baseRefName": "main", "isCrossRepository": True, "body": "Refs #1"},
        ]
        self.assertEqual(await release_flow.close_released_issues(self.d, self.proj, self.release),
                         ([(1, "fixture")], False))

    async def test_missing_open_pr_metadata_fails_closed(self) -> None:
        self.github.alist_open_prs_with_status.return_value = [{"baseRefName": "main", "body": "Refs #1"}]
        self.assertEqual(await release_flow.close_released_issues(self.d, self.proj, self.release), ([], False))
        self.assertFalse(self.store.has_issue_closure("plugin", 1))

    async def test_pending_queue_expires_and_keeps_newest_five(self) -> None:
        from unittest.mock import Mock, patch

        from role_hub.orchestrator.scheduler import RoleHubScheduler

        self.github.alist_issues = AsyncMock(return_value=[])
        self.github.alist_releases = AsyncMock(return_value=[])
        self.github.aget_release = AsyncMock(side_effect=RuntimeError("missing tag"))
        self.d._enqueue_tg_alert = Mock()
        now = 10 * 86400
        pending = {f"v{i}": {"first": now - 100 + i, "retry_at": now + 300, "failures": 0} for i in range(6)}
        pending["expired"] = {"first": 0, "retry_at": 0, "failures": 0}
        pending["failed"] = {"first": now - 101, "retry_at": 0, "failures": 2}
        self.store.set_poll_watermark("plugin", "release", {"seen_tags": [], "pending_tags": pending})
        with patch("role_hub.orchestrator.scheduler.time.time", return_value=now):
            await RoleHubScheduler(self.d, Mock()).tick_release_poll(self.proj)
        result = self.store.get_poll_watermark("plugin", "release")["pending_tags"]
        self.assertEqual(set(result), {"v1", "v2", "v3", "v4", "v5"})
