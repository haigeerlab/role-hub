"""Regression coverage for managed development PR delivery without role credentials."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from role_hub.adapters import git_worktree, github_pr
from role_hub.adapters.git_delivery_context import delivery_context
from role_hub.core.models import TaskStatus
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
        self.store.get_poll_watermark.side_effect = lambda _, key: (
            {"fingerprint": "c" * 64} if key == "development_git_context" else None
        )
        self.store.list_active_worktrees.return_value = [{"worktree_path": str(self.path),
                                                        "branch_name": "rolehub/issue-7"}]
        self.github = SimpleNamespace(
            aget_issue=AsyncMock(return_value={"number": 7, "state": "OPEN"}),
            aensure_managed_pr=AsyncMock(return_value={"number": 10, "body": "Refs #7", "headRefOid": self.head}),
        )
        self.d = SimpleNamespace(store=self.store, github=self.github)
        context = patch.object(development_delivery, "delivery_context", return_value="c" * 64)
        context.start()
        self.addCleanup(context.stop)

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
        self.store.get_poll_watermark.side_effect = lambda _, key: (
            {"state": "paused"} if key.startswith("issue_control:") else {"fingerprint": "c" * 64}
        )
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


    async def test_changed_git_delivery_settings_are_rejected(self) -> None:
        self.store.get_poll_watermark.side_effect = lambda _, key: (
            {"fingerprint": "different"} if key == "development_git_context" else None
        )
        with patch.object(development_delivery, "push_managed_development_head") as push:
            with self.assertRaisesRegex(RuntimeError, "settings have changed"):
                await development_delivery.deliver_pr(self.d, self.proj, 7, self.path, self.head)
        push.assert_not_called()

    async def test_cancel_during_delivery_is_cancelled_not_retryable(self) -> None:
        self.d._enqueue_tg_alert = Mock()

        async def cancel(*args):
            self.store.get_poll_watermark.side_effect = lambda _, key: {"state": "paused"}
            raise RuntimeError("delivery interrupted")

        with patch.object(development_delivery, "deliver_pr", side_effect=cancel):
            self.assertEqual(await development_delivery.finish_delivery(
                self.d, self.proj, "task", 7, self.path, self.head, None, None, None,
            ), {"ok": False, "cancelled": True})
        self.store.complete_task.assert_called_once_with("task", TaskStatus.CANCELLED)
        self.d._enqueue_tg_alert.assert_not_called()

    def test_verified_push_against_advanced_base_and_safe_retries(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            repo = root / "repo"
            bare = root / "remote.git"
            worktrees = root / "worktrees"
            repo.mkdir()

            def git(path: Path, *args: str) -> str:
                return subprocess.run(["git", "-C", str(path), *args], check=True,
                                      capture_output=True, text=True).stdout.strip()

            git(repo, "init", "-b", "main")
            git(repo, "config", "user.name", "Tester")
            git(repo, "config", "user.email", "tester@example.invalid")
            git(repo, "commit", "--allow-empty", "-m", "initial")
            git(root, "init", "--bare", str(bare))
            git(repo, "push", str(bare), "main")
            git(repo, "remote", "add", "origin", "https://github.com/owner/plugin.git")
            branch = "rolehub/issue-7"
            wt = git_worktree.create_worktree(repo, worktrees, branch, base_ref="main")
            (wt / "readme.txt").write_text("change", encoding="utf-8")
            git(wt, "add", "readme.txt")
            git(wt, "commit", "-m", "docs: change")
            head = git(wt, "rev-parse", "HEAD")
            other = root / "other"
            git(root, "clone", "--branch", "main", str(bare), str(other))
            git(other, "-c", "user.name=Tester", "-c", "user.email=tester@example.invalid",
                "commit", "--allow-empty", "-m", "advanced base")
            git(other, "push", "origin", "main")
            real_git = git_worktree._run_git

            def redirect(path, args, **kwargs):
                if args[0] in {"ls-remote", "fetch", "push"}:
                    args = [str(bare) if arg == "origin" else arg for arg in args]
                return real_git(path, args, **kwargs)

            with patch.object(git_worktree, "_run_git", side_effect=redirect):
                args = (repo, wt, worktrees, "owner/plugin", "main", branch, head,
                        lambda path: path == str(wt.resolve()))
                self.assertEqual(git_worktree.push_managed_development_head(*args), head)
                self.assertEqual(git_worktree.push_managed_development_head(*args), head)
                self.assertEqual(git(bare, "rev-parse", f"refs/heads/{branch}"), head)
                (wt / "readme.txt").write_text("dirty", encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    git_worktree.push_managed_development_head(*args)
                git(wt, "add", "readme.txt")
                git(wt, "commit", "-m", "Fixes:#7")
                new_head = git(wt, "rev-parse", "HEAD")
                with self.assertRaisesRegex(RuntimeError, "automatic issue-closing"):
                    git_worktree.push_managed_development_head(*args[:6], new_head, args[-1])
                self.assertEqual(git(bare, "rev-parse", f"refs/heads/{branch}"), head)


    def test_effective_hook_contents_permissions_and_new_entries_are_fingerprinted(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)

            def git(*args: str) -> None:
                subprocess.run(["git", "-C", temp, *args], check=True, capture_output=True)

            git("init", "-b", "main")
            hook_dir = repo / "custom-hooks"
            hook_dir.mkdir()
            git("config", "core.hooksPath", "custom-hooks")
            hook = hook_dir / "pre-push"
            hook.write_text("# fixture\n", encoding="utf-8")
            original = delivery_context(repo)
            git("config", "branch.other.description", "unrelated")
            self.assertEqual(delivery_context(repo), original)
            hook.chmod(0o755)
            chmod_digest = delivery_context(repo)
            self.assertNotEqual(chmod_digest, original)
            (hook_dir / "reference-transaction").write_text("# fixture\n", encoding="utf-8")
            self.assertNotEqual(delivery_context(repo), chmod_digest)
            git("config", "core.hooksPath", "")
            with self.assertRaisesRegex(RuntimeError, "empty Git hooks path"):
                delivery_context(repo)


    async def test_project_baseline_is_shared_and_missing_baseline_refuses_delivery(self) -> None:
        self.store.get_poll_watermark.side_effect = lambda *_: None
        with patch.object(development_delivery, "push_managed_development_head") as push:
            with self.assertRaises(RuntimeError):
                await development_delivery.deliver_pr(self.d, self.proj, 7, self.path, self.head)
        push.assert_not_called()
        await development_delivery.prepare_context(self.d, self.proj, 7)
        self.store.set_poll_watermark.assert_called_once_with(
            "plugin", "development_git_context", {"fingerprint": "c" * 64},
        )
        self.store.get_poll_watermark.side_effect = lambda *_: {"fingerprint": "different"}
        with self.assertRaises(RuntimeError):
            await development_delivery.prepare_context(self.d, self.proj, 8)
