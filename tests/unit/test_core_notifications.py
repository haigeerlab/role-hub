"""L1 unit tests for notification tiers, routing, truncation, and card formatters."""

from __future__ import annotations

import unittest

from role_hub.core.notifications import (
    NotificationTarget,
    NotificationTier,
    compute_card_hash,
    extract_issue_numbers_from_text,
    format_issue_status_card,
    format_new_issue_card,
    format_new_issues_batch_card,
    format_release_card,
    format_t4_pending_card,
    is_silent_tier,
    is_t4_pending_check,
    resolve_notification_thread,
    should_emit_health_alert,
    truncate_tg_message,
)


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
        self.assertTrue(is_t4_pending_check({"context": "autopilot/t4-guard", "state": "PENDING"}))
        self.assertTrue(is_t4_pending_check({"name": "t4_guard", "conclusion": "ACTION_REQUIRED"}))
        self.assertTrue(is_t4_pending_check({"context": "t4-guard", "status": "pending"}))
        self.assertTrue(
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

        t4_card = format_t4_pending_card(
            "autopilot-hub", 172, "Adjust workflow", "https://example.invalid/pr/172", head_sha="abcdef1234567890"
        )
        self.assertIn("🔔【autopilot-hub · 待拍板】PR #172", t4_card)
        self.assertIn("abcdef123456", t4_card)
        t4_no_sha = format_t4_pending_card("autopilot-hub", 173, "", "")
        self.assertIn("/t4-approve", t4_no_sha)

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
