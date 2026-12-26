"""L3 tests for declarative PR approval polling, two-step merge confirm, and live re-check."""

from __future__ import annotations

import asyncio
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
from role_hub.orchestrator.pr_approval_actions import execute_pr_approval_action
from role_hub.orchestrator.regression import RegressionCoordinator
from role_hub.orchestrator.scheduler import RoleHubScheduler
from tests.orchestrator.test_pr_approvals_auto import CI_GREEN, T4_PENDING, PrAutoFixture

SHA_A = "a" * 40
SHA_B = "b" * 40


class _NoopAgy(AgyRunner):
    def __init__(self) -> None:
        super().__init__(agy_bin="agy")


class TestPrApprovalsOrchestrator(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "roles").mkdir(parents=True)
        (self.root / "schema.json").write_text("{}", encoding="utf-8")
        self.store = RoleHubStore(self.root / "state.db")
        self.tg_calls: list[tuple[str, dict[str, Any]]] = []
        self.gh_calls: list[list[str]] = []
        self.open_prs: list[dict[str, Any]] = []
        self.pr_view_override: dict[str, Any] | None = None
        self.pr_view_error: Exception | None = None
        self.merge_error: Exception | None = None
        self.recheck_override: dict[str, Any] | None = None
        self._pr_view_count = 0

        def fake_post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
            method = url.rsplit("/", 1)[-1]
            self.tg_calls.append((method, payload))
            if method in ("answerCallbackQuery", "pinChatMessage"):
                return {"ok": True, "result": True}
            return {"ok": True, "result": {"message_id": len(self.tg_calls)}}

        def fake_gh(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            self.gh_calls.append(argv)
            if argv[1:3] == ["pr", "list"]:
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.open_prs), stderr="")
            if argv[1:3] == ["pr", "view"]:
                self._pr_view_count += 1
                if self._pr_view_count >= 2 and self.recheck_override is not None:
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.recheck_override), stderr="")
                if self.pr_view_error is not None:
                    raise self.pr_view_error
                num = int(argv[3])
                found = (
                    self.pr_view_override
                    if self.pr_view_override is not None
                    else next((p for p in self.open_prs if int(p["number"]) == num), {"number": num, "state": "CLOSED"})
                )
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(found), stderr="")
            if argv[1:3] == ["pr", "merge"]:
                if self.merge_error is not None:
                    raise self.merge_error
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

        self.proj = ProjectConfig(
            project_id="role-hub",
            tg_chat_id=-100555,
            repo="haigeerlab/role-hub",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt"),
            deploy_workflow="",
            announce_thread_id=1,
            owner_tg_ids=frozenset({100, 101}),
            collaborator_tg_ids=frozenset({200}),
            pr_approvals=PrApprovalPolicy.default_ai_collab("main"),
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
        for t in list(self.dispatcher._background_tasks):
            await t
        self.store.close()
        self._tmp.cleanup()

    async def _drain_bg(self) -> None:
        while self.dispatcher._background_tasks:
            await asyncio.gather(*list(self.dispatcher._background_tasks))

    def _ready_pr(self, **overrides: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "number": 55,
            "title": "T3 update rules",
            "url": "https://example.invalid/pr/55",
            "state": "OPEN",
            "isDraft": False,
            "baseRefName": "main",
            "headRefOid": SHA_A,
            "autoMergeRequest": None,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "reviewDecision": "",
            "labels": [],
            "isCrossRepository": False,
            "statusCheckRollup": [
                {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"context": "autopilot/t4-guard", "state": "SUCCESS"},
            ],
        }
        base.update(overrides)
        return base

    async def test_cold_start_seed_and_grace_period_then_two_step_merge(self) -> None:
        # Existing green PR at cold start is silently seeded (not spammed)
        self.open_prs = [self._ready_pr(number=50)]
        self.assertEqual(await self.sched.tick_pr_approval_poll(self.proj, now_ts=1000), [])

        # New ready PR #55 enters grace period at t=1000, fires at t=1180
        self.open_prs.append(self._ready_pr(number=55))
        self.assertEqual(await self.sched.tick_pr_approval_poll(self.proj, now_ts=1000), [])
        self.assertEqual(await self.sched.tick_pr_approval_poll(self.proj, now_ts=1100), [])
        alerted = await self.sched.tick_pr_approval_poll(self.proj, now_ts=1180)
        self.assertEqual([a["pr_number"] for a in alerted], [55])
        await self.dispatcher.flush_outbox_once()
        send_payload = self.tg_calls[0][1]
        self.assertIn("非自动合并 PR 已就绪", send_payload["text"])
        req_cb = send_payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

        # Step 1: Owner 100 clicks merge -> updates buttons to 60s confirm/cancel (zero merge calls yet)
        step1 = await self.dispatcher.handle_tg_update(
            {
                "update_id": 1,
                "callback_query": {
                    "id": "q1",
                    "from": {"id": 100, "is_bot": False},
                    "data": req_cb,
                    "message": {"message_id": 1, "chat": {"id": -100555}},
                },
            }
        )
        self.assertTrue(step1["ok"])
        await self.dispatcher.flush_outbox_once()
        confirm_rows = self.tg_calls[-1][1]["reply_markup"]["inline_keyboard"]
        self.assertEqual([len(row) for row in confirm_rows], [1, 2])
        confirm_cb = confirm_rows[0][0]["callback_data"]
        self.assertEqual(confirm_rows[0][0]["text"], "⚠️ 确认 Squash 合并（60s）")
        self.assertEqual(confirm_rows[1][0]["text"], "✖️ 取消")
        self.assertEqual(
            confirm_rows[1][1], {"text": "🔗 查看 PR", "url": "https://example.invalid/pr/55"}
        )
        self.assertFalse(any(c[1:3] == ["pr", "merge"] for c in self.gh_calls))

        # Other owner 101 CANNOT confirm (and does NOT consume owner 100's confirm token!)
        denied = await self.dispatcher.handle_tg_update(
            {
                "update_id": 2,
                "callback_query": {
                    "id": "q2",
                    "from": {"id": 101, "is_bot": False},
                    "data": confirm_cb,
                    "message": {"message_id": 1, "chat": {"id": -100555}},
                },
            }
        )
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error"]["code"], ErrorCode.ERR_AUTH_DENIED.value)

        # Original owner 100 confirms -> returns ACCEPTED quickly, executes merge asynchronously
        accepted = await self.dispatcher.handle_tg_update(
            {
                "update_id": 3,
                "callback_query": {
                    "id": "q3",
                    "from": {"id": 100, "is_bot": False},
                    "data": confirm_cb,
                    "message": {"message_id": 1, "chat": {"id": -100555}},
                },
            }
        )
        self.assertTrue(accepted["ok"])
        self.assertEqual(accepted["data"]["status"], "ACCEPTED")
        await self._drain_bg()
        await self.dispatcher.flush_outbox_once()
        merge_cmds = [c for c in self.gh_calls if c[1:3] == ["pr", "merge"]]
        self.assertEqual(
            merge_cmds,
            [
                [
                    "gh",
                    "pr",
                    "merge",
                    "55",
                    "--repo",
                    "haigeerlab/role-hub",
                    "--squash",
                    "--match-head-commit",
                    SHA_A,
                    "--delete-branch",
                ]
            ],
        )
        self.assertIn("已 Squash 合并", self.tg_calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["text"])

    async def test_cancel_fork_skip_delete_and_failure_reconciliation(self) -> None:
        # Cancel flow revokes the linked confirm token atomically
        self.open_prs = [self._ready_pr(number=55)]
        req_aid = self.store.create_callback_action(
            -100555,
            "role-hub",
            "pr_merge_request",
            {
                "pr_number": 55,
                "rule_id": "manual_merge_ready",
                "action": "merge_squash",
                "base_ref": "main",
                "head_sha": SHA_A,
            },
        )
        req_res = await self.dispatcher.handle_tg_update(
            {
                "update_id": 9,
                "callback_query": {
                    "id": "qreq",
                    "from": {"id": 100, "is_bot": False},
                    "data": f"act:{req_aid}",
                    "message": {"message_id": 1, "chat": {"id": -100555}},
                },
            }
        )
        self.assertTrue(req_res["ok"])
        await self.dispatcher.flush_outbox_once()
        rows = self.tg_calls[-1][1]["reply_markup"]["inline_keyboard"]
        confirm_cb_revoked = rows[0][0]["callback_data"]
        cancel_cb = rows[1][0]["callback_data"]
        res_cancel = await self.dispatcher.handle_tg_update(
            {
                "update_id": 10,
                "callback_query": {
                    "id": "qc",
                    "from": {"id": 100, "is_bot": False},
                    "data": cancel_cb,
                    "message": {"message_id": 1, "chat": {"id": -100555}},
                },
            }
        )
        self.assertTrue(res_cancel["ok"])
        self.assertTrue(res_cancel["data"]["revoked_confirm"])
        await self.dispatcher.flush_outbox_once()
        self.assertIn("已取消合并", self.tg_calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["text"])
        # Replaying revoked confirm token MUST fail with zero GitHub merges
        after_cancel = await self.dispatcher.handle_tg_update(
            {
                "update_id": 11,
                "callback_query": {
                    "id": "qafter",
                    "from": {"id": 100, "is_bot": False},
                    "data": confirm_cb_revoked,
                    "message": {"message_id": 1, "chat": {"id": -100555}},
                },
            }
        )
        self.assertFalse(after_cancel["ok"])
        self.assertFalse(any(c[1:3] == ["pr", "merge"] for c in self.gh_calls))

        # Cancelling AFTER confirm token was already consumed MUST fail honestly without overwriting card markup
        consumed_confirm_aid = self.store.create_callback_action(
            -100555, "role-hub", "pr_merge_confirm", {"pr_number": 55, "requested_by": 100}, ttl_sec=60
        )
        self.store.consume_callback_action(consumed_confirm_aid, -100555, 100, allowed_project_ids={"role-hub"})
        stale_cancel_aid = self.store.create_callback_action(
            -100555,
            "role-hub",
            "pr_merge_cancel",
            {"pr_number": 55, "requested_by": 100, "confirm_action_id": consumed_confirm_aid},
        )
        edits_before = sum(1 for m, _ in self.tg_calls if m == "editMessageReplyMarkup")
        stale_cancel = await self.dispatcher.handle_tg_update(
            {
                "update_id": 12,
                "callback_query": {
                    "id": "qstale_cancel",
                    "from": {"id": 100, "is_bot": False},
                    "data": f"act:{stale_cancel_aid}",
                    "message": {"message_id": 1, "chat": {"id": -100555}},
                },
            }
        )
        await self.dispatcher.flush_outbox_once()
        edits_after = sum(1 for m, _ in self.tg_calls if m == "editMessageReplyMarkup")
        self.assertFalse(stale_cancel["ok"])
        self.assertEqual(edits_before, edits_after)
        self.assertTrue(self.tg_calls[-1][1]["show_alert"])

        # Fork PR skips --delete-branch
        self.open_prs = [self._ready_pr(number=56, isCrossRepository=True)]
        res_fork = await execute_pr_approval_action(
            self.dispatcher,
            self.proj,
            -100555,
            2,
            "pr_merge_execute",
            {
                "pr_number": 56,
                "rule_id": "manual_merge_ready",
                "action": "merge_squash",
                "base_ref": "main",
                "head_sha": SHA_A,
            },
            from_id=100,
            now_ts=2000,
        )
        self.assertTrue(res_fork["ok"])
        self.assertFalse(res_fork["data"]["delete_branch"])

        # Merge timeout reconciled as MERGED via re-check
        self._pr_view_count = 0
        self.merge_error = subprocess.TimeoutExpired("gh", 30)
        self.recheck_override = self._ready_pr(number=56, state="MERGED")
        res_reconciled = await execute_pr_approval_action(
            self.dispatcher,
            self.proj,
            -100555,
            3,
            "pr_merge_execute",
            {
                "pr_number": 56,
                "rule_id": "manual_merge_ready",
                "action": "merge_squash",
                "base_ref": "main",
                "head_sha": SHA_A,
            },
            from_id=100,
            now_ts=2000,
        )
        self.assertTrue(res_reconciled["ok"])
        self.assertTrue(res_reconciled["data"]["reconciled"])

        # Merge failure still OPEN sends TG failure notice
        self._pr_view_count = 0
        self.recheck_override = self._ready_pr(number=56, state="OPEN")
        self.merge_error = RuntimeError("branch protection denied")
        res_fail = await execute_pr_approval_action(
            self.dispatcher,
            self.proj,
            -100555,
            4,
            "pr_merge_execute",
            {
                "pr_number": 56,
                "rule_id": "manual_merge_ready",
                "action": "merge_squash",
                "base_ref": "main",
                "head_sha": SHA_A,
            },
            from_id=100,
            now_ts=2000,
        )
        self.assertFalse(res_fail["ok"])
        await self.dispatcher.flush_outbox_once()
        self.assertTrue(any("合并失败" in str(p.get("text", "")) for m, p in self.tg_calls if m == "sendMessage"))

    async def test_live_recheck_rejections_and_dashboard_snapshot_reuse(self) -> None:
        t4_queued_pr = self._ready_pr(
            statusCheckRollup=[
                {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"name": "t4-guard", "status": "QUEUED"},
            ]
        )
        cases = (
            ("lookup_err", None, RuntimeError("net"), "main", SHA_A),
            ("closed", self._ready_pr(state="CLOSED"), None, "main", SHA_A),
            ("draft", self._ready_pr(isDraft=True), None, "main", SHA_A),
            ("sha_drift", self._ready_pr(headRefOid=SHA_B), None, "main", SHA_A),
            ("base_drift", self._ready_pr(baseRefName="release"), None, "main", SHA_A),
            ("t4_queued", t4_queued_pr, None, "main", SHA_A),
            ("base_not_allowed", self._ready_pr(baseRefName="release"), None, "release", SHA_A),
        )
        for name, pr_override, err, exp_base, exp_sha in cases:
            with self.subTest(case=name):
                self._pr_view_count = 0
                self.recheck_override = None
                self.pr_view_override = pr_override
                self.pr_view_error = err
                res = await execute_pr_approval_action(
                    self.dispatcher,
                    self.proj,
                    -100555,
                    1,
                    "pr_merge_execute",
                    {
                        "pr_number": 55,
                        "rule_id": "manual_merge_ready",
                        "action": "merge_squash",
                        "base_ref": exp_base,
                        "head_sha": exp_sha,
                    },
                    from_id=100,
                    now_ts=2000,
                )
                self.assertFalse(res["ok"])

        # Dashboard reuses passed open_prs_by_project without calling gh pr list
        gh_list_before = sum(1 for c in self.gh_calls if c[1:3] == ["pr", "list"])
        await self.sched.tick_active_dashboard(
            -100555,
            now_ts=3000,
            open_prs_by_project={"role-hub": [self._ready_pr(number=88, title="Cached T3")]},
        )
        gh_list_after = sum(1 for c in self.gh_calls if c[1:3] == ["pr", "list"])
        self.assertEqual(gh_list_before, gh_list_after)
        await self.dispatcher.flush_outbox_once()
        self.assertTrue(
            any("非自动合并 PR 已就绪" in str(p.get("text", "")) for m, p in self.tg_calls if m == "sendMessage")
        )

        # Example config template loads cleanly under load_projects_config
        example_path = Path(__file__).resolve().parents[2] / "templates" / "projects.example.yaml"
        loaded = load_projects_config(example_path)
        self.assertIn("pilot-app", loaded)
        self.assertTrue(loaded["pilot-app"].pr_approvals.enabled)

        # Disabled rule config rejects stale action
        proj_disabled = ProjectConfig(
            project_id="role-hub",
            tg_chat_id=-100555,
            repo="haigeerlab/role-hub",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt"),
            deploy_workflow="",
            owner_tg_ids=frozenset({100}),
            pr_approvals=PrApprovalPolicy(
                enabled=True,
                allowed_base_refs=frozenset({"main"}),
                rules=(ApprovalRuleConfig(rule_id="t4_guard_pending", actions=(ApprovalActionKind.APPROVE_T4,)),),
            ),
        )
        self.pr_view_override = self._ready_pr(number=55)
        self.pr_view_error = None
        rej = await execute_pr_approval_action(
            self.dispatcher,
            proj_disabled,
            -100555,
            1,
            "pr_merge_execute",
            {
                "pr_number": 55,
                "rule_id": "manual_merge_ready",
                "action": "merge_squash",
                "base_ref": "main",
                "head_sha": SHA_A,
            },
            from_id=100,
            now_ts=2000,
        )
        self.assertFalse(rej["ok"])


class TestT4StatusChanges(PrAutoFixture):
    async def test_auto_t4_live_fault_or_strict_review_must_not_comment(self) -> None:
        self._seed_arch_pass("arch-harness", 26, ["src/a.py"])
        self.open_prs = [self._ready_pr(statusCheckRollup=[CI_GREEN, T4_PENDING])]
        for live in (dict(T4_PENDING, state="FAILURE"),
                     dict(T4_PENDING, description="待白名单审批人 Approve [t4-approval-required]")):
            self.pr_view_override = self._ready_pr(statusCheckRollup=[CI_GREEN, live])
            await self.sched.tick_pr_approval_poll(self.proj, now_ts=1000)
            self.assertFalse(any(c[1:3] in (["pr", "comment"], ["pr", "merge"]) for c in self.gh_calls))
        self.assertEqual(self._pr_view_count, 2)

    async def test_t4_timeout_without_commit_status_sends_only_one_notice(self) -> None:
        self.open_prs = [self._ready_pr(statusCheckRollup=[CI_GREEN, T4_PENDING])]
        self._seed_arch_pass("arch-harness", 26, ["src/a.py"])
        await self.sched.tick_pr_approval_poll(self.proj, now_ts=1000)
        await self.dispatcher.flush_outbox_once()
        self.tg_calls.clear()
        self.open_prs = [self._ready_pr(statusCheckRollup=[CI_GREEN])]
        for ts in (1010, 1121, 1130):
            await self.sched.tick_pr_approval_poll(self.proj, now_ts=ts)
            await self.dispatcher.flush_outbox_once()
        msgs = [p["text"] for m, p in self.tg_calls if m == "sendMessage"]
        self.assertEqual(len(msgs), 1)
        self.assertIn("T4 超时待处理", msgs[0])
