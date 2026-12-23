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
    async def test_all_issue_cards_share_controls_but_other_issues_are_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = RoleHubStore(Path(temp) / "state.db")
            self.addCleanup(store.close)
            proj = ProjectConfig("plugin", -100, "owner/plugin", temp, temp, release_flow=True)
            d = SimpleNamespace(store=store, _issue_stop_events={}, _background_tasks=set(),
                                _answer_cb_safe=AsyncMock(), execute_task=AsyncMock())
            for issue, message in ((1, 10), (1, 11), (2, 12)):
                buttons = issue_control.control_buttons(d, proj, issue, 7)
                event = store.enqueue_outbox("telegram", "send_message", {
                    "chat_id": -100, "project_id": "plugin", "thread_id": 7,
                    "reply_markup": {"inline_keyboard": [buttons]},
                })
                store.mark_outbox_sent(event, message_id=message)
            await issue_control.handle_issue_control(d, proj, 11, "cb", 1, "issue_pause", {"issue_id": 1})
            edits = [e["payload"] for e in store.fetch_due_outbox() if e["action"] == "edit_reply_markup"]
            self.assertEqual({e["message_id"] for e in edits}, {10, 11})
            for e in edits:
                rows = e["reply_markup"]["inline_keyboard"]
                self.assertEqual(len(rows[0]), 1)
                self.assertIn("已暂停", rows[0][0]["text"])
                self.assertTrue(any("恢复" in b["text"] for row in rows for b in row))
            # An older edit must never overwrite a later cancellation, even if Telegram retries it.
            store.enqueue_issue_cancellation("plugin", proj.repo, 1)
            issue_control.sync_controls(d, proj, 1, None, [], "已取消")
            d.projects = {"plugin": proj}
            d.telegram = SimpleNamespace(aedit_message_reply_markup=AsyncMock())
            d.github = SimpleNamespace(aclose_issue=AsyncMock(), aadd_labels=AsyncMock())
            d.intake = SimpleNamespace(close_issue_topic_if_any=AsyncMock())
            from role_hub.orchestrator.dispatcher import RoleHubDispatcher
            await RoleHubDispatcher.flush_outbox_once(d)
            await RoleHubDispatcher.flush_outbox_once(d)
            calls = d.telegram.aedit_message_reply_markup.await_args_list
            self.assertEqual({call.args[1] for call in calls}, {10, 11})
            self.assertTrue(all(call.args[2]["inline_keyboard"][0][0]["text"] == "已取消" for call in calls))

    async def test_pending_card_uses_current_state_at_delivery(self) -> None:
        from role_hub.orchestrator.tg_message_delivery import flush_message

        with tempfile.TemporaryDirectory() as temp:
            store = RoleHubStore(Path(temp) / "state.db")
            self.addCleanup(store.close)
            proj = ProjectConfig("plugin", -100, "owner/plugin", temp, temp, release_flow=True)
            d = SimpleNamespace(store=store, projects={"plugin": proj},
                                telegram=SimpleNamespace(asend_message=AsyncMock(return_value={"message_id": 20})))
            buttons = issue_control.control_buttons(d, proj, 1, 7)
            link = {"text": "查看 PR", "url": "https://github.com/owner/plugin/pull/2"}
            payload = {"chat_id": -100, "text": "review", "reply_markup": {"inline_keyboard": [buttons, [link]]}}
            event = store.enqueue_outbox("telegram", "send_message", payload)
            store.enqueue_issue_cancellation("plugin", proj.repo, 1)
            await flush_message(d, event, payload)
            rows = d.telegram.asend_message.await_args.kwargs["reply_markup"]["inline_keyboard"]
            self.assertEqual(rows, [[{"text": "已取消", "callback_data": "done"}], [link]])
            issue_control.sync_controls(d, proj, 1, None, [], "已取消")
            edit = [e["payload"] for e in store.fetch_due_outbox() if e["action"] == "edit_reply_markup"][-1]
            self.assertEqual(edit["message_id"], 20)
            self.assertEqual(edit["reply_markup"]["inline_keyboard"], rows)

    async def test_fresh_handoff_after_resume_retains_role_specific_action(self) -> None:
        from role_hub.orchestrator.tg_message_delivery import flush_message

        with tempfile.TemporaryDirectory() as temp:
            store = RoleHubStore(Path(temp) / "state.db")
            self.addCleanup(store.close)
            proj = ProjectConfig("plugin", -100, "owner/plugin", temp, temp, release_flow=True)
            d = SimpleNamespace(store=store, projects={"plugin": proj},
                                telegram=SimpleNamespace(asend_message=AsyncMock(return_value={"message_id": 22})))
            issue_control.sync_controls(d, proj, 1, None, issue_control.control_buttons(d, proj, 1, 7), "已恢复")
            for running in (False, True):
                with self.subTest(running=running):
                    if running:
                        store.create_task(project_id="plugin", issue_id=1, from_role="owner", to_role="dev-hotfix",
                                          mode="tg", payload={"text": "development"})
                    aid = store.create_callback_action(-100, "plugin", "trigger_role",
                                                       {"issue_id": 1, "role_id": "architect"})
                    button = {"text": "启动架构", "callback_data": f"act:{aid}"}
                    event = store.enqueue_outbox("telegram", "send_message", {
                        "chat_id": -100, "text": "review", "reply_markup": {"inline_keyboard": [[button]]},
                    })
                    payload = next(e["payload"] for e in store.fetch_due_outbox() if e["event_id"] == event)
                    await flush_message(d, event, payload)
                    rows = d.telegram.asend_message.await_args.kwargs["reply_markup"]["inline_keyboard"]
                    self.assertEqual(rows, [[{"text": "已恢复", "callback_data": "done"}], [button]])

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

    async def test_expired_cancel_renews_confirmation_without_cancelling(self) -> None:
        from dataclasses import replace

        from role_hub.orchestrator.tg_callbacks import handle_callback_query

        with tempfile.TemporaryDirectory() as temp:
            store = RoleHubStore(Path(temp) / "state.db")
            self.addCleanup(store.close)
            proj = replace(ProjectConfig("plugin", -100, "owner/plugin", temp, temp, release_flow=True),
                           owner_tg_ids=frozenset({1, 2}))
            d = SimpleNamespace(store=store, bot_id="bot", projects={"plugin": proj},
                                _issue_stop_events={}, _answer_cb_safe=AsyncMock(), _audit=Mock())
            for action, payload in (("issue_cancel_confirm", {"issue_id": 1, "requested_by": 1}),
                                    ("issue_cancel_request", {"issue_id": 1})):
                aid = store.create_callback_action(-100, "plugin", action, payload, ttl_sec=1, now_ts=1)
                parsed = {"chat_id": -100, "message_id": 5, "callback_id": "cb", "from_id": 1,
                          "data": f"act:{aid}", "from_is_bot": False, "update_id": 1}
                if action == "issue_cancel_confirm":
                    denied = await handle_callback_query(d, {**parsed, "from_id": 2}, [proj])
                    self.assertFalse(denied["ok"])
                    self.assertFalse(store.fetch_due_outbox())
                result = await handle_callback_query(d, parsed, [proj])
                self.assertTrue(result["ok"])
                self.assertFalse(store.has_issue_closure("plugin", 1))
                events = store.fetch_due_outbox()
                button = events[-1]["payload"]["reply_markup"]["inline_keyboard"][0][0]
                self.assertIn("已刷新", button["text"])
                self.assertIn("确认取消", button["text"])
                renewed = store.consume_callback_action(button["callback_data"][4:], -100, 1,
                                                        allowed_project_ids={"plugin"})
                self.assertTrue(renewed["ok"])
                self.assertEqual(renewed["action_type"], "issue_cancel_confirm")
                self.assertEqual(renewed["payload"]["requested_by"], 1)

    async def test_github_cancellation_close_reason_and_release_reason(self) -> None:
        from role_hub.adapters.github import GitHubAdapter
        from role_hub.orchestrator.dispatcher import RoleHubDispatcher

        with tempfile.TemporaryDirectory() as temp:
            store = RoleHubStore(Path(temp) / "state.db")
            self.addCleanup(store.close)
            runner = Mock(side_effect=lambda argv, timeout: subprocess.CompletedProcess(argv, 0, "", ""))
            github = GitHubAdapter(runner=runner)
            d = SimpleNamespace(store=store, github=github, projects={},
                                intake=SimpleNamespace(close_issue_topic_if_any=AsyncMock()))
            store.enqueue_issue_cancellation("plugin", "owner/plugin", 1)
            store.enqueue_release_closure("plugin", "owner/plugin", 2, "released")
            await RoleHubDispatcher.flush_outbox_once(d)
            close_calls = [call.args[0] for call in runner.call_args_list if call.args[0][1:3] == ["issue", "close"]]
            self.assertEqual(len(close_calls), 2)
            self.assertIn("not planned", close_calls[0])
            self.assertNotIn("not planned", close_calls[1])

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

    async def test_cancel_timeout_keeps_retry_available(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp:
            store = RoleHubStore(Path(temp) / "state.db")
            self.addCleanup(store.close)
            proj = ProjectConfig("plugin", -100, "owner/plugin", temp, temp, release_flow=True)
            d = SimpleNamespace(store=store, _issue_stop_events={}, _answer_cb_safe=AsyncMock())
            with patch.object(issue_control, "cleanup_issue_worktrees", AsyncMock(
                side_effect=subprocess.TimeoutExpired("git", 10),
            )):
                result = await issue_control.handle_issue_control(
                    d, proj, 1, "cb", 1, "issue_cancel_confirm", {"issue_id": 1, "requested_by": 1},
                )
            self.assertFalse(result["ok"])
            self.assertEqual(issue_control.control_state(d, proj, 1)["state"], "cleanup_failed")
            self.assertFalse(store.has_issue_closure("plugin", 1))

    async def test_resume_while_running_issues_fresh_button(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            store = RoleHubStore(Path(temp) / "state.db")
            self.addCleanup(store.close)
            proj = ProjectConfig("plugin", -100, "owner/plugin", temp, temp, release_flow=True)
            d = SimpleNamespace(store=store, _answer_cb_safe=AsyncMock())
            set_state = issue_control.set_control_state
            set_state(d, proj, 1, {"state": "paused"})
            store.create_task(project_id="plugin", issue_id=1, from_role="owner", to_role="architect",
                              mode="tg", payload={"text": "fixture"})
            result = await issue_control.handle_issue_control(d, proj, 1, "cb", 1, "issue_resume", {"issue_id": 1})
            self.assertFalse(result["ok"])
            events = store.fetch_due_outbox()
            self.assertTrue(any(e["action"] == "edit_reply_markup" for e in events))

    async def test_plan_mode_remains_readonly(self) -> None:
        from role_hub.orchestrator.dispatcher import RoleHubDispatcher

        with tempfile.TemporaryDirectory() as temp:
            store = RoleHubStore(Path(temp) / "state.db")
            self.addCleanup(store.close)
            proj = ProjectConfig("plugin", -100, "owner/plugin", temp, temp, release_flow=True)
            d = SimpleNamespace(store=store, _issue_stop_events={}, _get_task_event=Mock(return_value=asyncio.Event()),
                                _execute_task=AsyncMock(return_value={"ok": True}))
            await RoleHubDispatcher.execute_task(d, proj, "task", "dev-hotfix", 1, "read-only review", mode="plan")
            self.assertEqual(d._execute_task.call_args.kwargs["mode"], "plan")

    async def test_reconfirmed_cleanup_refreshes_live_head_and_never_reuses_stale_proof(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as temp:
            store = RoleHubStore(Path(temp) / "state.db")
            self.addCleanup(store.close)
            proj = ProjectConfig("plugin", -100, "owner/plugin", temp, temp, release_flow=True)
            path = Path(temp) / "worktree"
            path.mkdir()
            store.register_worktree("plugin", 1, "dev-hotfix", str(path), "rolehub/issue-1")
            store.set_poll_watermark("plugin", "worktree_cleanup:1", {str(path): "a" * 40})
            d = SimpleNamespace(store=store, github=SimpleNamespace(aclose_registered_branch_prs=AsyncMock()))
            with (patch.object(issue_control, "managed_worktree_head", return_value="b" * 40),
                  patch.object(issue_control, "inspect_git_repo_identity",
                               return_value=({"origin_slug": "owner/plugin"}, None)),
                  patch.object(issue_control, "remote_issue_branch_head", return_value=""),
                  patch.object(issue_control, "remove_managed_worktree", return_value=(True, "")) as cleanup):
                self.assertTrue(await issue_control.cleanup_issue_worktrees(d, proj, 1, discard=True))
                self.assertEqual(cleanup.call_args.kwargs["expected_head"], "b" * 40)
            self.assertFalse(store.list_active_worktrees("plugin", 1))

    async def test_retryable_role_failure_keeps_idempotency_retryable(self) -> None:
        from role_hub.core.models import IdemState
        from role_hub.orchestrator.dispatcher import RoleHubDispatcher

        with tempfile.TemporaryDirectory() as temp:
            store = RoleHubStore(Path(temp) / "state.db")
            self.addCleanup(store.close)
            proj = ProjectConfig("plugin", -100, "owner/plugin", temp, temp, release_flow=True)
            tid = store.create_task(project_id="plugin", issue_id=1, from_role="owner", to_role="architect",
                                    mode="tg", payload={"text": "fixture"})
            store.claim_idempotency_key("retry-test", "payload-hash")
            async def execute(*args, **kwargs):
                store.complete_task(tid, TaskStatus.BLOCKED)
                store.complete_idempotency_key("retry-test", IdemState.FAILED_RETRYABLE)
                return {"ok": False}
            d = SimpleNamespace(store=store, _issue_stop_events={}, _get_task_event=Mock(return_value=asyncio.Event()),
                                _execute_task=execute)
            await RoleHubDispatcher.execute_task(d, proj, tid, "architect", 1, "fixture", idem_key="retry-test")
            self.assertEqual(store.claim_idempotency_key("retry-test", "payload-hash")["action"], "PROCEED")

    def test_remote_branch_cleanup_requires_original_lease(self) -> None:
        from role_hub.adapters.git_worktree import discard_remote_issue_branch, remote_issue_branch_head

        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / "repo"
            remote = Path(temp) / "origin.git"
            repo.mkdir()
            remote.mkdir()
            def git(path: Path, *args: str) -> str:
                return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True,
                                      check=True).stdout.strip()
            git(repo, "init", "-b", "main")
            git(remote, "init", "--bare")
            git(repo, "-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
                "commit", "--allow-empty", "-m", "init")
            git(repo, "remote", "add", "origin", str(remote))
            branch = "rolehub/issue-4"
            git(repo, "branch", branch)
            git(repo, "push", "origin", branch)
            old = git(repo, "rev-parse", "HEAD")
            self.assertEqual(remote_issue_branch_head(repo, branch, old), old)
            git(repo, "switch", branch)
            git(repo, "-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
                "commit", "--allow-empty", "-m", "new")
            new = git(repo, "rev-parse", "HEAD")
            git(repo, "push", "origin", branch)
            self.assertFalse(discard_remote_issue_branch(repo, branch, new, old))
            self.assertEqual(remote_issue_branch_head(repo, branch, new), new)
            self.assertTrue(discard_remote_issue_branch(repo, branch, new, new))
            self.assertEqual(remote_issue_branch_head(repo, branch, new), "")
            self.assertEqual(git(repo, "rev-parse", "main"), old)
