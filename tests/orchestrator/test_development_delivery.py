"""Regression coverage for managed development PR delivery without role credentials."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from role_hub.adapters import github_pr
from role_hub.orchestrator import development_delivery
from role_hub.orchestrator.project_config import ProjectConfig


class TestDevelopmentDelivery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.proj = ProjectConfig("plugin", -100, "owner/plugin", "/tmp/repo", "/tmp/worktrees", release_flow=True)
        self.head = "a" * 40
        self.path = Path("/tmp/worktrees/rolehub/issue-7")
        self.store = Mock()
        self.store.get_issue_creation_notice.return_value = {"event_id": 1}
        self.store.has_issue_closure.return_value = False
        self.store.get_poll_watermark.return_value = None
        self.github = SimpleNamespace(
            aget_issue=AsyncMock(return_value={"number": 7, "state": "OPEN"}),
            aensure_managed_pr=AsyncMock(return_value={"number": 10, "body": "Refs #7", "headRefOid": self.head}),
        )
        self.d = SimpleNamespace(store=self.store, github=self.github)

    async def test_managed_issue_submits_exact_committed_head(self) -> None:
        with patch.object(development_delivery, "push_managed_development_head", return_value=self.head) as push:
            result = await development_delivery.deliver_pr(self.d, self.proj, 7, self.path, self.head)
        self.assertEqual(result["number"], 10)
        push.assert_called_once()
        self.github.aensure_managed_pr.assert_awaited_once_with(
            "owner/plugin", "main", "rolehub/issue-7", self.head, 7,
        )

    async def test_external_issue_cannot_trigger_push(self) -> None:
        self.store.get_issue_creation_notice.return_value = None
        with patch.object(development_delivery, "push_managed_development_head") as push:
            with self.assertRaises(RuntimeError):
                await development_delivery.deliver_pr(self.d, self.proj, 7, self.path, self.head)
        push.assert_not_called()
        self.github.aensure_managed_pr.assert_not_awaited()

    async def test_paused_issue_never_pushes(self) -> None:
        self.store.get_poll_watermark.return_value = {"state": "paused"}
        with patch.object(development_delivery, "push_managed_development_head") as push:
            with self.assertRaises(RuntimeError):
                await development_delivery.deliver_pr(self.d, self.proj, 7, self.path, self.head)
        push.assert_not_called()


    async def test_changed_head_is_not_used(self) -> None:
        with patch.object(development_delivery, "push_managed_development_head", return_value="b" * 40):
            with self.assertRaises(RuntimeError):
                await development_delivery.deliver_pr(self.d, self.proj, 7, self.path, self.head)
        self.github.aensure_managed_pr.assert_not_awaited()

    def test_create_then_recover_existing_pr_and_reject_tampered_body(self) -> None:
        records = []
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            body_file = Path(tmp) / "body.md"

            def write_body(body: str) -> Path:
                body_file.write_text(body, encoding="utf-8")
                return body_file

            def run(args, **kwargs):
                calls.append(args)
                if args[:2] == ["pr", "create"]:
                    records.append({
                        "number": 10, "headRefName": "rolehub/issue-7", "headRefOid": self.head,
                        "baseRefName": "main", "state": "OPEN", "isCrossRepository": False,
                        "body": body_file.read_text(encoding="utf-8"),
                    })
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps(records))

            args = (run, write_body, "owner/plugin", "main", "rolehub/issue-7", self.head, 7)
            result = github_pr.ensure_managed_pr(*args)
            self.assertIn("\nRefs #7\n", result["body"])
            self.assertFalse(body_file.exists())
            self.assertEqual(github_pr.ensure_managed_pr(*args)["number"], 10)
            self.assertEqual(sum(c[:2] == ["pr", "create"] for c in calls), 1)
            records[0]["body"] = "Refs #99"
            with self.assertRaises(RuntimeError):
                github_pr.ensure_managed_pr(*args)
