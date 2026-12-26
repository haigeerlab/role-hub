"""L1 unit tests for declarative PR approval rules, parser, and watermark helpers."""

from __future__ import annotations

import unittest

from role_hub.core.pr_approvals import (
    ApprovalActionKind,
    ApprovalRuleConfig,
    PrApprovalPolicy,
    PrSnapshot,
    evaluate_ci_green,
    evaluate_pr_approvals,
    filter_notified_watermark,
    is_t4_incomplete_check,
    is_t4_pending_check,
    parse_iso_utc_ts,
    parse_pr_approval_policy,
    update_ready_since_map,
)

SHA_A = "a" * 40
SHA_B = "b" * 40


def _green_checks() -> list[dict[str, object]]:
    return [
        {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
        {"name": "optional", "status": "COMPLETED", "conclusion": "SKIPPED"},
        {"context": "autopilot/t4-guard", "state": "SUCCESS"},
    ]


def _pr_dict(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "number": 42,
        "title": "T3 update AGENTS",
        "url": "https://example.invalid/pr/42",
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefOid": SHA_A,
        "autoMergeRequest": None,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "",
        "labels": [],
        "createdAt": "2026-12-22T00:00:00Z",
        "updatedAt": "2026-12-22T00:05:00Z",
        "isCrossRepository": False,
        "statusCheckRollup": _green_checks(),
    }
    base.update(overrides)
    return base


class TestCorePrApprovals(unittest.TestCase):
    def test_parse_iso_utc_ts_python310_z_safe(self) -> None:
        ts_z = parse_iso_utc_ts("2026-12-22T00:00:00Z")
        ts_off = parse_iso_utc_ts("2026-12-22T00:00:00+00:00")
        ts_naive = parse_iso_utc_ts("2026-12-22T00:00:00")
        self.assertIsNotNone(ts_z)
        self.assertEqual(ts_z, ts_off)
        self.assertEqual(ts_z, ts_naive)
        self.assertIsNone(parse_iso_utc_ts(None))
        self.assertIsNone(parse_iso_utc_ts("  "))
        self.assertIsNone(parse_iso_utc_ts("not-a-timestamp"))

    def test_snapshot_normalization(self) -> None:
        snap = PrSnapshot.from_github_dict(
            {
                "number": 7,
                "labels": [{"name": "ui-review"}, "needs-approval", "", {"name": " "}],
                "statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}, "bad"],
                "autoMergeRequest": {"enabledAt": "2026-12-22T00:00:00Z"},
            },
            repo="haigeerlab/demo",
        )
        self.assertEqual(snap.url, "https://github.com/haigeerlab/demo/pull/7")
        self.assertEqual(snap.state, "OPEN")
        self.assertEqual(snap.labels, frozenset({"ui-review", "needs-approval"}))
        self.assertTrue(snap.has_auto_merge)
        self.assertEqual(len(snap.checks), 1)

    def test_t4_requires_current_positive_commit_status(self) -> None:
        policy = PrApprovalPolicy.default_ai_collab()
        pending = {
            "context": "autopilot/t4-guard", "state": "PENDING",
            "description": "请评论 /t4-approve main:aaaaaaaaaaaa 放行 [t4-approval-required]",
        }
        check = {"name": "t4-guard / t4-guard", "status": "COMPLETED", "conclusion": "SUCCESS"}

        def matches(checks):
            snap = PrSnapshot.from_github_dict(_pr_dict(statusCheckRollup=checks))
            return evaluate_pr_approvals(snap, policy, now_ts=2000, ignore_grace_period=True).matches

        self.assertEqual(matches([check, pending])[0].actions, (ApprovalActionKind.APPROVE_T4,))
        for checks in (
            [dict(pending, state="FAILURE")], [dict(pending, state="ERROR")],
            [dict(pending, description="待白名单审批人 Approve [t4-approval-required]")],
            [dict(pending, description="请评论 /t4-approve main:bbbbbbbbbbbb 放行 [t4-approval-required]")],
            [dict(pending, description="请评论 /t4-approve other:aaaaaaaaaaaa 放行 [t4-approval-required]")],
            [dict(pending, description=None)], [dict(pending, description="审批 /t4-approve main:aaaaaaaaaaaa")],
            [dict(pending, context="other/t4-guard")], [dict(pending, state="ACTION_REQUIRED")],
            [dict(pending, status="COMPLETED", conclusion="SUCCESS")], [dict(pending, state="SUCCESS")],
            [check], [pending, dict(check, conclusion="FAILURE")], [pending, dict(check, status="IN_PROGRESS")],
            [pending, dict(pending, state="SUCCESS")], [dict(check, conclusion="SKIPPED")],
            [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        ):
            with self.subTest(checks=checks):
                self.assertEqual(matches(checks), ())

    def test_t4_check_helpers(self) -> None:
        self.assertFalse(is_t4_pending_check({"name": "ci", "conclusion": "FAILURE"}))
        self.assertFalse(is_t4_pending_check({"context": "autopilot/t4-guard", "state": "PENDING"}))
        self.assertFalse(is_t4_pending_check({"name": "t4_guard", "conclusion": "ACTION_REQUIRED"}))
        self.assertFalse(
            is_t4_pending_check({"context": "autopilot/t4-guard", "state": "ERROR", "description": "run /t4-approve"})
        )
        self.assertFalse(is_t4_pending_check({"context": "autopilot/t4-guard", "state": "SUCCESS"}))

        self.assertFalse(is_t4_incomplete_check({"name": "ci", "status": "QUEUED"}))
        self.assertFalse(is_t4_incomplete_check({"context": "autopilot/t4-guard", "state": "SUCCESS"}))
        self.assertTrue(is_t4_incomplete_check({"name": "t4-guard", "status": "QUEUED"}))
        self.assertTrue(is_t4_incomplete_check({"name": "t4-guard", "status": "IN_PROGRESS"}))
        self.assertTrue(is_t4_incomplete_check({"context": "autopilot/t4-guard"}))

    def test_evaluate_ci_green_matrix(self) -> None:
        self.assertEqual(evaluate_ci_green(()), (False, "no_checks"))
        self.assertEqual(evaluate_ci_green((), allow_empty_checks=True), (True, "no_checks_allowed"))
        self.assertEqual(
            evaluate_ci_green(({"name": "s", "status": "COMPLETED", "conclusion": "SKIPPED"},)),
            (False, "no_real_success"),
        )
        self.assertEqual(
            evaluate_ci_green(({"name": "c", "status": "IN_PROGRESS", "conclusion": ""},)),
            (False, "check_in_progress"),
        )
        self.assertEqual(
            evaluate_ci_green(({"name": "c", "status": "COMPLETED", "conclusion": "FAILURE"},)),
            (False, "check_conclusion_FAILURE"),
        )
        self.assertEqual(
            evaluate_ci_green(({"name": "c", "status": "COMPLETED", "conclusion": ""},)),
            (False, "check_conclusion_empty"),
        )
        self.assertEqual(
            evaluate_ci_green(({"context": "legacy", "state": "EXPECTED"},)),
            (False, "status_state_EXPECTED"),
        )
        self.assertEqual(
            evaluate_ci_green(({"context": "legacy"},)),
            (False, "status_state_empty"),
        )
        ok, detail = evaluate_ci_green(tuple(_green_checks()))
        self.assertTrue(ok)
        self.assertEqual(detail, "2_passed")

    def test_parse_policy_valid_and_rejects_invalid(self) -> None:
        self.assertFalse(parse_pr_approval_policy({}, staging_branch="main").enabled)
        self.assertFalse(parse_pr_approval_policy({"pr_approvals": None}, staging_branch="main").enabled)
        disabled = parse_pr_approval_policy(
            {"pr_approvals": {"enabled": False}},
            staging_branch="main",
        )
        self.assertFalse(disabled.enabled)

        default_enabled = parse_pr_approval_policy({"pr_approvals": {"enabled": True}}, staging_branch="develop")
        self.assertTrue(default_enabled.enabled)
        self.assertEqual(default_enabled.allowed_base_refs, frozenset({"develop"}))
        self.assertEqual([r.rule_id for r in default_enabled.rules], ["t4_guard_pending", "manual_merge_ready"])

        custom = parse_pr_approval_policy(
            {
                "pr_approvals": {
                    "enabled": True,
                    "grace_period_sec": 60,
                    "ignore_labels": ["hold"],
                    "allowed_base_refs": ["main", "release"],
                    "delete_branch_on_merge": False,
                    "confirm_before_merge": False,
                    "rules": [
                        {"id": "t4_guard_pending", "actions": ["approve_t4", "approve_t4"]},
                        {"id": "manual_merge_ready", "actions": ["merge_squash"], "grace_period_sec": 0},
                        {"id": "label_required", "labels": ["ui-review"], "actions": ["notify_only"]},
                    ],
                }
            },
            staging_branch="main",
        )
        self.assertEqual(custom.grace_period_sec, 60)
        self.assertEqual(custom.ignore_labels, frozenset({"hold"}))
        self.assertEqual(custom.rules[0].actions, (ApprovalActionKind.APPROVE_T4,))
        self.assertEqual(custom.rules[1].grace_period_sec, 0)
        self.assertEqual(custom.rules[2].labels, ("ui-review",))

        invalid_cases: list[tuple[str, dict[str, object]]] = [
            ("legacy_watch_t4", {"watch_t4_prs": True}),
            ("not_mapping", {"pr_approvals": []}),
            ("unknown_key", {"pr_approvals": {"foo": 1}}),
            ("bad_bool", {"pr_approvals": {"enabled": "false"}}),
            ("bad_grace", {"pr_approvals": {"grace_period_sec": -1}}),
            ("bad_grace_bool", {"pr_approvals": {"grace_period_sec": True}}),
            ("bad_ignore_labels", {"pr_approvals": {"ignore_labels": "hold"}}),
            ("bad_ignore_entry", {"pr_approvals": {"ignore_labels": ["  "]}}),
            ("empty_base_refs", {"pr_approvals": {"allowed_base_refs": []}}),
            ("bad_rules_type", {"pr_approvals": {"rules": {}}}),
            ("rule_not_dict", {"pr_approvals": {"rules": ["x"]}}),
            (
                "unknown_rule_key",
                {"pr_approvals": {"rules": [{"id": "t4_guard_pending", "actions": ["approve_t4"], "x": 1}]}},
            ),
            ("unknown_rule_id", {"pr_approvals": {"rules": [{"id": "nope", "actions": ["notify_only"]}]}}),
            (
                "dup_rule_id",
                {
                    "pr_approvals": {
                        "rules": [
                            {"id": "t4_guard_pending", "actions": ["approve_t4"]},
                            {"id": "t4_guard_pending", "actions": ["notify_only"]},
                        ]
                    }
                },
            ),
            ("unknown_action", {"pr_approvals": {"rules": [{"id": "manual_merge_ready", "actions": ["nuke"]}]}}),
            ("empty_actions", {"pr_approvals": {"rules": [{"id": "manual_merge_ready", "actions": []}]}}),
            (
                "t4_forbids_merge",
                {"pr_approvals": {"rules": [{"id": "t4_guard_pending", "actions": ["merge_squash"]}]}},
            ),
            (
                "manual_forbids_t4",
                {"pr_approvals": {"rules": [{"id": "manual_merge_ready", "actions": ["approve_t4"]}]}},
            ),
            (
                "label_needs_labels",
                {"pr_approvals": {"rules": [{"id": "label_required", "actions": ["notify_only"]}]}},
            ),
            (
                "bad_rule_grace",
                {
                    "pr_approvals": {
                        "rules": [
                            {
                                "id": "manual_merge_ready",
                                "actions": ["merge_squash"],
                                "grace_period_sec": 999999,
                            }
                        ]
                    }
                },
            ),
        ]
        for name, cfg in invalid_cases:
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    parse_pr_approval_policy(cfg, staging_branch="main")

    def test_evaluate_rules_grace_suppression_and_base_ref_downgrade(self) -> None:
        policy = PrApprovalPolicy.default_ai_collab("main")
        snap = PrSnapshot.from_github_dict(_pr_dict())

        # Disabled policy emits nothing
        self.assertEqual(evaluate_pr_approvals(snap, PrApprovalPolicy(enabled=False), now_ts=1000).matches, ())

        # First observation records ready key without firing
        res1 = evaluate_pr_approvals(snap, policy, now_ts=1000, ready_since={})
        self.assertEqual(res1.matches, ())
        ready_key = f"42:manual_merge_ready:{SHA_A}"
        self.assertEqual(res1.active_ready_keys, frozenset({ready_key}))

        # Still inside 180s grace window
        res2 = evaluate_pr_approvals(snap, policy, now_ts=1179, ready_since={ready_key: 1000})
        self.assertEqual(res2.matches, ())

        # Grace window satisfied -> fires manual_merge_ready with merge_squash
        res3 = evaluate_pr_approvals(snap, policy, now_ts=1180, ready_since={ready_key: 1000})
        self.assertEqual(len(res3.matches), 1)
        self.assertEqual(res3.matches[0].rule_id, "manual_merge_ready")
        self.assertEqual(res3.matches[0].actions, (ApprovalActionKind.MERGE_SQUASH,))

        # Non-whitelisted base_ref downgrades merge action to notify_only
        other_base = PrSnapshot.from_github_dict(_pr_dict(baseRefName="release/prod"))
        res_base = evaluate_pr_approvals(other_base, policy, now_ts=2000, ignore_grace_period=True)
        self.assertEqual(res_base.matches[0].actions, (ApprovalActionKind.NOTIFY_ONLY,))

        # Blockers suppress manual_merge_ready cleanly
        for name, overrides in (
            ("closed", {"state": "CLOSED"}),
            ("draft", {"isDraft": True}),
            ("auto_merge", {"autoMergeRequest": {"enabledAt": "2026-12-22T00:00:00Z"}}),
            ("ignore_label", {"labels": [{"name": "wip"}]}),
            (
                "t4_queued_race",
                {
                    "statusCheckRollup": [
                        {"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"},
                        {"name": "t4-guard", "status": "QUEUED"},
                    ]
                },
            ),
            ("ci_red", {"statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}]}),
            ("conflicting", {"mergeable": "CONFLICTING"}),
            ("dirty_state", {"mergeStateStatus": "DIRTY"}),
            ("unknown_state", {"mergeStateStatus": "UNKNOWN"}),
            ("changes_requested", {"reviewDecision": "CHANGES_REQUESTED"}),
        ):
            with self.subTest(blocker=name):
                blocked = PrSnapshot.from_github_dict(_pr_dict(**overrides))
                ev = evaluate_pr_approvals(blocked, policy, now_ts=2000, ignore_grace_period=True)
                self.assertEqual(ev.matches, ())
                self.assertEqual(ev.active_ready_keys, frozenset())

        # t4_guard_pending suppresses manual_merge_ready even if enabled with require_ci_green=False
        both_policy = PrApprovalPolicy(
            enabled=True,
            allowed_base_refs=frozenset({"main"}),
            rules=(
                ApprovalRuleConfig(rule_id="t4_guard_pending", actions=(ApprovalActionKind.APPROVE_T4,)),
                ApprovalRuleConfig(
                    rule_id="manual_merge_ready",
                    actions=(ApprovalActionKind.MERGE_SQUASH,),
                    require_ci_green=False,
                    require_mergeable=False,
                ),
                ApprovalRuleConfig(
                    rule_id="label_required",
                    actions=(ApprovalActionKind.NOTIFY_ONLY,),
                    labels=("ui-review",),
                    require_ci_green=True,
                ),
                ApprovalRuleConfig(rule_id="manual_merge_ready", enabled=False),
            ),
        )
        t4_snap = PrSnapshot.from_github_dict(
            _pr_dict(
                labels=["ui-review"],
                statusCheckRollup=[{
                    "context": "autopilot/t4-guard", "state": "PENDING",
                    "description": "请评论 /t4-approve main:aaaaaaaaaaaa 放行 [t4-approval-required]",
                }],
            )
        )
        ev_t4 = evaluate_pr_approvals(t4_snap, both_policy, now_ts=2000, ignore_grace_period=True)
        self.assertEqual([m.rule_id for m in ev_t4.matches], ["t4_guard_pending"])

        # Bad PR number from untrusted JSON falls back safely to 0 (no crash)
        bad_num = PrSnapshot.from_github_dict({"number": "not-an-int"})
        self.assertEqual(bad_num.number, 0)
        # t4_guard_pending MUST NOT be silenced by autoMergeRequest or ignore_labels
        t4_with_auto_and_hold = PrSnapshot.from_github_dict(
            _pr_dict(
                autoMergeRequest={"enabledAt": "2026-12-22T00:00:00Z"},
                labels=["hold"],
                statusCheckRollup=[{
                    "context": "autopilot/t4-guard", "state": "PENDING",
                    "description": "请评论 /t4-approve main:aaaaaaaaaaaa 放行 [t4-approval-required]",
                }],
            )
        )
        ev_t4_hold = evaluate_pr_approvals(t4_with_auto_and_hold, both_policy, now_ts=2000, ignore_grace_period=True)
        self.assertEqual([m.rule_id for m in ev_t4_hold.matches], ["t4_guard_pending"])

        # label_required triggers when label matches and CI green; skips when label missing or ignore label present
        lbl_policy = PrApprovalPolicy(
            enabled=True,
            allowed_base_refs=frozenset({"main"}),
            rules=(
                ApprovalRuleConfig(
                    rule_id="label_required",
                    actions=(ApprovalActionKind.NOTIFY_ONLY,),
                    labels=("ui-review",),
                    require_ci_green=True,
                ),
            ),
        )
        self.assertEqual(evaluate_pr_approvals(snap, lbl_policy, now_ts=2000).matches, ())
        lbl_draft = PrSnapshot.from_github_dict(_pr_dict(isDraft=True, labels=["ui-review"]))
        self.assertEqual(evaluate_pr_approvals(lbl_draft, lbl_policy, now_ts=2000).matches, ())
        lbl_hold = PrSnapshot.from_github_dict(_pr_dict(labels=["ui-review", "hold"]))
        self.assertEqual(evaluate_pr_approvals(lbl_hold, lbl_policy, now_ts=2000).matches, ())
        lbl_red = PrSnapshot.from_github_dict(
            _pr_dict(
                labels=["ui-review"],
                statusCheckRollup=[{"name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}],
            )
        )
        self.assertEqual(evaluate_pr_approvals(lbl_red, lbl_policy, now_ts=2000).matches, ())
        lbl_ok = PrSnapshot.from_github_dict(_pr_dict(labels=["ui-review"]))
        self.assertEqual(evaluate_pr_approvals(lbl_ok, lbl_policy, now_ts=2000).matches[0].rule_id, "label_required")

    def test_watermark_helpers(self) -> None:
        kept = filter_notified_watermark({"old": 100, "fresh": 950}, now_ts=1000, retention_sec=100)
        self.assertEqual(kept, {"fresh": 950})
        updated = update_ready_since_map({"a": 10, "dropped": 5}, frozenset({"a", "b"}), now_ts=100)
        self.assertEqual(updated, {"a": 10, "b": 100})
