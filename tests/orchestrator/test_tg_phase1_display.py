"""L3 tests for Phase 1 TG HTML display, pinned dashboards, callbacks, handoffs, and reactions."""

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
from role_hub.orchestrator.dispatcher import ProjectConfig, RoleHubDispatcher
from role_hub.orchestrator.regression import RegressionCoordinator
from role_hub.orchestrator.scheduler import RoleHubScheduler


class _NoopAgy(AgyRunner):
    def __init__(self) -> None:
        super().__init__(agy_bin="agy")

    async def acheck_health(self, *, timeout_sec: float = 15.0) -> dict[str, Any]:
        return {"ok": True, "error_code": None}

    async def arun_role(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "conversation_id": "conv-1",
            "usage": {},
            "structured_output": {
                "schemaVersion": 1,
                "role": kwargs.get("role_id", "product"),
                "status": "PASS",
                "summary": "ok",
                "artifacts": [],
                "checklistItems": [],
                "signoffAction": "NONE",
                "needsOwner": False,
                "ownerReason": None,
                "headSha": None,
            },
        }


class TestTgPhase1Display(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "roles" / "product").mkdir(parents=True)
        (self.root / "roles" / "product" / "persona.md").write_text("product persona", encoding="utf-8")
        (self.root / "roles" / "product" / "contract.yaml").write_text("roleId: product\n", encoding="utf-8")
        (self.root / "schema.json").write_text("{}", encoding="utf-8")
        self.store = RoleHubStore(self.root / "state.db")
        self.tg_calls: list[tuple[str, dict[str, Any]]] = []
        self.gh_calls: list[list[str]] = []
        self.gh_comment_bodies: list[str] = []
        self.fail_edit_not_found = False

        self.releases: list[dict[str, Any]] = [{"tagName": "v0.1.0", "isDraft": False}]
        self.commits: list[dict[str, Any]] = [
            {
                "sha": "1234567890abcdef",
                "commit": {"message": "feat: initial cards\nbody", "committer": {"date": "2026-12-22T01:00:00Z"}},
            }
        ]
        self.issues: list[dict[str, Any]] = [
            {"number": 41, "title": "TG cards", "labels": [{"name": "stage:prep"}, {"name": "ui-change"}]}
        ]
        self.open_prs: list[dict[str, Any]] = [
            {
                "number": 175,
                "title": "Protect rule",
                "url": "https://example.invalid/pr/175",
                "headRefOid": "a" * 40,
                "baseRefName": "main",
                "statusCheckRollup": [{
                    "context": "autopilot/t4-guard", "state": "PENDING",
                    "description": "请评论 /t4-approve main:aaaaaaaaaaaa 放行 [t4-approval-required]",
                }],
            }
        ]

        def fake_post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
            method = url.rsplit("/", 1)[-1]
            self.tg_calls.append((method, payload))
            if method == "editMessageText" and self.fail_edit_not_found:
                return {"ok": False, "description": "Bad Request: message to edit not found"}
            if method in ("answerCallbackQuery", "setMessageReaction", "pinChatMessage"):
                return {"ok": True, "result": True}
            return {"ok": True, "result": {"message_id": len(self.tg_calls)}}

        def fake_gh(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            self.gh_calls.append(argv)
            if argv[1:3] == ["issue", "comment"]:
                self.gh_comment_bodies.append(Path(argv[argv.index("--body-file") + 1]).read_text())
            if argv[1:3] == ["release", "list"]:
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.releases), stderr="")
            if argv[1] == "api" and "commits" in argv[2]:
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.commits), stderr="")
            if argv[1:3] == ["issue", "list"]:
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.issues), stderr="")
            if argv[1:3] == ["pr", "list"]:
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.open_prs), stderr="")
            if argv[1:3] == ["pr", "view"]:
                num = int(argv[3])
                found = next((p for p in self.open_prs if int(p["number"]) == num), {"number": num, "state": "CLOSED"})
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(found), stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

        self.proj = ProjectConfig(
            project_id="role-hub",
            tg_chat_id=-100999,
            repo="haigeerlab/role-hub",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt"),
            deploy_workflow="",
            default_thread_id=10,
            announce_thread_id=1,
            ops_thread_id=99,
            owner_tg_ids=frozenset({100}),
            collaborator_tg_ids=frozenset({200}),
            description="TG multi-role gateway",
            project_board_url="https://example.invalid/project",
            tg_ui_mode="html",
            enable_pinned_dashboards=True,
            enable_reactions=True,
            pr_approvals=PrApprovalPolicy(
                enabled=True,
                allowed_base_refs=frozenset({"main"}),
                rules=(ApprovalRuleConfig(rule_id="t4_guard_pending", actions=(ApprovalActionKind.APPROVE_T4,)),),
            ),
        )
        self.regression = RegressionCoordinator(self.store, debounce_sec=0.01)
        self.dispatcher = RoleHubDispatcher(
            store=self.store,
            projects={"role-hub": self.proj},
            telegram=TelegramAdapter("fake-tok", http_post=fake_post),
            github=GitHubAdapter(runner=fake_gh),
            agy_runner=_NoopAgy(),
            roles_dir=self.root / "roles",
            sandbox_root=self.root / "sandbox",
            schema_path=self.root / "schema.json",
            regression=self.regression,
        )
        self.sched = RoleHubScheduler(self.dispatcher, self.regression)

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    async def test_pinned_dashboards_pin_dedup_throttle_and_recreate(self) -> None:
        e1 = await self.sched.tick_assets_dashboard(-100999, now_ts=1000)
        e2 = await self.sched.tick_active_dashboard(-100999, now_ts=1000)
        self.assertGreater(e1, 0)
        self.assertGreater(e2, 0)
        await self.dispatcher.flush_outbox_once()
        methods = [m for m, _ in self.tg_calls]
        self.assertEqual(methods, ["sendMessage", "pinChatMessage", "sendMessage", "pinChatMessage"])
        self.assertEqual(self.tg_calls[0][1]["parse_mode"], "HTML")
        self.assertTrue(self.tg_calls[0][1]["link_preview_options"]["is_disabled"])
        self.assertIn("1234567", self.tg_calls[0][1]["text"])
        self.assertIn("@设计师", self.tg_calls[2][1]["text"])

        # Same data at later timestamp -> skipped completely (0 new edits)
        self.assertEqual(await self.sched.tick_assets_dashboard(-100999, now_ts=2000), 0)
        self.assertEqual(await self.sched.tick_active_dashboard(-100999, now_ts=2000), 0)

        # Changed data within 60s throttle window -> skipped; after 60s -> edits in place
        self.releases = [{"tagName": "v0.2.0", "isDraft": False}]
        self.assertEqual(await self.sched.tick_assets_dashboard(-100999, now_ts=1020), 0)
        self.assertGreater(await self.sched.tick_assets_dashboard(-100999, now_ts=1070), 0)
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.tg_calls[-1][0], "editMessageText")

        # Deleted pinned message -> recreated and re-pinned cleanly
        self.releases = [{"tagName": "v0.3.0", "isDraft": False}]
        self.fail_edit_not_found = True
        self.assertGreater(await self.sched.tick_assets_dashboard(-100999, now_ts=1200), 0)
        await self.dispatcher.flush_outbox_once()
        tail = [m for m, _ in self.tg_calls[-3:]]
        self.assertEqual(tail, ["editMessageText", "sendMessage", "pinChatMessage"])

    async def test_callback_auth_t4_sha_binding_and_replay_guard(self) -> None:
        alerted = await self.sched.tick_pr_approval_poll(self.proj)
        self.assertEqual([a["pr_number"] for a in alerted], [175])
        await self.dispatcher.flush_outbox_once()
        send_payload = self.tg_calls[0][1]
        self.assertEqual(send_payload["parse_mode"], "HTML")
        self.assertIn("/t4-approve main:aaaaaaaaaaaa", send_payload["text"])
        cb_data = send_payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

        # Non-owner click -> ERR_AUTH_DENIED with alert toast and zero GitHub mutations
        denied = await self.dispatcher.handle_tg_update(
            {
                "update_id": 1,
                "callback_query": {
                    "id": "q1",
                    "from": {"id": 200, "is_bot": False},
                    "data": cb_data,
                    "message": {"message_id": 1, "chat": {"id": -100999}, "message_thread_id": 1},
                },
            }
        )
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error"]["code"], ErrorCode.ERR_AUTH_DENIED.value)
        self.assertTrue(self.tg_calls[-1][1]["show_alert"])

        # Owner click with matching SHA -> ACCEPTED immediately, background task enqueues /t4-approve comment
        ok_res = await self.dispatcher.handle_tg_update(
            {
                "update_id": 2,
                "callback_query": {
                    "id": "q2",
                    "from": {"id": 100, "is_bot": False},
                    "data": cb_data,
                    "message": {"message_id": 1, "chat": {"id": -100999}, "message_thread_id": 1},
                },
            }
        )
        self.assertTrue(ok_res["ok"])
        for t in list(self.dispatcher._background_tasks):
            await t
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.gh_comment_bodies, ["/t4-approve main:aaaaaaaaaaaa"])
        self.assertIn("已受理", self.tg_calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["text"])

        # Replay click -> rejected as already consumed
        replay = await self.dispatcher.handle_tg_update(
            {
                "update_id": 3,
                "callback_query": {
                    "id": "q3",
                    "from": {"id": 100, "is_bot": False},
                    "data": cb_data,
                    "message": {"message_id": 1, "chat": {"id": -100999}, "message_thread_id": 1},
                },
            }
        )
        self.assertFalse(replay["ok"])

        # Stale SHA click -> rejected asynchronously without commenting
        stale_aid = self.store.create_callback_action(
            -100999,
            "role-hub",
            "pr_approve_t4",
            {
                "pr_number": 175,
                "rule_id": "t4_guard_pending",
                "action": "approve_t4",
                "head_sha": "b" * 40,
                "base_ref": "main",
            },
        )
        gh_before = len(self.gh_calls)
        stale = await self.dispatcher.handle_tg_update(
            {
                "update_id": 4,
                "callback_query": {
                    "id": "q4",
                    "from": {"id": 100, "is_bot": False},
                    "data": f"act:{stale_aid}",
                    "message": {"message_id": 1, "chat": {"id": -100999}, "message_thread_id": 1},
                },
            }
        )
        self.assertTrue(stale["ok"])
        for t in list(self.dispatcher._background_tasks):
            await t
        await self.dispatcher.flush_outbox_once()
        self.assertFalse(any(argv[1:3] == ["issue", "comment"] for argv in self.gh_calls[gh_before:]))

    async def test_missing_t4_notice_waits_for_green_ci_and_never_offers_actions(self) -> None:
        ci = {"name": "ci", "status": "IN_PROGRESS"}
        self.open_prs[0]["statusCheckRollup"] = [ci]
        await self.sched.tick_pr_approval_poll(self.proj, now_ts=999)
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.tg_calls, [])
        ci.update(status="COMPLETED", conclusion="SUCCESS")
        for ts in (1000, 1001):
            await self.sched.tick_pr_approval_poll(self.proj, now_ts=ts)
            await self.dispatcher.flush_outbox_once()
        self.assertEqual(len(self.tg_calls), 1)
        msg = self.tg_calls[0][1]
        self.assertIn("T4 检查状态缺失", msg["text"])
        self.assertNotIn("/t4-approve", msg["text"])
        self.assertNotIn("callback_data", str(msg))

    async def test_t4_fault_and_strict_review_notify_without_approval_then_recover(self) -> None:
        guard = {"context": "autopilot/t4-guard", "state": "FAILURE", "description": "t4-guard [timeline-incomplete]"}
        self.open_prs[0]["statusCheckRollup"] = [guard]
        for ts, expected in ((1000, "检查失败"), (1002, "GitHub Review")):
            await self.sched.tick_pr_approval_poll(self.proj, now_ts=ts)
            await self.dispatcher.flush_outbox_once()
            msg = self.tg_calls[-1][1]
            self.assertIn(expected, msg["text"])
            self.assertNotIn("/t4-approve", msg["text"])
            self.assertNotIn("callback_data", str(msg))
            self.assertEqual(await self.sched.tick_pr_approval_poll(self.proj, now_ts=ts + 1), [])
            guard.update(state="PENDING", description="待白名单审批人 Approve [t4-approval-required]")
        guard.update(description="请评论 /t4-approve main:aaaaaaaaaaaa 放行 [t4-approval-required]")
        queued = await self.sched.tick_pr_approval_poll(self.proj, now_ts=1004)
        self.assertEqual([m["rule_id"] for m in queued], ["t4_guard_pending"])
        await self.dispatcher.flush_outbox_once()
        msg = self.tg_calls[-1][1]
        self.assertIn("批准 T4", str(msg))
        guard.update(state="FAILURE")
        btn = msg["reply_markup"]["inline_keyboard"][0][0]
        await self.dispatcher.handle_tg_update({
            "update_id": 14,
            "callback_query": {"id": "q_failed", "from": {"id": 100}, "data": btn["callback_data"],
                               "message": {"message_id": 1, "chat": {"id": -100999}}},
        })
        for task in list(self.dispatcher._background_tasks):
            await task
        await self.dispatcher.flush_outbox_once()
        self.assertFalse(self.gh_comment_bodies)
        self.assertEqual(await self.sched.tick_pr_approval_poll(self.proj, now_ts=1005), [])
        guard.update(state="PENDING")
        recovered = await self.sched.tick_pr_approval_poll(self.proj, now_ts=1006)
        self.assertEqual([m["rule_id"] for m in recovered], ["t4_guard_pending"])

    async def test_t4_stale_or_missing_base_requires_new_owner_confirmation(self) -> None:
        gh_before = len(self.gh_calls)
        for update_id, base in enumerate((None, "", "release/stable"), 10):
            with self.subTest(base=base):
                payload: dict[str, Any] = {
                    "pr_number": 175,
                    "rule_id": "t4_guard_pending",
                    "action": "approve_t4",
                    "head_sha": "a" * 40,
                }
                if base is not None:
                    payload["base_ref"] = base
                aid = self.store.create_callback_action(-100999, "role-hub", "pr_approve_t4", payload)
                await self.dispatcher.handle_tg_update({
                    "update_id": update_id,
                    "callback_query": {"id": f"qb{update_id}", "from": {"id": 100}, "data": f"act:{aid}",
                                       "message": {"message_id": 1, "chat": {"id": -100999}}},
                })
                for t in list(self.dispatcher._background_tasks):
                    await t
        pending_checks = self.open_prs[0]["statusCheckRollup"]
        self.open_prs[0]["statusCheckRollup"] = [{"context": "autopilot/t4-guard", "state": "SUCCESS"}]
        aid = self.store.create_callback_action(
            -100999,
            "role-hub",
            "pr_approve_t4",
            {
                "pr_number": 175,
                "rule_id": "t4_guard_pending",
                "action": "approve_t4",
                "head_sha": "a" * 40,
                "base_ref": "main",
            },
        )
        await self.dispatcher.handle_tg_update({
            "update_id": 13,
            "callback_query": {"id": "q_passed", "from": {"id": 100}, "data": f"act:{aid}",
                               "message": {"message_id": 1, "chat": {"id": -100999}}},
        })
        for t in list(self.dispatcher._background_tasks):
            await t
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.gh_comment_bodies, [])
        self.assertFalse(any(argv[1:3] == ["issue", "comment"] for argv in self.gh_calls[gh_before:]))
        self.open_prs[0]["statusCheckRollup"] = pending_checks
        alert1 = await self.sched.tick_pr_approval_poll(self.proj, now_ts=1000)
        self.assertEqual([a["pr_number"] for a in alert1], [175])
        self.assertEqual(await self.sched.tick_pr_approval_poll(self.proj, now_ts=1060), [])
        self.open_prs[0]["baseRefName"] = "release/stable"
        self.assertEqual(await self.sched.tick_pr_approval_poll(self.proj, now_ts=1110), [])
        pending_checks[0]["description"] = "请评论 /t4-approve release/stable:aaaaaaaaaaaa 放行 [t4-approval-required]"
        alert2 = await self.sched.tick_pr_approval_poll(self.proj, now_ts=1120)
        self.assertEqual([a["pr_number"] for a in alert2], [175])

    async def test_handoff_reminder_does_not_autostart_and_reactions_respect_silence(self) -> None:
        self.dispatcher.enqueue_handoff_reminder(
            self.proj, 41, "TG cards", from_role="designer", to_roles=["product"], note="please review"
        )
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.store.count_active_tasks(), 0)
        cb_data = self.tg_calls[0][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertIn("仅提醒未启动", self.tg_calls[0][1]["text"])

        # Plain chat without @ -> strictly 0 response, 0 reaction
        ig = await self.dispatcher.handle_tg_update(
            {
                "update_id": 10,
                "message": {
                    "message_id": 20,
                    "chat": {"id": -100999},
                    "from": {"id": 100, "is_bot": False},
                    "text": "just chatting",
                },
            }
        )
        self.assertEqual(ig["data"]["action"], "ignore")
        await self.dispatcher.flush_outbox_once()
        self.assertFalse(any(m == "setMessageReaction" for m, _ in self.tg_calls))

        # Owner command -> emits 👀 reaction
        await self.dispatcher.handle_tg_update(
            {
                "update_id": 11,
                "message": {
                    "message_id": 21,
                    "chat": {"id": -100999},
                    "from": {"id": 100, "is_bot": False},
                    "text": "/status",
                },
            }
        )
        await self.dispatcher.flush_outbox_once()
        self.assertTrue(any(m == "setMessageReaction" and p["reaction"][0]["emoji"] == "👀" for m, p in self.tg_calls))

        # Clicking handoff button starts exactly 1 task
        started = await self.dispatcher.handle_tg_update(
            {
                "update_id": 12,
                "callback_query": {
                    "id": "q_h",
                    "from": {"id": 100, "is_bot": False},
                    "data": cb_data,
                    "message": {"message_id": 1, "chat": {"id": -100999}, "message_thread_id": 1},
                },
            }
        )
        self.assertTrue(started["ok"])
        self.assertEqual(started["data"]["role"], "product")
        self.dispatcher.enqueue_issue_completed_card(
            self.proj, 41, "TG cards", summary="done", sub_issues=["role-hub#42"]
        )
        await self.dispatcher.flush_outbox_once()
        self.assertTrue(any("【需求已完成】" in str(p.get("text", "")) for m, p in self.tg_calls if m == "sendMessage"))
        # Drain background task cleanly before temp dir cleanup
        for t in list(self.dispatcher._background_tasks):
            await t

    async def test_plain_mode_fallback_and_toggle_pause_button(self) -> None:
        plain_proj = ProjectConfig(
            project_id="plain-repo",
            tg_chat_id=-100777,
            repo="haigeerlab/plain-repo",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt-p"),
            deploy_workflow="",
            owner_tg_ids=frozenset({100}),
            tg_ui_mode="plain",
            enable_pinned_dashboards=False,
            pr_approvals=PrApprovalPolicy(
                enabled=True,
                allowed_base_refs=frozenset({"main"}),
                rules=(ApprovalRuleConfig(rule_id="t4_guard_pending", actions=(ApprovalActionKind.APPROVE_T4,)),),
            ),
        )
        disp = RoleHubDispatcher(
            store=self.store,
            projects={"plain-repo": plain_proj},
            telegram=TelegramAdapter("fake-tok", http_post=self.dispatcher.telegram._http_post),
            github=self.dispatcher.github,
            agy_runner=_NoopAgy(),
            roles_dir=self.root / "roles",
            sandbox_root=self.root / "sandbox",
            schema_path=self.root / "schema.json",
            regression=self.regression,
        )
        sched = RoleHubScheduler(disp, self.regression)
        self.assertEqual(await sched.tick_assets_dashboard(-100777), 0)
        self.assertEqual(await sched.tick_active_dashboard(-100777), 0)
        await sched.tick_pr_approval_poll(plain_proj)
        await disp.flush_outbox_once()
        self.assertNotIn("parse_mode", self.tg_calls[-1][1])

        res = await disp.handle_tg_update(
            {
                "update_id": 20,
                "callback_query": {
                    "id": "qp",
                    "from": {"id": 100, "is_bot": False},
                    "data": "dash:toggle_pause",
                    "message": {"message_id": 1, "chat": {"id": -100777}},
                },
            }
        )
        self.assertTrue(res["ok"])
        self.assertTrue(disp.is_project_paused("plain-repo"))

    async def test_t4_missing_sha_fail_closed_and_cross_project_owner_cannot_burn_action(self) -> None:
        # 1) Empty head_sha in callback payload must fail closed (no /t4-approve comment)
        empty_sha_aid = self.store.create_callback_action(
            -100999,
            "role-hub",
            "pr_approve_t4",
            {
                "pr_number": 175,
                "rule_id": "t4_guard_pending",
                "action": "approve_t4",
                "head_sha": "",
                "base_ref": "main",
            },
        )
        gh_before = len(self.gh_calls)
        await self.dispatcher.handle_tg_update(
            {
                "update_id": 30,
                "callback_query": {
                    "id": "q_empty",
                    "from": {"id": 100, "is_bot": False},
                    "data": f"act:{empty_sha_aid}",
                    "message": {"message_id": 1, "chat": {"id": -100999}, "message_thread_id": 1},
                },
            }
        )
        for t in list(self.dispatcher._background_tasks):
            await t
        await self.dispatcher.flush_outbox_once()
        self.assertFalse(any(argv[1:3] == ["issue", "comment"] for argv in self.gh_calls[gh_before:]))

        # 2) Scheduler omits approve button when headRefOid is missing
        self.open_prs = [
            {
                "number": 176,
                "title": "No SHA PR",
                "url": "https://example.invalid/pr/176",
                "headRefOid": "",
                "baseRefName": "main",
                "statusCheckRollup": [{
                    "context": "autopilot/t4-guard", "state": "PENDING",
                    "description": "请评论 /t4-approve main:aaaaaaaaaaaa 放行 [t4-approval-required]",
                }],
            }
        ]
        alert_no_sha = await self.sched.tick_pr_approval_poll(self.proj, now_ts=1000)
        self.assertEqual(alert_no_sha, [])
        await self.dispatcher.flush_outbox_once()
        btns = self.tg_calls[-1][1]["reply_markup"]["inline_keyboard"][0]
        self.assertFalse(any("callback_data" in b for b in btns))
        self.open_prs[0]["headRefOid"] = "a" * 40
        self.open_prs[0]["baseRefName"] = ""
        alert_no_base = await self.sched.tick_pr_approval_poll(self.proj, now_ts=1060)
        self.assertEqual(alert_no_base, [])
        await self.dispatcher.flush_outbox_once()
        self.assertFalse(any("callback_data" in b for b in self.tg_calls[-1][1]["reply_markup"]["inline_keyboard"][0]))

        # 3) Cross-project owner in same chat CANNOT consume project A's one-shot button
        proj_b = ProjectConfig(
            project_id="other-proj",
            tg_chat_id=-100999,
            repo="haigeerlab/other-proj",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt-b"),
            deploy_workflow="",
            owner_tg_ids=frozenset({300}),
        )
        self.dispatcher.projects["other-proj"] = proj_b
        aid_a = self.store.create_callback_action(
            -100999, "role-hub", "trigger_role", {"issue_id": 41, "role_id": "product", "note": "go"}
        )
        denied = await self.dispatcher.handle_tg_update(
            {
                "update_id": 31,
                "callback_query": {
                    "id": "q_other",
                    "from": {"id": 300, "is_bot": False},
                    "data": f"act:{aid_a}",
                    "message": {"message_id": 1, "chat": {"id": -100999}},
                },
            }
        )
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error"]["code"], ErrorCode.ERR_AUTH_DENIED.value)
        # Original owner 100 can still consume the intact button!
        ok_a = await self.dispatcher.handle_tg_update(
            {
                "update_id": 32,
                "callback_query": {
                    "id": "q_owner_a",
                    "from": {"id": 100, "is_bot": False},
                    "data": f"act:{aid_a}",
                    "message": {"message_id": 1, "chat": {"id": -100999}},
                },
            }
        )
        self.assertTrue(ok_a["ok"])
        for t in list(self.dispatcher._background_tasks):
            await t

        # 4) Manual force=True refresh triggers edit -> not found -> recreate even with identical hash
        await self.sched.tick_assets_dashboard(-100999, now_ts=1000)
        await self.dispatcher.flush_outbox_once()
        self.fail_edit_not_found = True
        e_force = await self.sched.tick_assets_dashboard(-100999, force=True, now_ts=1005)
        self.assertGreater(e_force, 0)
        await self.dispatcher.flush_outbox_once()
        self.assertEqual([m for m, _ in self.tg_calls[-3:]], ["editMessageText", "sendMessage", "pinChatMessage"])
