"""L3 tests for auto_on_arch_pass PR approval execution and fallback paths."""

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
from role_hub.core.pr_approvals import (
    ApprovalActionKind,
    ApprovalExecutionMode,
    ApprovalRuleConfig,
    PrApprovalPolicy,
)
from role_hub.orchestrator.dispatcher import ProjectConfig, RoleHubDispatcher, load_projects_config
from role_hub.orchestrator.pr_approval_auto import execute_auto_pr_approval
from role_hub.orchestrator.regression import RegressionCoordinator
from role_hub.orchestrator.scheduler import RoleHubScheduler

SHA_A = "a" * 40
SHA_B = "b" * 40


class _NoopAgy(AgyRunner):
    def __init__(self) -> None:
        super().__init__(agy_bin="agy")


class TestPrApprovalsAutoOrchestrator(unittest.IsolatedAsyncioTestCase):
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
            if argv[1:3] == ["pr", "view"] and "comments,isCrossRepository" in argv:
                return subprocess.CompletedProcess(
                    argv, 0, stdout=json.dumps({"isCrossRepository": False, "comments": []}), stderr=""
                )
            if argv[1:3] == ["pr", "view"]:
                self._pr_view_count += 1
                if self._pr_view_count >= 2 and self.recheck_override is not None:
                    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.recheck_override), stderr="")
                num = int(argv[3])
                found = (
                    self.pr_view_override
                    if self.pr_view_override is not None
                    else next((p for p in self.open_prs if int(p["number"]) == num), {"number": num, "state": "CLOSED"})
                )
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(found), stderr="")
            if argv[1:3] == ["pr", "comment"]:
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            if argv[1:3] == ["pr", "merge"]:
                if self.merge_error is not None:
                    raise self.merge_error
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

        self.proj = ProjectConfig(
            project_id="arch-harness",
            tg_chat_id=-100555,
            repo="haigeerlab/arch-harness",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt"),
            deploy_workflow="",
            announce_thread_id=1,
            owner_tg_ids=frozenset({100}),
            release_flow=True,
            pr_approvals=PrApprovalPolicy(
                enabled=True,
                cold_start_seed=False,
                grace_period_sec=0,
                auto_t4_timeout_sec=120,
                allowed_base_refs=frozenset({"main"}),
                require_arch_review=True,
                rules=(
                    ApprovalRuleConfig(
                        rule_id="t4_guard_pending",
                        actions=(ApprovalActionKind.APPROVE_T4,),
                        execution_mode=ApprovalExecutionMode.AUTO_ON_ARCH_PASS,
                    ),
                    ApprovalRuleConfig(
                        rule_id="manual_merge_ready",
                        actions=(ApprovalActionKind.MERGE_SQUASH,),
                        execution_mode=ApprovalExecutionMode.AUTO_ON_ARCH_PASS,
                    ),
                ),
            ),
        )
        self.regression = RegressionCoordinator(self.store, debounce_sec=0.01)
        self.dispatcher = RoleHubDispatcher(
            store=self.store,
            projects={"arch-harness": self.proj},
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

    def _ready_pr(self, **overrides: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "number": 26,
            "title": "chore: bump version",
            "url": "https://example.invalid/pr/26",
            "state": "OPEN",
            "isDraft": False,
            "baseRefName": "main",
            "baseRefOid": SHA_B,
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

    def _seed_arch_pass(self, proj_id: str, pr_number: int, changed_paths: list[str]) -> None:
        self.store.set_poll_watermark(
            proj_id,
            f"pr_arch_review:{pr_number}",
            {
                "state": "passed",
                "base": SHA_B,
                "head": SHA_A,
                "branch": "main",
                "changed_paths": changed_paths,
            },
        )

    async def test_config_rejects_auto_mode_without_arch_review(self) -> None:
        cfg_path = self.root / "projects.yaml"
        cfg_path.write_text(
            """schemaVersion: 1
projects:
  - project_id: "demo"
    tg_chat_id: -100555
    repo: "haigeerlab/demo"
    local_path: "."
    worktree_root: "./wt"
    release_flow: false
    pr_approvals:
      enabled: true
      rules:
        - id: manual_merge_ready
          actions: [merge_squash]
          execution_mode: auto_on_arch_pass
""",
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            load_projects_config(cfg_path)

    async def test_auto_t4_two_stage_loop_and_timeout_fallback(self) -> None:
        pending_t4_checks = [
            {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"context": "autopilot/t4-guard", "state": "PENDING"},
        ]
        # Non-T4 CI running -> skip without starting review or commenting
        pr_waiting_ci = self._ready_pr(
            statusCheckRollup=[
                {"name": "ci", "status": "IN_PROGRESS", "conclusion": ""},
                {"context": "autopilot/t4-guard", "state": "PENDING"},
            ]
        )
        self.open_prs = [pr_waiting_ci]
        self.pr_view_override = pr_waiting_ci
        self.assertEqual(await self.sched.tick_pr_approval_poll(self.proj, now_ts=1000), [])
        self.assertFalse(self.dispatcher._architecture_review_inflight)

        # Non-T4 CI green + arch pass -> auto-comment /t4-approve main:<head12>
        pr_t4 = self._ready_pr(statusCheckRollup=pending_t4_checks)
        self.open_prs = [pr_t4]
        self.pr_view_override = pr_t4
        self._seed_arch_pass("arch-harness", 26, ["pyproject.toml", "CHANGELOG.md"])
        res1 = await self.sched.tick_pr_approval_poll(self.proj, now_ts=1010)
        self.assertEqual(res1[0]["auto_action"], "approve_t4")
        self.assertEqual(sum(1 for c in self.gh_calls if c[1:3] == ["pr", "comment"]), 1)

        # Inside timeout window -> silent wait
        self.assertEqual(await self.sched.tick_pr_approval_poll(self.proj, now_ts=1050), [])
        self.assertEqual(sum(1 for c in self.gh_calls if c[1:3] == ["pr", "comment"]), 1)

        # t4-guard turns green -> reuses arch pass evidence and auto-merges
        pr_green = self._ready_pr()
        self.open_prs = [pr_green]
        self.pr_view_override = pr_green
        res2 = await self.sched.tick_pr_approval_poll(self.proj, now_ts=1060)
        self.assertEqual(res2[0]["auto_action"], "merge")
        self.assertEqual(
            [c for c in self.gh_calls if c[1:3] == ["pr", "merge"]],
            [
                [
                    "gh",
                    "pr",
                    "merge",
                    "26",
                    "--repo",
                    "haigeerlab/arch-harness",
                    "--squash",
                    "--match-head-commit",
                    SHA_A,
                    "--delete-branch",
                ]
            ],
        )

        # Timeout fallback for stuck T4 PR
        pr_stuck = self._ready_pr(number=27, statusCheckRollup=pending_t4_checks)
        self.open_prs = [pr_stuck]
        self.pr_view_override = pr_stuck
        self._seed_arch_pass("arch-harness", 27, ["pyproject.toml"])
        res_stuck = await self.sched.tick_pr_approval_poll(self.proj, now_ts=2000)
        self.assertEqual(res_stuck[0]["auto_action"], "approve_t4")
        await self.dispatcher.flush_outbox_once()
        res_timeout = await self.sched.tick_pr_approval_poll(self.proj, now_ts=2121)
        self.assertEqual(len(res_timeout), 1)
        self.assertNotIn("auto_action", res_timeout[0])
        await self.dispatcher.flush_outbox_once()
        self.assertTrue(
            any("超过 120s 仍未转绿" in str(p.get("text", "")) for m, p in self.tg_calls if m == "sendMessage")
        )
        self.assertEqual(await self.sched.tick_pr_approval_poll(self.proj, now_ts=2200), [])

    async def test_auto_blacklist_ignore_labels_and_cold_start_t4_fallback(self) -> None:
        safe_proj = ProjectConfig(
            project_id="safe-repo",
            tg_chat_id=-100555,
            repo="haigeerlab/safe-repo",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt"),
            deploy_workflow="",
            announce_thread_id=1,
            owner_tg_ids=frozenset({100}),
            release_flow=True,
            pr_approvals=PrApprovalPolicy(
                enabled=True,
                cold_start_seed=True,
                grace_period_sec=0,
                allowed_base_refs=frozenset({"main"}),
                require_arch_review=True,
                rules=self.proj.pr_approvals.rules,
            ),
        )
        self.dispatcher.projects["safe-repo"] = safe_proj
        t4_checks = [
            {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"context": "autopilot/t4-guard", "state": "PENDING"},
        ]

        cases = (
            (30, {"statusCheckRollup": t4_checks}, ["pyproject.toml"], 1000),
            (31, {"statusCheckRollup": t4_checks}, [".github/workflows/ci.yml"], 1010),
            (32, {}, ["config/.env.local"], 1020),
            (33, {"labels": ["hold"], "statusCheckRollup": t4_checks}, ["pyproject.toml"], 1030),
        )
        for num, overrides, paths, now_ts in cases:
            with self.subTest(pr=num):
                pr = self._ready_pr(number=num, **overrides)
                self._seed_arch_pass("safe-repo", num, paths)
                self.open_prs = [pr]
                self.pr_view_override = pr
                res = await self.sched.tick_pr_approval_poll(safe_proj, now_ts=now_ts)
                self.assertEqual(len(res), 1)
                self.assertNotIn("auto_action", res[0])

        await self.dispatcher.flush_outbox_once()
        self.assertTrue(
            any("冷启动存量 T4" in str(p.get("text", "")) for m, p in self.tg_calls if m == "sendMessage")
        )
        self.assertFalse(any(c[1:3] in (["pr", "comment"], ["pr", "merge"]) for c in self.gh_calls))

    async def test_auto_merge_failure_reconciliation_and_fallback(self) -> None:
        merge_rule = self.proj.pr_approvals.rules[1]
        pr_ok = self._ready_pr(number=40)
        self._seed_arch_pass("arch-harness", 40, ["src/a.py"])
        self.pr_view_override = pr_ok
        self.merge_error = subprocess.TimeoutExpired("gh", 30)
        self.recheck_override = self._ready_pr(number=40, state="MERGED")
        self._pr_view_count = 0
        reconciled = await execute_auto_pr_approval(
            self.dispatcher,
            self.proj,
            pr_number=40,
            rule=merge_rule,
            expected_base="main",
            expected_base_sha=SHA_B,
            expected_head_sha=SHA_A,
            now_ts=1000,
        )
        self.assertEqual((reconciled["status"], reconciled["reconciled"]), ("auto_merged", True))

        self.recheck_override = self._ready_pr(number=40, state="OPEN")
        self.merge_error = RuntimeError("protected branch")
        self._pr_view_count = 0
        failed = await execute_auto_pr_approval(
            self.dispatcher,
            self.proj,
            pr_number=40,
            rule=merge_rule,
            expected_base="main",
            expected_base_sha=SHA_B,
            expected_head_sha=SHA_A,
            now_ts=1000,
        )
        self.assertEqual(failed, {"status": "fallback_manual", "reason": "merge_failed"})
