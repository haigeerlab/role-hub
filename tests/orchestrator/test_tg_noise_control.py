"""L3 tests for TG noise control, shared announce/ops topics, CLI repos, and zero-token probes."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from role_hub.adapters.agy_runner import AgyRunner
from role_hub.adapters.github import GitHubAdapter
from role_hub.adapters.store import RoleHubStore
from role_hub.adapters.telegram import TelegramAdapter
from role_hub.core.models import ErrorCode
from role_hub.core.pr_approvals import ApprovalActionKind, ApprovalRuleConfig, PrApprovalPolicy
from role_hub.orchestrator.dispatcher import ProjectConfig, RoleHubDispatcher, load_projects_config
from role_hub.orchestrator.regression import RegressionCoordinator
from role_hub.orchestrator.scheduler import RoleHubScheduler


class _ToggleAgy(AgyRunner):
    def __init__(self) -> None:
        super().__init__(agy_bin="agy")
        self.health: dict[str, Any] = {"ok": True, "error_code": None}

    async def acheck_health(self, *, timeout_sec: float = 15.0) -> dict[str, Any]:
        return dict(self.health)


class TestTgNoiseControl(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = RoleHubStore(self.root / "state.db")
        self.tg_calls: list[tuple[str, dict[str, Any]]] = []
        self.gh_calls: list[list[str]] = []
        self.fail_edit_not_found = False

        self.releases: list[dict[str, Any]] = []
        self.release_details: dict[str, dict[str, Any]] = {}
        self.issues: list[dict[str, Any]] = []
        self.issue_details: dict[int, dict[str, Any]] = {}
        self.open_prs: list[dict[str, Any]] = []

        def fake_post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
            method = url.rsplit("/", 1)[-1]
            self.tg_calls.append((method, payload))
            if method == "editMessageText" and self.fail_edit_not_found:
                return {"ok": False, "description": "Bad Request: message to edit not found"}
            return {"ok": True, "result": {"message_id": len(self.tg_calls)}}

        def fake_gh(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            self.gh_calls.append(argv)
            if argv[1:3] == ["release", "list"]:
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.releases), stderr="")
            if argv[1:3] == ["release", "view"]:
                tag = argv[3]
                if tag not in self.release_details:
                    return subprocess.CompletedProcess(argv, 1, stdout="", stderr="transient failure")
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.release_details[tag]), stderr="")
            if argv[1:3] == ["issue", "list"]:
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.issues), stderr="")
            if argv[1:3] == ["issue", "view"]:
                num = int(argv[3])
                if num not in self.issue_details:
                    return subprocess.CompletedProcess(argv, 1, stdout="", stderr="not found")
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.issue_details[num]), stderr="")
            if argv[1:3] == ["pr", "list"]:
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.open_prs), stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

        self.proj_a = ProjectConfig(
            project_id="role-hub",
            tg_chat_id=-100888,
            repo="haigeerlab/role-hub",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt-a"),
            deploy_workflow="",
            default_thread_id=10,
            announce_thread_id=1,
            ops_thread_id=99,
            owner_tg_ids=frozenset({1}),
        )
        self.proj_b = ProjectConfig(
            project_id="arch-harness",
            tg_chat_id=-100888,
            repo="haigeerlab/arch-harness",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt-b"),
            deploy_workflow="",
            default_thread_id=20,
            announce_thread_id=1,
            ops_thread_id=99,
            owner_tg_ids=frozenset({1}),
        )
        self.proj_c = ProjectConfig(
            project_id="autopilot-hub",
            tg_chat_id=-100888,
            repo="haigeerlab/autopilot-hub",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt-c"),
            deploy_workflow="",
            default_thread_id=30,
            announce_thread_id=1,
            ops_thread_id=99,
            owner_tg_ids=frozenset({1}),
            pr_approvals=PrApprovalPolicy(
                enabled=True,
                allowed_base_refs=frozenset({"main"}),
                rules=(ApprovalRuleConfig(rule_id="t4_guard_pending", actions=(ApprovalActionKind.APPROVE_T4,)),),
            ),
        )
        self.agy = _ToggleAgy()
        self.regression = RegressionCoordinator(self.store, debounce_sec=0.01)
        self.dispatcher = RoleHubDispatcher(
            store=self.store,
            projects={
                "role-hub": self.proj_a,
                "arch-harness": self.proj_b,
                "autopilot-hub": self.proj_c,
            },
            telegram=TelegramAdapter("fake-tok", http_post=fake_post),
            github=GitHubAdapter(runner=fake_gh),
            agy_runner=self.agy,
            roles_dir=self.root / "roles",
            sandbox_root=self.root / "sandbox",
            schema_path=self.root / "schema.json",
            regression=self.regression,
        )
        self.sched = RoleHubScheduler(self.dispatcher, self.regression)

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_shared_announce_and_ops_threads_allowed_and_cli_deploy_workflow(self) -> None:
        cfg = self.root / "projects.yaml"
        cfg.write_text(
            "schemaVersion: 1\n"
            "projects:\n"
            "  - project_id: a\n    tg_chat_id: -1001\n    repo: o/a\n"
            f"    local_path: {self.root}\n    worktree_root: {self.root}/wta\n"
            "    deploy_workflow: null\n"
            "    default_thread_id: 10\n    announce_thread_id: 1\n    ops_thread_id: 99\n"
            "  - project_id: b\n    tg_chat_id: -1001\n    repo: o/b\n"
            f"    local_path: {self.root}\n    worktree_root: {self.root}/wtb\n"
            "    deploy_workflow: ''\n"
            "    default_thread_id: 20\n    announce_thread_id: 1\n    ops_thread_id: 99\n",
            encoding="utf-8",
        )
        loaded = load_projects_config(cfg)
        self.assertEqual(loaded["a"].deploy_workflow, "")
        self.assertEqual(loaded["b"].deploy_workflow, "")
        self.assertEqual(loaded["a"].announce_thread_id, 1)
        self.assertEqual(loaded["b"].ops_thread_id, 99)

    async def test_p2_in_place_status_card_create_skip_edit_and_recreate(self) -> None:
        # First send creates quiet status card
        e1 = self.dispatcher.enqueue_issue_status_card(
            self.proj_a, 12, title="Noise funnel", stage="stage:in-dev", signoffs={"arch": "PENDING"}, open_items=2
        )
        self.assertGreater(e1, 0)
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.tg_calls[0][0], "sendMessage")
        self.assertTrue(self.tg_calls[0][1].get("disable_notification"))
        self.assertEqual(self.tg_calls[0][1]["message_thread_id"], 10)

        # Identical content skips enqueue completely (0 extra TG calls)
        e_dup = self.dispatcher.enqueue_issue_status_card(
            self.proj_a, 12, title="Noise funnel", stage="stage:in-dev", signoffs={"arch": "PENDING"}, open_items=2
        )
        self.assertEqual(e_dup, 0)

        # Updated content edits existing message in place
        e2 = self.dispatcher.enqueue_issue_status_card(
            self.proj_a, 12, title="Noise funnel", stage="stage:in-staging", signoffs={"arch": "PASS"}, open_items=0
        )
        self.assertGreater(e2, 0)
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.tg_calls[1][0], "editMessageText")
        self.assertEqual(self.tg_calls[1][1]["message_id"], 1)

        # Deleted remote message falls back to recreating a quiet message
        self.fail_edit_not_found = True
        e3 = self.dispatcher.enqueue_issue_status_card(
            self.proj_a, 12, title="Noise funnel", stage="stage:ready", signoffs={"arch": "PASS"}, open_items=0
        )
        self.assertGreater(e3, 0)
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.tg_calls[2][0], "editMessageText")
        self.assertEqual(self.tg_calls[3][0], "sendMessage")
        self.assertTrue(self.tg_calls[3][1].get("disable_notification"))
        stored = self.store.get_tg_status_card("role-hub", 12)
        assert stored is not None
        self.assertEqual(stored["message_id"], 4)

    async def test_health_probe_dedup_cooldown_and_recovery(self) -> None:
        self.agy.health = {"ok": False, "error_code": ErrorCode.ERR_AGY_OFFLINE.value}
        await self.sched.tick_health_probe(now_ts=1000, cooldown_sec=1800)
        await self.dispatcher.flush_outbox_once()
        # 3 projects share chat -100888 -> strictly 1 urgent alert in ops_thread_id=99
        self.assertEqual(len(self.tg_calls), 1)
        self.assertEqual(self.tg_calls[0][1]["message_thread_id"], 99)
        self.assertNotIn("disable_notification", self.tg_calls[0][1])

        # Within cooldown -> 0 new messages
        await self.sched.tick_health_probe(now_ts=1200, cooldown_sec=1800)
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(len(self.tg_calls), 1)

        # Recovery -> 1 quiet card in ops_thread_id=99
        self.agy.health = {"ok": True, "error_code": None}
        await self.sched.tick_health_probe(now_ts=1300, cooldown_sec=1800)
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(len(self.tg_calls), 2)
        self.assertTrue(self.tg_calls[1][1].get("disable_notification"))
        self.assertIn("恢复", str(self.tg_calls[1][1]["text"]))

    async def test_cli_repo_skips_deploy_poll_and_empty_daily_patrol(self) -> None:
        res = await self.sched.tick_deploy_poll(self.proj_a)
        self.assertIsNone(res)
        self.assertEqual(self.gh_calls, [])

        self.issues = []
        self.assertFalse(await self.sched.tick_daily_patrol(self.proj_a, today_str="2026-12-22"))
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.tg_calls, [])

    async def test_release_poll_silent_seed_and_announce_card(self) -> None:
        self.releases = [{"tagName": "v0.3.0", "name": "Old", "isDraft": False, "url": "https://ex/v0.3.0"}]
        self.assertEqual(await self.sched.tick_release_poll(self.proj_b), [])
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.tg_calls, [])

        self.releases = [
            {"tagName": "v0.4.1", "name": "Fix", "isDraft": False, "url": "https://ex/v0.4.1"},
            {"tagName": "v0.5.0-draft", "name": "Draft", "isDraft": True, "url": "https://ex/draft"},
            {"tagName": "v0.3.0", "name": "Old", "isDraft": False, "url": "https://ex/v0.3.0"},
        ]
        self.release_details["v0.4.1"] = {
            "tagName": "v0.4.1",
            "name": "Fix",
            "body": "Resolved #18 and #99",
            "url": "https://ex/v0.4.1",
        }
        self.issue_details[18] = {"number": 18, "title": "Init deadlock"}
        announced = await self.sched.tick_release_poll(self.proj_b)
        self.assertEqual(announced, ["v0.4.1"])
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(len(self.tg_calls), 1)
        payload = self.tg_calls[0][1]
        self.assertEqual(payload["message_thread_id"], 1)
        self.assertTrue(payload.get("disable_notification"))
        self.assertIn("【arch-harness · 发版】v0.4.1", str(payload["text"]))
        self.assertIn("#18 Init deadlock", str(payload["text"]))
        self.assertIn("#99", str(payload["text"]))

    async def test_release_poll_partial_failure_does_not_respam(self) -> None:
        self.releases = [{"tagName": "v0.1.0", "name": "Base", "isDraft": False, "url": "https://ex/v0.1.0"}]
        self.assertEqual(await self.sched.tick_release_poll(self.proj_b), [])

        self.releases = [
            {"tagName": "v0.2.0", "name": "Good", "isDraft": False, "url": "https://ex/v0.2.0"},
            {"tagName": "v0.2.1", "name": "Flaky", "isDraft": False, "url": "https://ex/v0.2.1"},
            {"tagName": "v0.1.0", "name": "Base", "isDraft": False, "url": "https://ex/v0.1.0"},
        ]
        self.release_details["v0.2.0"] = {
            "tagName": "v0.2.0",
            "name": "Good",
            "body": "First release",
            "url": "https://ex/v0.2.0",
        }
        with self.assertRaises(RuntimeError):
            await self.sched.tick_release_poll(self.proj_b)
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(len(self.tg_calls), 1)
        self.assertIn("v0.2.0", str(self.tg_calls[0][1]["text"]))

        # Now v0.2.1 recovers: only v0.2.1 should be sent, v0.2.0 MUST NOT re-spam
        self.release_details["v0.2.1"] = {
            "tagName": "v0.2.1",
            "name": "Flaky",
            "body": "Second release",
            "url": "https://ex/v0.2.1",
        }
        announced = await self.sched.tick_release_poll(self.proj_b)
        self.assertEqual(announced, ["v0.2.1"])
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(len(self.tg_calls), 2)
        self.assertIn("v0.2.1", str(self.tg_calls[1][1]["text"]))

    async def test_new_issue_poll_seed_single_and_batch_coalesce(self) -> None:
        self.issues = [{"number": 5, "title": "Old", "labels": []}]
        self.assertEqual(await self.sched.tick_new_issue_poll(self.proj_a), [])
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.tg_calls, [])

        # Single new issue -> quiet card in project topic 10
        self.issues = [
            {"number": 6, "title": "New bug", "labels": [{"name": "bug"}], "author": {"login": "bob"}},
            {"number": 5, "title": "Old", "labels": []},
        ]
        fresh = await self.sched.tick_new_issue_poll(self.proj_a)
        self.assertEqual(fresh, [6])
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(len(self.tg_calls), 1)
        self.assertEqual(self.tg_calls[0][1]["message_thread_id"], 10)
        self.assertTrue(self.tg_calls[0][1].get("disable_notification"))
        self.assertIn("【role-hub · 新工单】#6 New bug", str(self.tg_calls[0][1]["text"]))

        # Burst of 5 new issues -> coalesced into 1 quiet batch card
        self.issues.extend({"number": n, "title": f"Burst {n}", "labels": []} for n in range(7, 12))
        burst = await self.sched.tick_new_issue_poll(self.proj_a)
        self.assertEqual(burst, [7, 8, 9, 10, 11])
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(len(self.tg_calls), 2)
        self.assertIn("新增 5 条工单", str(self.tg_calls[1][1]["text"]))

    async def test_gateway_creation_notice_suppresses_poll_without_hiding_external_issue(self) -> None:
        self.issues = [{"number": 5, "title": "Old", "labels": []}]
        self.assertEqual(await self.sched.tick_new_issue_poll(self.proj_a), [])
        payload = {"chat_id": self.proj_a.tg_chat_id, "text": "Created #7"}
        refs = ((self.proj_a.project_id, 7),)
        notice_id = self.store.enqueue_outbox("telegram", "send_message", payload, notice_refs=refs)
        self.assertEqual(notice_id, self.store.enqueue_outbox("telegram", "send_message", payload, notice_refs=refs))
        self.issues.extend([
            {"number": 6, "title": "External", "labels": []},
            {"number": 7, "title": "Gateway", "labels": []},
        ])
        self.assertEqual(await self.sched.tick_new_issue_poll(self.proj_a), [6])
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(len(self.tg_calls), 2)
        self.assertEqual(self.tg_calls[0][1]["text"], "Created #7")
        self.assertIn("External", self.tg_calls[1][1]["text"])
        self.assertEqual(self.store.get_poll_watermark(self.proj_a.project_id, "issue")["max_issue_id"], 7)
        self.assertEqual(await self.sched.tick_new_issue_poll(self.proj_a), [])

    async def test_t4_pr_poll_urgent_and_dedup(self) -> None:
        self.open_prs = [
            {
                "number": 172,
                "title": "Update t4-guard",
                "baseRefName": "main",
                "url": "https://ex/pr/172",
                "headRefOid": "a" * 40,
                "statusCheckRollup": [{
                    "context": "autopilot/t4-guard", "state": "PENDING",
                    "description": "请评论 /t4-approve main:aaaaaaaaaaaa 放行 [t4-approval-required]",
                }],
            },
            {
                "number": 173,
                "title": "Docs",
                "url": "https://ex/pr/173",
                "headRefOid": "b" * 40,
                "statusCheckRollup": [{"context": "autopilot/t4-guard", "state": "SUCCESS"}],
            },
        ]
        alerted = await self.sched.tick_pr_approval_poll(self.proj_c, now_ts=1000)
        self.assertEqual([a["pr_number"] for a in alerted], [172])
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(len(self.tg_calls), 1)
        payload = self.tg_calls[0][1]
        self.assertEqual(payload["message_thread_id"], 1)
        self.assertNotIn("disable_notification", payload)
        self.assertIn("【autopilot-hub · 待拍板】PR #172", str(payload["text"]))

        # Re-polling same SHA emits nothing
        self.assertEqual(await self.sched.tick_pr_approval_poll(self.proj_c, now_ts=1060), [])
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(len(self.tg_calls), 1)
