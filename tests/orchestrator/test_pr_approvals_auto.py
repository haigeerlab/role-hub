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
CI_GREEN = {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}
T4_PENDING = {
    "context": "autopilot/t4-guard", "state": "PENDING",
    "description": "请评论 /t4-approve main:aaaaaaaaaaaa 放行 [t4-approval-required]",
}


class _NoopAgy(AgyRunner):
    def __init__(self) -> None:
        super().__init__(agy_bin="agy")


class PrAutoFixture(unittest.IsolatedAsyncioTestCase):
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
            if argv[1:3] == ["pr", "view"] and any("comments,isCrossRepository" in arg for arg in argv):
                target = self.pr_view_override or {}
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "isCrossRepository": False,
                            "state": "OPEN",
                            "baseRefName": target.get("baseRefName", "main"),
                            "baseRefOid": target.get("baseRefOid", SHA_B),
                            "headRefOid": target.get("headRefOid", SHA_A),
                            "comments": [],
                        }
                    ),
                    stderr="",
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
            "headRefName": f"rolehub/issue-{overrides.get('number', 26)}",
            "headRefOid": SHA_A,
            "autoMergeRequest": None,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "reviewDecision": "",
            "labels": [],
            "isCrossRepository": False,
            "statusCheckRollup": [
                {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"context": "autopilot/t4-guard", "state": "SUCCESS", "description": "t4-guard [t4-approved]"},
            ],
        }
        base.update(overrides)
        return base

    def _seed_arch_pass(self, proj_id: str, pr_number: int, changed_paths: list[str], *,
                        base: str = SHA_B, head: str = SHA_A) -> None:
        self.store.enqueue_outbox("telegram", "send_message", {}, notice_refs=((proj_id, pr_number),))
        self.store.set_poll_watermark(proj_id, f"development_pr:{pr_number}", {
            "pr": pr_number, "head": head, "base": "main", "author_host": "agy",
        })
        self.store.set_poll_watermark(
            proj_id,
            f"pr_arch_review:{pr_number}",
            {
                "state": "passed",
                "base": base, "head": head, "branch": "main", "changed_paths": changed_paths,
                "repo": f"haigeerlab/{proj_id}", "blocking": 0, "report_sha256": "d" * 64,
                "author_host": "agy", "backend": "codex", "cross_vendor_verified": True,
            },
        )


