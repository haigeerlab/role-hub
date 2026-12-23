"""Architecture repair handoff and owner-only release authorization regression."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from role_hub.adapters.store import RoleHubStore
from role_hub.core.models import TaskStatus
from role_hub.orchestrator import architecture_remediation, release_authorization
from role_hub.orchestrator.project_config import ProjectConfig


class TestApprovalClosure(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = RoleHubStore(Path(tmp.name) / "state.db")
        self.addCleanup(self.store.close)
        self.proj = ProjectConfig("plugin", -100, "owner/plugin", tmp.name, tmp.name,
                                  release_flow=True, owner_tg_ids=frozenset({10}))
        self.head, self.base = "a" * 40, "b" * 40
        self.raw = {"number": 12, "state": "OPEN", "isCrossRepository": False,
                    "headRefName": "rolehub/issue-7", "headRefOid": self.head,
                    "baseRefOid": self.base, "baseRefName": "main"}
        self.evidence = {"state": "blocked", "head": self.head, "base": self.base, "branch": "main"}
        self.store.enqueue_outbox("telegram", "send_message", {}, notice_refs=(("plugin", 7),))
        self.store.set_poll_watermark("plugin", "development_pr:7", {"pr": 12, "head": self.head, "base": "main"})
        self.d = SimpleNamespace(store=self.store, _background_tasks=set(), _workspace_locks={},
                                 _enqueue_tg_alert=Mock(),
                                 _answer_cb_safe=AsyncMock(), _audit=Mock(),
                                 github=SimpleNamespace(aget_pr_with_status=AsyncMock(return_value=self.raw)))

        async def execute(proj, task_id, *_args, **_kwargs):
            self.store.complete_task(task_id, TaskStatus.FAIL)

        self.d.execute_task = AsyncMock(side_effect=execute)

    async def test_two_rounds_then_owner_notification_and_no_duplicates(self) -> None:
        for _ in range(2):
            await architecture_remediation.schedule_remediation(self.d, self.proj, self.raw, self.evidence)
            await asyncio.gather(*self.d._background_tasks)
        for _ in range(2):
            await architecture_remediation.schedule_remediation(self.d, self.proj, self.raw, self.evidence)
        self.assertEqual(self.d.execute_task.await_count, 2)
        self.assertTrue(self.store.get_poll_watermark("plugin", "pr_arch_remediation:12")["stopped"])
        self.assertTrue(any("两轮" in call.args[1] for call in self.d._enqueue_tg_alert.call_args_list))
        markup = self.d._enqueue_tg_alert.call_args_list[0].kwargs["reply_markup"]
        labels = {button["text"] for row in markup["inline_keyboard"] for button in row}
        self.assertIn("查看审查问题", labels)
        self.assertTrue(any("暂停" in text for text in labels))
        self.assertTrue(any("取消" in text for text in labels))

    async def test_foreign_pr_and_changed_head_never_dispatch(self) -> None:
        await architecture_remediation.schedule_remediation(
            self.d, self.proj, {**self.raw, "isCrossRepository": True}, self.evidence,
        )
        self.d.execute_task.assert_not_awaited()
        self.d.github.aget_pr_with_status.return_value = {**self.raw, "headRefOid": "c" * 40}
        await architecture_remediation.schedule_remediation(self.d, self.proj, self.raw, self.evidence)
        self.d.execute_task.assert_not_awaited()

    async def test_release_requires_owner_and_exact_ci_snapshot(self) -> None:
        plan = {"head": self.head, "base": "main", "version": "1.0.1", "ci_green": True,
                "driver": "human", "policy": "human", "version_file": "pyproject.toml", "pr_number": 12}
        with patch.object(release_authorization, "snapshot", AsyncMock(return_value=plan)):
            no = await release_authorization.authorize(self.d, self.proj, plan, 99, 1, "cb")
            self.assertFalse(no["ok"])
            stale = await release_authorization.authorize(self.d, self.proj, {**plan, "head": self.base}, 10, 1, "cb")
            self.assertFalse(stale["ok"])
            yes = await release_authorization.authorize(self.d, self.proj, plan, 10, 1, "cb")
            self.assertTrue(yes["ok"])
        receipt = self.store.get_poll_watermark("plugin", "pending_release_authorization")
        self.assertEqual(receipt["state"], "approved_manual")
        self.assertEqual(receipt["owner"], 10)
        self.assertFalse(self.d._background_tasks)
        self.d.github.aget_release = AsyncMock(return_value={"tagName": "v1.0.1", "publishedAt": "2026-12-22"})
        self.d.github.aresolve_release_commit = AsyncMock(return_value=self.head)
        with patch.object(release_authorization, "snapshot", AsyncMock(return_value=None)):
            self.assertTrue(await release_authorization.tick(self.d, self.proj))
        self.assertEqual(self.store.get_poll_watermark("plugin", "pending_release_authorization")["state"], "published")

    async def test_auto_confirm_uses_driver_after_exact_owner_approval(self) -> None:
        plan = {"head": self.head, "base": "main", "version": "1.0.1", "ci_green": True,
                "driver": "plugin", "policy": "auto-confirm", "version_file": "plugin.json", "pr_number": 12}
        with (patch.object(release_authorization, "snapshot", AsyncMock(return_value=plan)),
              patch.object(release_authorization.development_delivery, "prepare_context", AsyncMock()),
              patch.object(release_authorization.driver, "execute_plugin_release") as run):
            self.assertTrue(await release_authorization.tick(self.d, self.proj))
            self.assertFalse(await release_authorization.tick(self.d, self.proj))
            self.assertTrue((await release_authorization.authorize(self.d, self.proj, plan, 10, 1, "cb"))["ok"])
            await asyncio.gather(*self.d._background_tasks)
            run.assert_called_once_with(self.proj.local_path, self.proj.repo, plan, 10)
        self.assertEqual(self.store.get_poll_watermark("plugin", "pending_release_authorization")["state"], "executed")

    async def test_waiting_card_covers_external_and_ci_blocked_non_auto_pr(self) -> None:
        from role_hub.core.pr_approvals import PrSnapshot
        from role_hub.orchestrator import pr_waiting

        notified = {}
        policy = SimpleNamespace(ignore_labels=frozenset(), allowed_base_refs=frozenset({"main"}))
        proj = SimpleNamespace(repo="owner/plugin", project_id="plugin", pr_approvals=policy)
        raw = {**self.raw, "isCrossRepository": True}
        snap = PrSnapshot.from_github_dict(raw, repo=proj.repo)
        pr_waiting.notify_waiting(self.d, proj, snap, raw, notified, 100)
        pr_waiting.notify_waiting(self.d, proj, snap, raw, notified, 101)
        self.assertEqual(self.d._enqueue_tg_alert.call_count, 1)
        raw = {**self.raw, "statusCheckRollup": [{"context": "ci", "state": "FAILURE"}]}
        pr_waiting.notify_waiting(self.d, proj, PrSnapshot.from_github_dict(raw), raw, notified, 102)
        self.assertEqual(self.d._enqueue_tg_alert.call_count, 2)


    async def test_review_details_requires_current_exact_evidence(self) -> None:
        self.store.set_poll_watermark("plugin", "pr_arch_review:12", self.evidence)
        payload = {"pr_number": 12, "head": self.head, "base": self.base}
        self.assertFalse((await architecture_remediation.show_details(
            self.d, self.proj, {**payload, "head": self.base}, 10, "cb",
        ))["ok"])
        self.assertTrue((await architecture_remediation.show_details(self.d, self.proj, payload, 10, "cb"))["ok"])
        self.assertEqual(self.d._enqueue_tg_alert.call_count, 1)

    async def test_new_auto_merge_request_blocks_repair(self) -> None:
        self.d.github.aget_pr_with_status.return_value = {**self.raw, "autoMergeRequest": {"enabledAt": "now"}}
        await architecture_remediation.schedule_remediation(self.d, self.proj, self.raw, self.evidence)
        self.d.execute_task.assert_not_awaited()


    async def test_changed_base_reemits_blocked_manual_card_even_if_head_same(self) -> None:
        raw = {**self.raw, "isCrossRepository": True}
        self.assertTrue(await architecture_remediation.schedule_remediation(self.d, self.proj, raw, self.evidence))
        self.assertFalse(await architecture_remediation.schedule_remediation(self.d, self.proj, raw, self.evidence))
        new_base = "c" * 40
        self.assertTrue(await architecture_remediation.schedule_remediation(
            self.d, self.proj, {**raw, "baseRefOid": new_base}, {**self.evidence, "base": new_base},
        ))
        self.assertEqual(self.d._enqueue_tg_alert.call_count, 2)
