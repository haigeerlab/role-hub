"""L1 unit tests for auto_on_arch_pass PR approval policy and pure guards."""

from __future__ import annotations

import unittest

from role_hub.core.pr_approvals import (
    DEFAULT_AUTO_T4_TIMEOUT_SEC,
    DEFAULT_NEVER_AUTO_APPROVE_PATHS,
    ApprovalActionKind,
    ApprovalExecutionMode,
    ApprovalRuleConfig,
    PrApprovalPolicy,
    PrSnapshot,
    can_auto_execute_approval,
    evaluate_non_t4_ci_green,
    find_blocked_auto_paths,
    is_t4_explicit_success_check,
    parse_pr_approval_policy,
)

SHA_A = "a" * 40
SHA_B = "b" * 40
T4_PENDING = {
    "context": "autopilot/t4-guard", "state": "PENDING",
    "description": "请评论 /t4-approve main:aaaaaaaaaaaa 放行 [t4-approval-required]",
}


def _pr_dict(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "number": 42,
        "title": "T3 update AGENTS",
        "url": "https://example.invalid/pr/42",
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefOid": SHA_A,
        "baseRefOid": SHA_B,
        "autoMergeRequest": None,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "",
        "labels": [],
        "isCrossRepository": False,
        "statusCheckRollup": [
            {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"context": "autopilot/t4-guard", "state": "SUCCESS"},
        ],
    }
    base.update(overrides)
    return base


