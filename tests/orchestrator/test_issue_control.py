"""Issue-scoped pause/resume/cancel controls and safe registered worktree recovery."""

from __future__ import annotations

import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from role_hub.adapters.git_worktree import create_worktree, managed_worktree_head, remove_managed_worktree
from role_hub.adapters.store import RoleHubStore
from role_hub.core.models import TaskStatus
from role_hub.orchestrator import issue_control
from role_hub.orchestrator.dispatcher import ProjectConfig


class TestIssueControl(unittest.IsolatedAsyncioTestCase):
    async def test_pause_and_resume_only_the_target_issue(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = RoleHubStore(Path(temp) / "state.db")
            self.addCleanup(store.close)
            proj = ProjectConfig("plugin", -100, "owner/plugin", temp, temp, release_flow=True)
            target = store.create_task(project_id="plugin", issue_id=1, from_role="owner", to_role="architect",
                                       mode="tg", payload={"text": "review"})
            other = store.create_task(project_id="plugin", issue_id=2, from_role="owner", to_role="architect",
                                      mode="tg", payload={"text": "other"})
            d = SimpleNamespace(store=store, _issue_stop_events={}, _background_tasks=set(),
                                _answer_cb_safe=AsyncMock(), execute_task=AsyncMock())
            result = await issue_control.handle_issue_control(d, proj, 1, "cb", 1, "issue_pause", {"issue_id": 1})
            self.assertTrue(result["ok"])
            self.assertTrue(issue_control.blocked(d, proj, 1))
            self.assertEqual(store.get_task(target)["status"], TaskStatus.CANCELLED.value)
            self.assertEqual(store.get_task(other)["status"], TaskStatus.QUEUED.value)
            result = await issue_control.handle_issue_control(d, proj, 1, "cb", 1, "issue_resume", {"issue_id": 1})
            self.assertTrue(result["ok"])
            self.assertFalse(issue_control.blocked(d, proj, 1))
            await asyncio.gather(*d._background_tasks)
            d.execute_task.assert_awaited_once()

    async def test_cancel_requires_confirmation_and_keeps_failed_cleanup_visible(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = RoleHubStore(Path(temp) / "state.db")
            self.addCleanup(store.close)
            proj = ProjectConfig("plugin", -100, "owner/plugin", temp, temp, release_flow=True)
            store.register_worktree("plugin", 1, "dev-hotfix", str(Path(temp) / "missing"), "rolehub/issue-1")
            d = SimpleNamespace(store=store, _issue_stop_events={}, _answer_cb_safe=AsyncMock())
            res = await issue_control.handle_issue_control(d, proj, 1, "cb", 1, "issue_cancel_request", {"issue_id": 1})
            self.assertTrue(res["ok"])
            self.assertFalse(store.has_issue_closure("plugin", 1))
            denied = await issue_control.handle_issue_control(
                d, proj, 1, "cb", 2, "issue_cancel_confirm", {"issue_id": 1, "requested_by": 1},
            )
            self.assertFalse(denied["ok"])
            result = await issue_control.handle_issue_control(
                d, proj, 1, "cb", 1, "issue_cancel_confirm", {"issue_id": 1, "requested_by": 1},
            )
            self.assertFalse(result["ok"])
            self.assertEqual(issue_control.control_state(d, proj, 1)["state"], "cleanup_failed")
            self.assertFalse(store.has_issue_closure("plugin", 1))

    def test_verified_cleanup_removes_only_the_registered_issue_branch(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            root = Path(temp) / "worktrees"
            repo.mkdir()
            def git(*args: str) -> str:
                return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                                      check=True).stdout.strip()
            git("init", "-b", "main")
            git("-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
                "commit", "--allow-empty", "-m", "init")
            branch = "rolehub/issue-1"
            wt = create_worktree(repo, root, branch, base_ref="main")
            (wt / "draft.txt").write_text("unfinished", encoding="utf-8")
            registered = Mock(side_effect=lambda path: path == str(wt.resolve()))
            head = managed_worktree_head(repo, wt, root, branch, registered)
            self.assertTrue(head)
            self.assertFalse(remove_managed_worktree(repo, wt, root, branch_name=branch, discard=False,
                                                     registered_check=registered, expected_head=head)[0])
            self.assertTrue(wt.exists())
            self.assertTrue(remove_managed_worktree(repo, wt, root, branch_name=branch, discard=True,
                                                    registered_check=registered, expected_head=head)[0])
            self.assertFalse(wt.exists())
            self.assertEqual(git("branch", "--list", branch), "")
            self.assertEqual(git("branch", "--show-current"), "main")