class TestPrApprovalsAutoOrchestrator(PrAutoFixture):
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
            CI_GREEN, T4_PENDING,
            {"name": "t4-guard / t4-guard", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ]
        # Non-T4 CI running -> skip without starting review or commenting
        pr_waiting_ci = self._ready_pr(
            statusCheckRollup=[{"name": "ci", "status": "IN_PROGRESS", "conclusion": ""}, T4_PENDING]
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

        await self.dispatcher.flush_outbox_once()
        self.assertTrue(any("已根据预授权提交评论" in str(p.get("text")) for _, p in self.tg_calls))
        self.assertIn("pr_auto_t4_sent", [e["event"] for e in self.dispatcher.get_audit_log()])

        # Inside timeout window -> silent wait
        self.assertEqual(await self.sched.tick_pr_approval_poll(self.proj, now_ts=1050), [])
        self.assertEqual(sum(1 for c in self.gh_calls if c[1:3] == ["pr", "comment"]), 1)

        # t4-guard turns green -> reuses arch pass evidence and auto-merges
        pr_green = self._ready_pr()
        self.open_prs = [pr_green]
        self.pr_view_override = pr_green
        res2 = await self.sched.tick_pr_approval_poll(self.proj, now_ts=1060)
        self.assertEqual(res2[0]["auto_action"], "merge")
        self.assertIn("pr_auto_t4_passed", [e["event"] for e in self.dispatcher.get_audit_log()])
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
        t4_checks = [CI_GREEN, T4_PENDING]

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

    async def test_codex_review_regressions(self) -> None:
        # #1 comment_pr_review_once rejects drifted baseRefOid before commenting
        calls: list[list[str]] = []

        def drifted_gh(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            del timeout
            calls.append(argv)
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps(
                    {
                        "isCrossRepository": False,
                        "state": "OPEN",
                        "baseRefName": "main",
                        "baseRefOid": "c" * 40,
                        "headRefOid": SHA_A,
                        "comments": [],
                    }
                ),
                stderr="",
            )

        with self.assertRaises(RuntimeError):
            GitHubAdapter(runner=drifted_gh).comment_pr_review_once(
                "haigeerlab/arch-harness",
                26,
                "/t4-approve main:" + SHA_A[:12],
                expected_base_ref="main",
                expected_base_sha=SHA_B,
                expected_head_sha=SHA_A,
            )
        self.assertFalse(any(c[1:3] == ["pr", "comment"] for c in calls))

        # #2 Cold-start protects existing OPEN PR even before T4 appears, across base drift & >7 days
        cold_proj = ProjectConfig(
            project_id="cold-repo",
            tg_chat_id=-100555,
            repo="haigeerlab/cold-repo",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt"),
            deploy_workflow="",
            announce_thread_id=1,
            owner_tg_ids=frozenset({100}),
            release_flow=False,
            pr_approvals=PrApprovalPolicy(
                enabled=True,
                cold_start_seed=True,
                grace_period_sec=0,
                auto_t4_timeout_sec=120,
                allowed_base_refs=frozenset({"main"}),
                require_arch_review=True,
                rules=self.proj.pr_approvals.rules,
            ),
        )
        self.dispatcher.projects["cold-repo"] = cold_proj
        t4_checks = [CI_GREEN, T4_PENDING]
        pr_no_t4 = self._ready_pr(number=61, statusCheckRollup=[{"name": "ci", "status": "IN_PROGRESS"}])
        pr_merge_seed = self._ready_pr(number=62)
        self._seed_arch_pass("cold-repo", 62, ["src/a.py"])
        self.open_prs = [pr_no_t4, pr_merge_seed]
        self.assertEqual(await self.sched.tick_pr_approval_poll(cold_proj, now_ts=1000), [])

        # #6 Second tick with release_flow=False + require_arch_review=True must NOT auto-merge #62
        tick2_res = await self.sched.tick_pr_approval_poll(cold_proj, now_ts=1200)
        self.assertEqual(tick2_res, [])
        self.assertFalse(any(c[1:3] in (["pr", "comment"], ["pr", "merge"]) for c in self.gh_calls))

        # #2 After base drift & 10 days, #61 with T4 still falls back to manual; new head clears protection
        new_base = "d" * 40
        pr_61_later = self._ready_pr(number=61, baseRefOid=new_base, statusCheckRollup=t4_checks)
        self.store.set_poll_watermark(
            "cold-repo",
            "pr_arch_review:61",
            {"state": "passed", "base": new_base, "head": SHA_A, "branch": "main", "changed_paths": ["pyproject.toml"]},
        )
        self.open_prs = [pr_61_later]
        self.pr_view_override = pr_61_later
        later_res = await self.sched.tick_pr_approval_poll(cold_proj, now_ts=1000 + 10 * 86400)
        self.assertEqual([r["pr_number"] for r in later_res], [61])
        self.assertNotIn("auto_action", later_res[0])
        self.assertFalse(any(c[1:3] in (["pr", "comment"], ["pr", "merge"]) for c in self.gh_calls))

        # New headRefOid on #61 clears cold-start protection
        new_head = "e" * 40
        changed = dict(T4_PENDING, description=f"请评论 /t4-approve main:{new_head[:12]} 放行 [t4-approval-required]")
        pr_61_new_head = self._ready_pr(
            number=61, baseRefOid=new_base, headRefOid=new_head, statusCheckRollup=[CI_GREEN, changed]
        )
        self._seed_arch_pass("cold-repo", 61, ["pyproject.toml"], base=new_base, head=new_head)
        self.open_prs = [pr_61_new_head]
        self.pr_view_override = pr_61_new_head
        new_head_res = await self.sched.tick_pr_approval_poll(cold_proj, now_ts=1000 + 10 * 86400 + 60)
        self.assertEqual(new_head_res[0]["auto_action"], "approve_t4")

        # #4 External fork PR hits fallback_manual without being blocked by arch review
        ext_pr = self._ready_pr(number=70, isCrossRepository=True, statusCheckRollup=t4_checks)
        self.open_prs = [ext_pr]
        ext_res = await self.sched.tick_pr_approval_poll(self.proj, now_ts=2000)
        self.assertEqual([r["pr_number"] for r in ext_res], [70])
        self.assertNotIn("auto_action", ext_res[0])
        await self.dispatcher.flush_outbox_once()
        ext_msgs = [p for m, p in self.tg_calls if m == "sendMessage" and "外部仓 PR" in str(p.get("text", ""))]
        self.assertTrue(ext_msgs)
        self.assertEqual(len(ext_msgs[-1]["reply_markup"]["inline_keyboard"]), 1)

        # #5 T4 rerun IN_PROGRESS beyond timeout still emits timeout fallback card
        rerun_pr = self._ready_pr(number=71, statusCheckRollup=t4_checks)
        self._seed_arch_pass("arch-harness", 71, ["pyproject.toml"])
        self.open_prs = [rerun_pr]
        self.pr_view_override = rerun_pr
        sent_res = await self.sched.tick_pr_approval_poll(self.proj, now_ts=3000)
        self.assertEqual(sent_res[0]["auto_action"], "approve_t4")
        in_prog_pr = self._ready_pr(
            number=71,
            statusCheckRollup=[
                {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
                {"name": "autopilot/t4-guard", "status": "IN_PROGRESS", "conclusion": ""},
            ],
        )
        self.open_prs = [in_prog_pr]
        timeout_res = await self.sched.tick_pr_approval_poll(self.proj, now_ts=3200)
        self.assertEqual([r["pr_number"] for r in timeout_res], [71])
        await self.dispatcher.flush_outbox_once()
        self.assertTrue(
            any("T4 超时待处理" in str(p.get("text", "")) for m, p in self.tg_calls if m == "sendMessage")
        )

    async def test_round2_cold_start_and_external_regressions(self) -> None:
        t4_checks = [CI_GREEN, T4_PENDING]
        # Fix #2 & #3: release_flow=True cold start protects existing merge PR on tick 2 & notifies external PR
        rf_proj = ProjectConfig(
            project_id="rf-cold", tg_chat_id=-100555, repo="haigeerlab/rf-cold", local_path=str(self.root),
            worktree_root=str(self.root / "wt"), deploy_workflow="", announce_thread_id=1,
            owner_tg_ids=frozenset({100}), release_flow=True,
            pr_approvals=PrApprovalPolicy(
                enabled=True, cold_start_seed=True, grace_period_sec=0,
                allowed_base_refs=frozenset({"main"}), require_arch_review=True,
                rules=self.proj.pr_approvals.rules,
            ),
        )
        self.dispatcher.projects["rf-cold"] = rf_proj
        ext_cold = self._ready_pr(number=80, isCrossRepository=True, statusCheckRollup=t4_checks)
        merge_cold = self._ready_pr(number=81)
        self._seed_arch_pass("rf-cold", 81, ["src/a.py"])
        self.open_prs = [ext_cold, merge_cold]
        tick1 = await self.sched.tick_pr_approval_poll(rf_proj, now_ts=1000)
        self.assertEqual([r["pr_number"] for r in tick1], [80])
        self.assertNotIn("auto_action", tick1[0])
        await self.dispatcher.flush_outbox_once()
        ext_cards = [p for m, p in self.tg_calls if m == "sendMessage" and "外部仓 PR" in str(p.get("text", ""))]
        self.assertTrue(ext_cards)
        self.assertEqual(len(ext_cards[-1]["reply_markup"]["inline_keyboard"]), 1)
        tick2 = await self.sched.tick_pr_approval_poll(rf_proj, now_ts=1060)
        self.assertEqual([r["pr_number"] for r in tick2], [81])
        self.assertNotIn("auto_action", tick2[0])
        self.assertFalse(any(c[1:3] == ["pr", "merge"] for c in self.gh_calls))

        # Fix #4: full 50-PR cold start keeps auto rules unseeded so PR #51 stays protected
        page_proj = ProjectConfig(
            project_id="page-cold", tg_chat_id=-100555, repo="haigeerlab/page-cold", local_path=str(self.root),
            worktree_root=str(self.root / "wt"), deploy_workflow="", announce_thread_id=1,
            owner_tg_ids=frozenset({100}), release_flow=True,
            pr_approvals=PrApprovalPolicy(
                enabled=True, cold_start_seed=True, grace_period_sec=0,
                allowed_base_refs=frozenset({"main"}), require_arch_review=True,
                rules=self.proj.pr_approvals.rules,
            ),
        )
        self.dispatcher.projects["page-cold"] = page_proj
        self.open_prs = [self._ready_pr(number=i, statusCheckRollup=[{"name": "ci", "status": "IN_PROGRESS"}])
                         for i in range(1, 51)]
        await self.sched.tick_pr_approval_poll(page_proj, now_ts=2000)
        wm = self.store.get_poll_watermark("page-cold", "pr_approval") or {}
        self.assertNotIn("t4_guard_pending", wm.get("seeded_rules", []))
        pr51 = self._ready_pr(number=51, statusCheckRollup=t4_checks)
        self._seed_arch_pass("page-cold", 51, ["pyproject.toml"])
        self.open_prs = [pr51]
        self.pr_view_override = pr51
        res51 = await self.sched.tick_pr_approval_poll(page_proj, now_ts=2060)
        self.assertEqual([r["pr_number"] for r in res51], [51])
        self.assertNotIn("auto_action", res51[0])
        self.assertFalse(any(c[1:3] == ["pr", "comment"] for c in self.gh_calls))

        # Round-3 Fix #1 & #2: merge-only auto rule stays unseeded at 50 PRs; external merge PR notifies on tick 1
        from dataclasses import replace

        merge_only = replace(
            self.proj, project_id="mo-cold", repo="haigeerlab/mo-cold", release_flow=False,
            pr_approvals=replace(self.proj.pr_approvals, cold_start_seed=True,
                                 rules=(self.proj.pr_approvals.rules[1],)),
        )
        self.dispatcher.projects["mo-cold"] = merge_only
        ext_merge = self._ready_pr(number=90, isCrossRepository=True)
        self.open_prs = [ext_merge] + [
            self._ready_pr(number=i, statusCheckRollup=[{"name": "ci", "status": "IN_PROGRESS"}]) for i in range(1, 50)
        ]
        ext_m_res = await self.sched.tick_pr_approval_poll(merge_only, now_ts=3000)
        self.assertEqual([r["pr_number"] for r in ext_m_res], [90])
        self.assertNotIn("auto_action", ext_m_res[0])
        mo_wm = self.store.get_poll_watermark("mo-cold", "pr_approval") or {}
        self.assertNotIn("manual_merge_ready", mo_wm.get("seeded_rules", []))
        pr51_m = self._ready_pr(number=51)
        self._seed_arch_pass("mo-cold", 51, ["src/a.py"])
        self.open_prs = [pr51_m]
        self.assertEqual(await self.sched.tick_pr_approval_poll(merge_only, now_ts=3060), [])
        res51_m = await self.sched.tick_pr_approval_poll(merge_only, now_ts=3120)
        self.assertEqual(res51_m, [])
        mo_wm_after = self.store.get_poll_watermark("mo-cold", "pr_approval") or {}
        self.assertIn("manual_merge_ready", mo_wm_after.get("seeded_rules", []))
        self.assertFalse(any(c[1:3] == ["pr", "merge"] for c in self.gh_calls))
        # Manual merge rule silently seeds existing external PR across both ticks
        from dataclasses import replace

        man_proj = replace(
            self.proj, project_id="man-ext", repo="haigeerlab/man-ext", release_flow=False,
            pr_approvals=PrApprovalPolicy(
                enabled=True, cold_start_seed=True, grace_period_sec=0, allowed_base_refs=frozenset({"main"}),
                rules=(ApprovalRuleConfig("manual_merge_ready", actions=(ApprovalActionKind.MERGE_SQUASH,)),)),
        )
        self.open_prs = [self._ready_pr(number=91, isCrossRepository=True)]
        self.assertEqual(await self.sched.tick_pr_approval_poll(man_proj, now_ts=4000), [])
        self.assertEqual(await self.sched.tick_pr_approval_poll(man_proj, now_ts=4060), [])
