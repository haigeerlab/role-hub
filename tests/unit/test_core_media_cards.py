"""Unit tests for L1 Phase 3 media cards, image artifact filter, and bot command menu."""

from __future__ import annotations

import re
import unittest

from role_hub.core.media_cards import (
    DEFAULT_TG_BOT_COMMANDS,
    filter_image_artifacts,
    format_intake_answer_html_card,
    format_visual_review_html_card,
)

_CMD_NAME_RE = re.compile(r"^[a-z0-9_]{1,32}$")


class TestCoreMediaCards(unittest.TestCase):
    def test_default_bot_commands_valid(self) -> None:
        self.assertGreaterEqual(len(DEFAULT_TG_BOT_COMMANDS), 6)
        seen: set[str] = set()
        for item in DEFAULT_TG_BOT_COMMANDS:
            cmd = item["command"]
            desc = item["description"]
            self.assertRegex(cmd, _CMD_NAME_RE)
            self.assertNotIn(cmd, seen)
            seen.add(cmd)
            self.assertTrue(3 <= len(desc) <= 256)

    def test_filter_image_artifacts(self) -> None:
        raw = [
            "docs/spec.md",
            "shots/pc.png",
            "shots/h5.JPG",
            "shots/pc.png",
            "../escape.png",
            "a/../b.png",
            "/abs/evil.png",
            "shots\\evil.png",
            "shots/nul\x00.png",
            "https://example.com/a.png",
            "http://example.com/b.png",
            "shots/a.webp",
            "shots/b.jpeg",
            "data/report.json",
            "   ",
        ]
        filtered = filter_image_artifacts(raw)
        self.assertEqual(filtered, ["shots/pc.png", "shots/h5.JPG", "shots/a.webp", "shots/b.jpeg"])
        many = [f"s/img{i}.png" for i in range(15)]
        self.assertEqual(len(filter_image_artifacts(many)), 10)
        self.assertEqual(len(filter_image_artifacts(many, max_items=3)), 3)

    def test_format_visual_review_html_card(self) -> None:
        html_ok, mk_ok = format_visual_review_html_card(
            "role-hub",
            41,
            "designer",
            status="PASS",
            summary="PC/H5 <0> 报错",
            checklist_items=[
                {"id": "UI-1", "checked": True, "text": "对比度达标"},
                {"id": "UI-2", "checked": False, "text": "间距微调"},
            ],
            url="https://github.com/haigeerlab/role-hub/issues/41",
            image_count=2,
            buttons=[[{"text": "✅ 签收并启动测试", "callback_data": "act:1"}]],
        )
        self.assertIn("视觉走查", html_ok)
        self.assertIn("&lt;0&gt;", html_ok)
        self.assertIn("<code>2</code>", html_ok)
        self.assertIn("<blockquote expandable>", html_ok)
        self.assertIn("UI-1 对比度达标", html_ok)
        assert mk_ok is not None
        self.assertEqual(len(mk_ok["inline_keyboard"]), 2)

        html_fail, mk_fail = format_visual_review_html_card(
            "role-hub",
            42,
            "qa",
            status="FAIL",
            summary="回归发现 1 个问题",
        )
        self.assertIn("回归走查", html_fail)
        self.assertIn("⚠️ FAIL", html_fail)
        self.assertIsNone(mk_fail)

    def test_format_intake_answer_html_card(self) -> None:
        card = format_intake_answer_html_card("版本<总览>", "role-hub: v0.1.0\narch: <dev>")
        self.assertIn("只读答复", card)
        self.assertIn("版本&lt;总览&gt;", card)
        self.assertIn("arch: &lt;dev&gt;", card)
        self.assertIn("纯只读查询未建单", card)
        self.assertLessEqual(len(card), 3200)