class TestCorePrApprovalsAuto(unittest.TestCase):
    def test_auto_on_arch_pass_policy_parsing_and_validation(self) -> None:
        parsed_default = parse_pr_approval_policy(
            {"pr_approvals": {"enabled": True, "require_arch_review": True}},
            staging_branch="main",
        )
        self.assertTrue(parsed_default.require_arch_review)
        self.assertEqual(parsed_default.auto_t4_timeout_sec, DEFAULT_AUTO_T4_TIMEOUT_SEC)
        self.assertEqual(parsed_default.never_auto_approve_paths, DEFAULT_NEVER_AUTO_APPROVE_PATHS)

        parsed_custom = parse_pr_approval_policy(
            {
                "pr_approvals": {
                    "enabled": True,
                    "require_arch_review": True,
                    "auto_t4_timeout_sec": 300,
                    "never_auto_approve_paths": [],
                    "rules": [
                        {
                            "id": "t4_guard_pending",
                            "actions": ["approve_t4"],
                            "execution_mode": "auto_on_arch_pass",
                        },
                        {
                            "id": "manual_merge_ready",
                            "actions": ["merge_squash"],
                            "execution_mode": "auto_on_arch_pass",
                        },
                    ],
                }
            },
            staging_branch="main",
        )
        self.assertEqual(parsed_custom.auto_t4_timeout_sec, 300)
        self.assertEqual(parsed_custom.never_auto_approve_paths, ())
        self.assertEqual(parsed_custom.rules[0].execution_mode, ApprovalExecutionMode.AUTO_ON_ARCH_PASS)
        self.assertEqual(parsed_custom.rules[1].execution_mode, ApprovalExecutionMode.AUTO_ON_ARCH_PASS)

        invalid_auto_cases: list[tuple[str, dict[str, object]]] = [
            ("bad_timeout_low", {"pr_approvals": {"auto_t4_timeout_sec": 10}}),
            ("bad_timeout_high", {"pr_approvals": {"auto_t4_timeout_sec": 3601}}),
            ("bad_timeout_bool", {"pr_approvals": {"auto_t4_timeout_sec": True}}),
            ("bad_blacklist_type", {"pr_approvals": {"never_auto_approve_paths": "CONSTRAINTS.md"}}),
            ("bad_blacklist_empty_item", {"pr_approvals": {"never_auto_approve_paths": [" "]}}),
            ("bad_require_arch_bool", {"pr_approvals": {"require_arch_review": "yes"}}),
            (
                "bad_execution_mode",
                {
                    "pr_approvals": {
                        "rules": [
                            {"id": "manual_merge_ready", "actions": ["merge_squash"], "execution_mode": "yolo"}
                        ]
                    }
                },
            ),
            (
                "auto_forbids_notify_only",
                {
                    "pr_approvals": {
                        "rules": [
                            {
                                "id": "manual_merge_ready",
                                "actions": ["notify_only"],
                                "execution_mode": "auto_on_arch_pass",
                            }
                        ]
                    }
                },
            ),
            (
                "auto_forbids_multi_actions",
                {
                    "pr_approvals": {
                        "rules": [
                            {
                                "id": "manual_merge_ready",
                                "actions": ["merge_squash", "merge_rebase"],
                                "execution_mode": "auto_on_arch_pass",
                            }
                        ]
                    }
                },
            ),
            (
                "auto_forbids_label_required",
                {
                    "pr_approvals": {
                        "rules": [
                            {
                                "id": "label_required",
                                "labels": ["ui-review"],
                                "actions": ["merge_squash"],
                                "execution_mode": "auto_on_arch_pass",
                            }
                        ]
                    }
                },
            ),
        ]
        for name, cfg in invalid_auto_cases:
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    parse_pr_approval_policy(cfg, staging_branch="main")

    def test_evaluate_non_t4_ci_and_blocked_paths(self) -> None:
        checks = (
            {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
            T4_PENDING,
        )
        self.assertEqual(evaluate_non_t4_ci_green(checks), (True, "1_passed"))
        only_t4 = (T4_PENDING,)
        self.assertEqual(evaluate_non_t4_ci_green(only_t4), (False, "no_checks"))
        self.assertEqual(evaluate_non_t4_ci_green(only_t4, allow_empty_checks=True), (True, "no_checks_allowed"))

        self.assertEqual(find_blocked_auto_paths(["src/a.py"], ()), (True, [], "no_blacklist"))
        for missing in (None, [], ["src/ok.py", ""]):
            self.assertEqual(
                find_blocked_auto_paths(missing, DEFAULT_NEVER_AUTO_APPROVE_PATHS),
                (False, [], "missing_changed_paths"),
            )
        ok, hits, reason = find_blocked_auto_paths(
            ["pyproject.toml", ".github/workflows/ci.yml"],
            DEFAULT_NEVER_AUTO_APPROVE_PATHS,
        )
        self.assertFalse(ok)
        self.assertEqual((hits, reason), ([".github/workflows/ci.yml"], "blocked_path"))
        self.assertEqual(
            find_blocked_auto_paths(["pyproject.toml", "CHANGELOG.md"], DEFAULT_NEVER_AUTO_APPROVE_PATHS),
            (True, [], "ok"),
        )

    def test_auto_exec_cannot_relax_ci_hold_or_protected_paths(self) -> None:
        policy = PrApprovalPolicy(enabled=True, allowed_base_refs=frozenset({"main"}),
                                  ignore_labels=frozenset(), never_auto_approve_paths=())
        green = {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"}
        for action, guard in ((ApprovalActionKind.APPROVE_T4, T4_PENDING),
                              (ApprovalActionKind.MERGE_SQUASH, dict(T4_PENDING, state="SUCCESS",
                                                                    description="t4-guard [t4-approved]"))):
            rid = "t4_guard_pending" if action == ApprovalActionKind.APPROVE_T4 else "manual_merge_ready"
            rule = ApprovalRuleConfig(rid, actions=(action,), execution_mode=ApprovalExecutionMode.AUTO_ON_ARCH_PASS,
                                      require_ci_green=False, allow_empty_checks=True, require_mergeable=False)
            raw = _pr_dict(statusCheckRollup=[green, guard])
            for case, change, paths, repo in (
                ("empty", {"statusCheckRollup": [guard]}, ["a.py"], "demo"),
                ("failed", {"statusCheckRollup": [dict(green, conclusion="FAILURE"), guard]}, ["a.py"], "demo"),
                ("stop", {"labels": [{"name": "hold"}]}, ["a.py"], "demo"),
                ("no_paths", {}, None, "demo"),
                ("workflow", {}, [".github/workflows/x.yml"], "demo"),
                ("approval", {}, ["src/role_hub/core/pr_approval_policy.py"], "role-hub"),
                ("execution", {}, ["src/role_hub/orchestrator/pr_approval_auto.py"], "role-hub"),
                ("evidence", {}, ["src/role_hub/adapters/architecture_review.py"], "role-hub"),
                ("guard", {}, ["rules/t4_guard.py"], "autopilot-hub"),
                ("risk", {}, ["risk/templates.json"], "autopilot-hub"),
                ("ops", {}, ["plugins/autopilot/references/maintainer-ops.md"], "autopilot-hub"),
            ):
                with self.subTest(case=case, action=action):
                    snap = PrSnapshot.from_github_dict({**raw, **change}, repo=f"haigeerlab/{repo}")
                    result = can_auto_execute_approval(snap, rule, policy, changed_paths=paths, arch_review_passed=True)
                    self.assertFalse(result[0])
            other = PrSnapshot.from_github_dict(raw, repo="haigeerlab/other")
            paths = ["risk/templates.json"]
            self.assertTrue(can_auto_execute_approval(other, rule, policy, changed_paths=paths,
                                                      arch_review_passed=True)[0])

    def test_can_auto_execute_approval_matrix(self) -> None:
        policy = PrApprovalPolicy(enabled=True, allowed_base_refs=frozenset({"main"}))
        t4_rule = ApprovalRuleConfig(
            rule_id="t4_guard_pending",
            actions=(ApprovalActionKind.APPROVE_T4,),
            execution_mode=ApprovalExecutionMode.AUTO_ON_ARCH_PASS,
        )
        merge_rule = ApprovalRuleConfig(
            rule_id="manual_merge_ready",
            actions=(ApprovalActionKind.MERGE_SQUASH,),
            execution_mode=ApprovalExecutionMode.AUTO_ON_ARCH_PASS,
        )
        base_t4_raw = _pr_dict(
            statusCheckRollup=[
                {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
                T4_PENDING,
            ],
        )
        snap_t4 = PrSnapshot.from_github_dict(base_t4_raw)
        self.assertEqual(
            can_auto_execute_approval(
                snap_t4, t4_rule, policy, changed_paths=["pyproject.toml"], arch_review_passed=True
            ),
            (True, "execute", "ok"),
        )
        manual_rule = ApprovalRuleConfig(
            rule_id="t4_guard_pending",
            actions=(ApprovalActionKind.APPROVE_T4,),
            execution_mode=ApprovalExecutionMode.MANUAL,
        )
        self.assertEqual(
            can_auto_execute_approval(
                snap_t4, manual_rule, policy, changed_paths=["a.py"], arch_review_passed=True
            )[1:],
            ("fallback_manual", "manual_mode"),
        )

        t4_cases = (
            ("unverified_t4", {"statusCheckRollup": [dict(T4_PENDING, description=None)]},
             ("wait", "t4_approval_unconfirmed")),
            ("closed", {"state": "CLOSED"}, ("fallback_manual", "pr_not_open")),
            ("draft", {"isDraft": True}, ("fallback_manual", "pr_is_draft")),
            ("fork", {"isCrossRepository": True}, ("fallback_manual", "cross_repository_pr")),
            ("hold", {"labels": ["hold"]}, ("fallback_manual", "ignored_label")),
            ("base", {"baseRefName": "release"}, ("fallback_manual", "base_ref_not_allowed")),
            ("bad_base_sha", {"baseRefOid": "short"}, ("fallback_manual", "invalid_sha")),
            ("changes_req", {"reviewDecision": "CHANGES_REQUESTED"}, ("fallback_manual", "changes_requested")),
            ("auto_merge", {"autoMergeRequest": {"enabledAt": "x"}}, ("fallback_manual", "t4_auto_merge_queued")),
            (
                "ci_running",
                {
                    "statusCheckRollup": [
                        {"name": "ci", "status": "IN_PROGRESS", "conclusion": ""},
                        T4_PENDING,
                    ]
                },
                ("wait", "non_t4_ci:check_in_progress"),
            ),
        )
        for name, overrides, expected in t4_cases:
            with self.subTest(t4_case=name):
                s = PrSnapshot.from_github_dict({**base_t4_raw, **overrides})
                res = can_auto_execute_approval(s, t4_rule, policy, changed_paths=["a.py"], arch_review_passed=True)
                self.assertEqual(res[1:], expected)

        colon_policy = PrApprovalPolicy(enabled=True, allowed_base_refs=frozenset({"bad:ref"}))
        colon_snap = PrSnapshot.from_github_dict({**base_t4_raw, "baseRefName": "bad:ref"})
        self.assertEqual(
            can_auto_execute_approval(
                colon_snap, t4_rule, colon_policy, changed_paths=["a.py"], arch_review_passed=True
            )[1:],
            ("fallback_manual", "invalid_t4_command"),
        )

        notify_rule = ApprovalRuleConfig(
            rule_id="manual_merge_ready",
            actions=(ApprovalActionKind.NOTIFY_ONLY,),
            execution_mode=ApprovalExecutionMode.AUTO_ON_ARCH_PASS,
        )
        merge_cases = (
            ("ok", {}, merge_rule, ["src/app.py"], True, (True, "execute", "ok")),
            ("arch_wait", {}, merge_rule, ["src/app.py"], False, (False, "wait", "arch_review_pending")),
            ("env_block", {}, merge_rule, [".env.local"], True, (False, "fallback_manual", "blocked_path:.env.local")),
            ("bad_action", {}, notify_rule, ["src/app.py"], True, (False, "fallback_manual", "invalid_auto_action")),
            (
                "t4_wait",
                {
                    "statusCheckRollup": [
                        {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
                        T4_PENDING,
                    ]
                },
                merge_rule,
                ["src/app.py"],
                True,
                (False, "wait", "t4_not_explicit_success"),
            ),
            (
                "t4_skipped",
                {
                    "statusCheckRollup": [
                        {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
                        {"name": "autopilot/t4-guard", "status": "COMPLETED", "conclusion": "SKIPPED"},
                    ]
                },
                merge_rule,
                ["src/app.py"],
                True,
                (False, "wait", "t4_not_explicit_success"),
            ),
            (
                "t4_neutral",
                {
                    "statusCheckRollup": [
                        {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
                        {"name": "autopilot/t4-guard", "status": "COMPLETED", "conclusion": "NEUTRAL"},
                    ]
                },
                merge_rule,
                ["src/app.py"],
                True,
                (False, "wait", "t4_not_explicit_success"),
            ),
            (
                "ci_fail",
                {"statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}]},
                merge_rule,
                ["src/app.py"],
                True,
                (False, "wait", "ci:check_conclusion_FAILURE"),
            ),
            (
                "behind",
                {"mergeStateStatus": "BEHIND"},
                merge_rule,
                ["src/app.py"],
                True,
                (False, "wait", "not_mergeable"),
            ),
        )
        for name, overrides, rule, paths, arch_ok, expected in merge_cases:
            with self.subTest(merge_case=name):
                snap = PrSnapshot.from_github_dict(_pr_dict(**overrides))
                self.assertEqual(
                    can_auto_execute_approval(snap, rule, policy, changed_paths=paths, arch_review_passed=arch_ok),
                    expected,
                )

        self.assertTrue(is_t4_explicit_success_check({"context": "autopilot/t4-guard", "state": "SUCCESS"}))
        self.assertFalse(is_t4_explicit_success_check({"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}))

        only_ci_snap = PrSnapshot.from_github_dict(
            _pr_dict(statusCheckRollup=[{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}])
        )
        t4_enabled_policy = PrApprovalPolicy(
            enabled=True,
            allowed_base_refs=frozenset({"main"}),
            rules=(
                ApprovalRuleConfig(rule_id="t4_guard_pending", actions=(ApprovalActionKind.APPROVE_T4,)),
                merge_rule,
            ),
        )
        self.assertEqual(
            can_auto_execute_approval(
                only_ci_snap, merge_rule, t4_enabled_policy, changed_paths=["src/app.py"], arch_review_passed=True
            ),
            (False, "wait", "t4_check_missing"),
        )
        self.assertEqual(
            can_auto_execute_approval(
                only_ci_snap, merge_rule, policy, changed_paths=["src/app.py"], arch_review_passed=True
            ),
            (True, "execute", "ok"),
        )
