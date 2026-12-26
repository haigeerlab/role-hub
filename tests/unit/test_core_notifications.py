"""L1 unit tests for notification tiers, routing, truncation, and card formatters."""

from __future__ import annotations

import unittest

from role_hub.core.notifications import (
    NotificationTarget,
    NotificationTier,
    compute_business_hash,
    compute_card_hash,
    derive_next_handoff_roles,
    escape_html,
    extract_issue_numbers_from_text,
    format_active_dashboard_card,
    format_assets_dashboard_card,
    format_handoff_reminder_html_card,
    format_issue_completed_html_card,
    format_issue_status_card,
    format_new_issue_card,
    format_new_issue_html_card,
    format_new_issues_batch_card,
    format_pr_approval_card,
    format_pr_approval_html_card,
    format_release_card,
    format_release_html_card,
    is_silent_tier,
    is_t4_pending_check,
    resolve_notification_thread,
    should_emit_health_alert,
    truncate_html_lines,
    truncate_tg_message,
)
from role_hub.core.parsers import format_t4_approval_command


class TestCoreNotifications(unittest.TestCase):
    def test_is_silent_tier(self) -> None:
        self.assertFalse(is_silent_tier(NotificationTier.P0_URGENT))
        self.assertTrue(is_silent_tier(NotificationTier.P1_SUMMARY))
        self.assertTrue(is_silent_tier(NotificationTier.P2_CARD_UPDATE))
        self.assertFalse(is_silent_tier(NotificationTier.P3_SUPPRESSED))

    def test_resolve_notification_thread_fallbacks(self) -> None:
        self.assertEqual(
            resolve_notification_thread(
                target=NotificationTarget.EXPLICIT,
                explicit_thread_id=7,
                default_thread_id=10,
                announce_thread_id=1,
                ops_thread_id=99,
            ),
            7,
        )
        self.assertEqual(
            resolve_notification_thread(
                target=NotificationTarget.EXPLICIT,
                explicit_thread_id=None,
                default_thread_id=10,
                announce_thread_id=1,
                ops_thread_id=99,
            ),
            10,
        )
        self.assertEqual(
            resolve_notification_thread(
                target=NotificationTarget.ANNOUNCE,
                explicit_thread_id=None,
                default_thread_id=10,
                announce_thread_id=1,
                ops_thread_id=99,
            ),
            1,
        )
        self.assertEqual(
            resolve_notification_thread(
                target=NotificationTarget.ANNOUNCE,
                explicit_thread_id=None,
                default_thread_id=10,
                announce_thread_id=None,
                ops_thread_id=99,
            ),
            10,
        )
        self.assertEqual(
            resolve_notification_thread(
                target=NotificationTarget.OPS,
                explicit_thread_id=None,
                default_thread_id=10,
                announce_thread_id=1,
                ops_thread_id=99,
            ),
            99,
        )
        self.assertEqual(
            resolve_notification_thread(
                target=NotificationTarget.OPS,
                explicit_thread_id=None,
                default_thread_id=10,
                announce_thread_id=1,
                ops_thread_id=None,
            ),
            1,
        )
        self.assertEqual(
            resolve_notification_thread(
                target=NotificationTarget.OPS,
                explicit_thread_id=None,
                default_thread_id=10,
                announce_thread_id=None,
                ops_thread_id=None,
            ),
            10,
        )
        self.assertEqual(
            resolve_notification_thread(
                target=NotificationTarget.PROJECT,
                explicit_thread_id=7,
                default_thread_id=10,
                announce_thread_id=1,
                ops_thread_id=99,
            ),
            10,
        )

    def test_truncate_tg_message(self) -> None:
        short = "hello\nworld"
        self.assertEqual(truncate_tg_message(short, max_chars=50, max_lines=5), short)

        too_many_lines = "\n".join(f"line-{i}" for i in range(15))
        res_lines = truncate_tg_message(too_many_lines, max_chars=600, max_lines=4, detail_url="https://example.invalid/1")
        self.assertIn("line-3", res_lines)
        self.assertNotIn("line-4", res_lines)
        self.assertIn("🔗 详情：https://example.invalid/1", res_lines)

        long_chars = "a" * 100
        res_chars = truncate_tg_message(long_chars, max_chars=40, max_lines=10)
        self.assertTrue(res_chars.endswith("…"))
        self.assertLessEqual(len(res_chars), 40)

        with_url_in_body = "header https://example.invalid/x " + ("z" * 100)
        res_url_dup = truncate_tg_message(
            with_url_in_body, max_chars=60, max_lines=10, detail_url="https://example.invalid/x"
        )
        self.assertEqual(res_url_dup.count("https://example.invalid/x"), 1)
        self.assertTrue(res_url_dup.endswith("…"))

    def test_extract_issue_numbers_from_text(self) -> None:
        text = "Fixes #12, Refs #7, duplicate #12, ignore #0, URL https://a.b/p#99, also PR #30."
        self.assertEqual(extract_issue_numbers_from_text(text), [12, 7, 30])
        self.assertEqual(extract_issue_numbers_from_text("no refs here"), [])

    def test_compute_card_hash(self) -> None:
        h1 = compute_card_hash("abc")
        h2 = compute_card_hash("abc")
        h3 = compute_card_hash("abd")
        self.assertEqual(len(h1), 16)
        self.assertEqual(h1, h2)
        self.assertNotEqual(h1, h3)

    def test_should_emit_health_alert(self) -> None:
        self.assertEqual(
            should_emit_health_alert(
                prev_ok=True,
                current_ok=False,
                prev_error_code=None,
                current_error_code="ERR_AGY_OFFLINE",
                last_alert_ts=0,
                now_ts=100,
            ),
            (True, "alert"),
        )
        self.assertEqual(
            should_emit_health_alert(
                prev_ok=False,
                current_ok=False,
                prev_error_code="ERR_AGY_OFFLINE",
                current_error_code="ERR_AGY_OFFLINE",
                last_alert_ts=100,
                now_ts=500,
                cooldown_sec=1800,
            ),
            (False, "cooldown"),
        )
        self.assertEqual(
            should_emit_health_alert(
                prev_ok=False,
                current_ok=False,
                prev_error_code="ERR_AGY_OFFLINE",
                current_error_code="ERR_QUOTA_EXCEEDED",
                last_alert_ts=100,
                now_ts=200,
                cooldown_sec=1800,
            ),
            (True, "alert"),
        )
        self.assertEqual(
            should_emit_health_alert(
                prev_ok=False,
                current_ok=False,
                prev_error_code="ERR_AGY_OFFLINE",
                current_error_code="ERR_AGY_OFFLINE",
                last_alert_ts=100,
                now_ts=2000,
                cooldown_sec=1800,
            ),
            (True, "alert"),
        )
        self.assertEqual(
            should_emit_health_alert(
                prev_ok=False,
                current_ok=True,
                prev_error_code="ERR_AGY_OFFLINE",
                current_error_code=None,
                last_alert_ts=100,
                now_ts=500,
            ),
            (True, "recovered"),
        )
        self.assertEqual(
            should_emit_health_alert(
                prev_ok=True,
                current_ok=True,
                prev_error_code=None,
                current_error_code=None,
                last_alert_ts=0,
                now_ts=500,
            ),
            (False, "healthy"),
        )

    def test_is_t4_pending_check(self) -> None:
        self.assertFalse(is_t4_pending_check({"name": "ci", "conclusion": "FAILURE"}))
        self.assertFalse(is_t4_pending_check({"context": "autopilot/t4-guard", "state": "PENDING"}))
        for description in ("请评论 /t4-approve main:aaaaaaaaaaaa 放行", "待白名单审批人 Approve"):
            self.assertTrue(is_t4_pending_check({
                "context": "autopilot/t4-guard", "state": "PENDING",
                "description": f"{description} [t4-approval-required]",
            }))
        self.assertFalse(is_t4_pending_check({"name": "t4_guard", "conclusion": "ACTION_REQUIRED"}))
        self.assertFalse(is_t4_pending_check({"context": "t4-guard", "status": "pending"}))
        self.assertFalse(
            is_t4_pending_check({"context": "autopilot/t4-guard", "state": "ERROR", "description": "run /t4-approve"})
        )
        self.assertFalse(is_t4_pending_check({"context": "autopilot/t4-guard", "state": "SUCCESS"}))
        self.assertFalse(
            is_t4_pending_check({"context": "autopilot/t4-guard", "state": "SUCCESS", "description": "/t4-approve"})
        )

    def test_card_formatters(self) -> None:
        issues = [(i, f"Issue {i}") for i in range(1, 8)]
        rel_card = format_release_card(
            "arch-harness", "v0.4.1", "Hotfix Release", "https://example.invalid/rel", issues
        )
        self.assertIn("【arch-harness · 发版】v0.4.1 — Hotfix Release", rel_card)
        self.assertIn("• #1 Issue 1", rel_card)
        self.assertIn("• …及其他 2 项", rel_card)
        self.assertIn("https://example.invalid/rel", rel_card)

        rel_no_issue = format_release_card(
            "role-hub", "v0.2.0", "v0.2.0", "https://example.invalid/r2", [], notes_excerpt="Noise control\nLine 2"
        )
        self.assertNotIn("— v0.2.0", rel_no_issue)
        self.assertIn("• Noise control", rel_no_issue)

        rel_bare_id = format_release_card("role-hub", "v0.2.1", "", "", [(9, "")])
        self.assertIn("• #9", rel_bare_id)

        iss_card = format_new_issue_card(
            "role-hub",
            15,
            "Add noise funnel",
            ["needs:qa", "ui-change"],
            "https://example.invalid/i/15",
            author="alice",
        )
        self.assertIn("🆕【role-hub · 新工单】#15 Add noise funnel", iss_card)
        self.assertIn("发起：alice", iss_card)
        self.assertIn("标签：needs:qa, ui-change", iss_card)

        batch_card = format_new_issues_batch_card(
            "role-hub",
            [(i, f"Bug {i}", f"https://example.invalid/{i}") for i in range(1, 7)],
            "https://example.invalid/issues",
        )
        self.assertIn("新增 6 条工单", batch_card)
        self.assertIn("• …及其他 1 项", batch_card)

        t4_card = format_pr_approval_card(
            "autopilot-hub", 172, "Adjust workflow", "https://example.invalid/pr/172",
            reason_title="触发 T4 门禁",
            head_sha="abcdef1234567890" * 2 + "abcdef12", base_ref="main",
            rule_id="t4_guard_pending",
        )
        self.assertIn("🔔【autopilot-hub · 待拍板】PR #172", t4_card)
        self.assertIn("/t4-approve main:abcdef123456", t4_card)
        t4_no_sha = format_pr_approval_card(
            "autopilot-hub", 173, "", "", reason_title="触发 T4 门禁", rule_id="t4_guard_pending",
        )
        self.assertIn("请在 GitHub 核验", t4_no_sha)
        self.assertNotIn("/t4-approve", t4_no_sha)
        manual_plain = format_pr_approval_card(
            "role-hub", 174, "T3 doc", "https://example.invalid/pr/174",
            reason_title="非自动合并 PR 已就绪", head_sha="a" * 40, base_ref="main", rule_id="manual_merge_ready",
        )
        self.assertIn("目标：main ← aaaaaaaaaaaa", manual_plain)
        manual_base_only = format_pr_approval_card(
            "role-hub", 175, "T3 doc", "", reason_title="非自动合并 PR 已就绪", base_ref="main",
        )
        self.assertIn("目标：main", manual_base_only)

        status_card = format_issue_status_card(
            "role-hub",
            22,
            "TG Status Card",
            "stage:in-staging",
            {"arch": "PASS", "design": "STALE", "qa": "PENDING", "sec": "FAIL"},
            1,
            "https://example.invalid/i/22",
        )
        self.assertIn("📌【role-hub · #22】TG Status Card", status_card)
        self.assertIn("arch✅", status_card)
        self.assertIn("design⚠️", status_card)
        self.assertIn("qa⏳", status_card)
        self.assertIn("sec❌", status_card)

    def test_html_helpers_and_handoff_derivation(self) -> None:
        self.assertEqual(escape_html("<a & \"b\">"), "&lt;a &amp; &quot;b&quot;&gt;")
        self.assertEqual(compute_business_hash({"b": 1, "a": 2}), compute_business_hash({"a": 2, "b": 1}))

        short = truncate_html_lines(["H"], ["B"], expandable_title="T", expandable_lines=["E"], max_chars=200)
        self.assertIn("<blockquote expandable>T\nE</blockquote>", short)

        trimmed = truncate_html_lines(
            ["H"],
            [f"body-{i}" for i in range(10)],
            expandable_title="T",
            expandable_lines=[f"exp-{i}" for i in range(20)],
            footer_lines=["F"],
            max_chars=120,
            overflow_url="https://example.invalid/all",
        )
        self.assertLessEqual(len(trimmed), 120)
        self.assertIn("查看全部", trimmed)

        hard_cut = truncate_html_lines(["X" * 200], [], max_chars=50)
        self.assertLessEqual(len(hard_cut), 50)
        self.assertTrue(hard_cut.endswith("…"))

        self.assertEqual(derive_next_handoff_roles({"stage:changes-requested"}), ["developer"])
        self.assertEqual(
            derive_next_handoff_roles({"stage:prep", "ui-change", "needs:arch"}),
            ["designer", "architect"],
        )
        self.assertEqual(derive_next_handoff_roles({"stage:prep"}), ["developer"])
        self.assertEqual(
            derive_next_handoff_roles({"stage:in-staging", "ui-change", "needs:security", "needs:qa"}),
            ["designer", "security", "qa"],
        )
        self.assertEqual(derive_next_handoff_roles({"stage:in-staging", "signoff:qa"}), ["qa"])
        self.assertEqual(derive_next_handoff_roles({"stage:in-dev", "needs:arch"}), ["architect"])
        self.assertEqual(derive_next_handoff_roles({"stage:in-dev"}), ["developer"])
        self.assertEqual(
            derive_next_handoff_roles({"ui-change", "needs:arch", "needs:security", "needs:qa"}),
            ["designer", "architect", "security", "qa"],
        )
        self.assertEqual(derive_next_handoff_roles(set()), ["product"])

    def test_pinned_dashboards_and_html_event_cards(self) -> None:
        repos = [
            {"project_id": "role-hub", "version": "v0.1.0", "healthy": True, "description": "TG gateway"},
            {"project_id": "pilot", "version": "", "healthy": False, "description": ""},
        ]
        commits = [
            {"project_id": "role-hub", "sha": "abcdef123456", "title": "feat: <cards>", "date": "2026-12-22"}
        ]
        assets_html, assets_hash, assets_mk = format_assets_dashboard_card(
            repos, commits, project_url="https://example.invalid/proj"
        )
        self.assertIn("sha:unknown", assets_html)
        self.assertIn("&lt;cards&gt;", assets_html)
        self.assertEqual(len(assets_hash), 16)
        self.assertEqual(assets_mk["inline_keyboard"][0][1]["url"], "https://example.invalid/proj")

        # Dynamic updated_hhmm MUST NOT change business_hash; child with listed parent_ref is deduped
        issues = [
            {
                "ref": "arch-harness#29",
                "title": "Unify codes",
                "handoff_roles": ["architect"],
                "sub_summary": "0/2",
                "is_cross_repo": True,
            },
            {
                "ref": "role-hub#44",
                "title": "Consume codes",
                "parent_ref": "arch-harness#29",
                "handoff_roles": ["developer"],
            },
        ]
        act_html1, act_h1, act_mk1 = format_active_dashboard_card(
            [{"project_id": "autopilot-hub", "pr_number": 175, "title": "T4 rule"}],
            [{"project_id": "role-hub", "issue_id": 39, "pair_key": "designer:developer"}],
            issues,
            agy_ok=True,
            repo_count=2,
            active_workers=1,
            paused=False,
            updated_hhmm="10:00",
            stale_note="role-hub delayed",
        )
        act_html2, act_h2, _ = format_active_dashboard_card(
            [{"project_id": "autopilot-hub", "pr_number": 175, "title": "T4 rule"}],
            [{"project_id": "role-hub", "issue_id": 39, "pair_key": "designer:developer"}],
            issues,
            agy_ok=True,
            repo_count=2,
            active_workers=1,
            paused=False,
            updated_hhmm="10:59",
            stale_note="role-hub delayed",
        )
        self.assertEqual(act_h1, act_h2)
        self.assertIn("变更于 10:00", act_html1)
        self.assertIn("变更于 10:59", act_html2)
        self.assertIn("活跃需求（1", act_html1)
        self.assertNotIn("role-hub#44", act_html1)
        self.assertIn("⏸ 暂停派发", act_mk1["inline_keyboard"][0][1]["text"])

        empty_html, _, empty_mk = format_active_dashboard_card(
            [], [], [], agy_ok=False, repo_count=1, active_workers=0, paused=True
        )
        self.assertIn("agy 离线", empty_html)
        self.assertIn("▶️ 恢复派发", empty_mk["inline_keyboard"][0][1]["text"])

        rel_html, rel_mk = format_release_html_card(
            "arch-harness", "v0.4.1", "Fix", "https://example.invalid/rel", [(1, "A"), (2, "B"), (3, "C"),
            (4, "D"), (5, "E"), (6, "F")],
        )
        self.assertIn("【arch-harness · 发版】v0.4.1", rel_html)
        self.assertIn("及其他 1 项", rel_html)
        assert rel_mk is not None
        rel_note, _ = format_release_html_card("role-hub", "v0.2.0", "v0.2.0", "", [], notes_excerpt="Hello\nWorld")
        self.assertIn("Hello", rel_note)

        iss_html, _ = format_new_issue_html_card(
            "role-hub", 15, "New card", ["ui-change"], "https://example.invalid/i/15",
            author="alice", handoff_roles=["designer"],
        )
        self.assertIn("【role-hub · 新工单】#15 New card", iss_html)
        self.assertIn("@设计师", iss_html)

        comp_html, _ = format_issue_completed_html_card(
            "arch-harness", 29, "Done", summary="line1\nline2",
            sub_issues=["arch-harness#30", "role-hub#44"], url="https://example.invalid/i/29",
        )
        self.assertIn("【需求已完成】arch-harness#29 Done", comp_html)
        self.assertIn("arch-harness#30", comp_html)

        handoff_html, handoff_mk = format_handoff_reminder_html_card(
            "role-hub", 41, "Cards", from_role="designer", to_roles=["product", "architect"],
            note="check tokens", url="https://example.invalid/i/41",
            buttons=[[{"text": "▶️ 启动产品评审", "callback_data": "act:cb_1"}]],
        )
        self.assertIn("仅提醒未启动", handoff_html)
        assert handoff_mk is not None
        self.assertEqual(len(handoff_mk["inline_keyboard"]), 2)

        many_alerts = [
            {"project_id": "role-hub", "pr_number": i, "title": f"PR {i}", "reason": "非自动合并 PR 已就绪"}
            for i in range(1, 11)
        ]
        many_html, _, _ = format_active_dashboard_card(
            many_alerts, [], [], agy_ok=True, repo_count=1, active_workers=0
        )
        self.assertIn("及其他 2 个待审批 PR", many_html)

        t4_html, t4_mk = format_pr_approval_html_card(
            "autopilot-hub", 175, "Rule", "https://example.invalid/pr/175",
            reason_title="触发 T4 门禁",
            reason_detail="命中受保护路径",
            head_sha="a" * 40, base_ref="release/stable", rule_id="t4_guard_pending",
            action_buttons=[{"text": "✅ 批准 T4", "callback_data": "act:cb_t4"}],
        )
        self.assertIn("【autopilot-hub · 待拍板】PR #175", t4_html)
        self.assertIn("/t4-approve release/stable:aaaaaaaaaaaa", t4_html)
        assert t4_mk is not None
        self.assertEqual(t4_mk["inline_keyboard"][0][0]["callback_data"], "act:cb_t4")
        t4_no_sha, _ = format_pr_approval_html_card(
            "autopilot-hub", 176, "", "", reason_title="触发 T4 门禁", rule_id="t4_guard_pending",
        )
        self.assertIn("请在 GitHub 核验", t4_no_sha)
        m_html, _ = format_pr_approval_html_card(
            "role-hub", 177, "T3", "https://example.invalid/pr/177",
            reason_title="非自动合并 PR 已就绪", head_sha="a" * 40, base_ref="main", rule_id="manual_merge_ready",
        )
        self.assertIn("<code>main</code> ← <code>aaaaaaaaaaaa</code>", m_html)
        m_base, _ = format_pr_approval_html_card(
            "role-hub", 178, "T3", "", reason_title="非自动合并 PR 已就绪", base_ref="main",
        )
        self.assertIn("目标：<code>main</code>", m_base)
        m_none, _ = format_pr_approval_html_card(
            "role-hub", 179, "T3", "", reason_title="非自动合并 PR 已就绪",
        )
        self.assertIn("审批目标信息缺失", m_none)
        for ref, sha in (("", "a" * 40), ("main\n/t4-approve evil", "a" * 40), ("bad:ref", "a" * 40),
                         ("main", "a" * 12), (None, "a" * 40), ("main", None)):
            with self.subTest(ref=ref, sha=sha):
                self.assertIsNone(format_t4_approval_command(ref, sha))
