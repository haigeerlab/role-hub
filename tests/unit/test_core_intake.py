"""Unit tests for L1 pure intake rules, DAG validation, HTML cards, and media parsers."""

from __future__ import annotations

import unittest

from role_hub.core.intake import (
    VOICE_UNSUPPORTED_REPLY,
    build_mother_issue_body,
    build_sub_issue_body,
    format_clarify_question_html_card,
    format_intake_preview_html_card,
    format_intake_progress_html_card,
    format_intake_topic_title,
    format_mother_created_html_card,
    is_voice_only_message,
    parse_intake_analysis,
    should_coalesce_message,
    should_open_topic_for_kind,
    validate_intake_plan,
)
from role_hub.core.models import ErrorCode
from role_hub.core.parsers import validate_tg_update

ALLOWED = {"arch-harness": "haigeerlab/arch-harness", "role-hub": "haigeerlab/role-hub"}


class TestCoreIntake(unittest.TestCase):
    def test_validate_tg_update_media_and_caption(self) -> None:
        msg = {
            "update_id": 50,
            "message": {
                "message_id": 100,
                "chat": {"id": -1001},
                "from": {"id": 42, "is_bot": False},
                "caption": "@产品 看这个截图",
                "photo": [{"file_id": "small"}, {"file_id": "large-id"}],
                "document": {"file_id": "doc-1", "file_name": "spec.md", "mime_type": "text/markdown"},
                "voice": {"file_id": "v-1"},
            },
        }
        parsed, err, _ = validate_tg_update(msg)
        self.assertIsNone(err)
        assert parsed is not None
        self.assertEqual(parsed["text"], "@产品 看这个截图")
        self.assertEqual(parsed["photo_file_id"], "large-id")
        self.assertEqual(parsed["document"], {"file_id": "doc-1", "file_name": "spec.md", "mime_type": "text/markdown"})
        self.assertTrue(parsed["has_voice"])
        self.assertFalse(is_voice_only_message(parsed))

        voice_only = {
            "update_id": 51,
            "message": {
                "message_id": 101,
                "chat": {"id": -1001},
                "from": {"id": 42},
                "voice": {"file_id": "v-2"},
            },
        }
        vp, verr, _ = validate_tg_update(voice_only)
        self.assertIsNone(verr)
        assert vp is not None
        self.assertTrue(is_voice_only_message(vp))
        self.assertTrue(is_voice_only_message({"has_voice": True, "text": "@产品"}))
        self.assertIn("语音转文字", VOICE_UNSUPPORTED_REPLY)

        bad_caption = {
            "update_id": 52,
            "message": {"message_id": 102, "chat": {"id": -1001}, "from": {"id": 42}, "caption": 123},
        }
        self.assertEqual(validate_tg_update(bad_caption)[1], ErrorCode.ERR_CONTRACT_INVALID)

    def test_should_coalesce_message_strict_silence(self) -> None:
        base = dict(anchor_user_id=10, anchor_role="product", anchor_message_id=55, elapsed_sec=2.0)
        # Same user + same @role -> coalesce
        self.assertTrue(
            should_coalesce_message(
                **base, incoming_user_id=10, incoming_text="@产品 再补充一条", incoming_reply_to_id=None
            )
        )
        # Same user + direct reply to anchor -> coalesce
        self.assertTrue(
            should_coalesce_message(
                **base, incoming_user_id=10, incoming_text="补一张图", incoming_reply_to_id=55
            )
        )
        # Plain un-mentioned non-reply chatter -> MUST NOT coalesce
        self.assertFalse(
            should_coalesce_message(
                **base, incoming_user_id=10, incoming_text="顺便聊点别的", incoming_reply_to_id=None
            )
        )
        # Reply to another message -> MUST NOT coalesce
        self.assertFalse(
            should_coalesce_message(
                **base, incoming_user_id=10, incoming_text="回别人的", incoming_reply_to_id=99
            )
        )
        # Different role mention -> isolate
        self.assertFalse(
            should_coalesce_message(
                **base, incoming_user_id=10, incoming_text="@设计师 看看", incoming_reply_to_id=55
            )
        )
        # Different user -> isolate
        self.assertFalse(
            should_coalesce_message(
                **base, incoming_user_id=20, incoming_text="@产品 我也补一句", incoming_reply_to_id=55
            )
        )
        # Expired or negative elapsed -> isolate
        self.assertFalse(
            should_coalesce_message(
                anchor_user_id=10,
                anchor_role="product",
                anchor_message_id=55,
                incoming_user_id=10,
                incoming_text="@产品 超时",
                incoming_reply_to_id=None,
                elapsed_sec=6.0,
            )
        )
        self.assertFalse(
            should_coalesce_message(
                anchor_user_id=10,
                anchor_role="product",
                anchor_message_id=55,
                incoming_user_id=10,
                incoming_text="@产品 负数",
                incoming_reply_to_id=None,
                elapsed_sec=-0.1,
            )
        )

    def test_topic_helpers(self) -> None:
        self.assertFalse(should_open_topic_for_kind("single_small"))
        self.assertTrue(should_open_topic_for_kind("single_heavy"))
        self.assertTrue(should_open_topic_for_kind("cross_repo"))
        self.assertEqual(
            format_intake_topic_title("arch-harness", 29, "统一门禁错误码", is_cross_repo=True),
            "🧩 arch-harness#29 统一门禁错误码",
        )
        self.assertEqual(
            format_intake_topic_title("role-hub", 41, "看板升级", is_cross_repo=False),
            "🔨 role-hub#41 看板升级",
        )
        self.assertEqual(
            format_intake_topic_title("arch-harness", 29, "统一门禁错误码", is_cross_repo=True, closed=True),
            "✅ arch-harness#29 统一门禁错误码",
        )
        long_title = format_intake_topic_title("repo", 1, "x" * 200, is_cross_repo=True)
        self.assertLessEqual(len(long_title), 128)
        self.assertTrue(long_title.endswith("…"))

    def test_validate_intake_plan_dag_and_rejections(self) -> None:
        valid = {
            "title": "统一门禁错误码",
            "summary": "跨仓统一错误码枚举与适配",
            "main_project": "arch-harness",
            "kind": "cross_repo",
            "first_handoff_roles": ["architect", "unknown-role", "architect"],
            "acceptance_criteria": ["双仓单测全绿", "  ", "文档口径一致"],
            "sub_tasks": [
                {
                    "key": "consume",
                    "project_id": "role-hub",
                    "title": "适配新错误码",
                    "body": "消费侧适配",
                    "labels": ["type:feature", "type:feature"],
                    "blocked_by_keys": ["core"],
                },
                {
                    "key": "core",
                    "project_id": "arch-harness",
                    "title": "定义错误码枚举",
                    "body": "主责仓执行子单",
                    "labels": ["type:feature"],
                    "blocked_by_keys": [],
                },
            ],
        }
        plan, err = validate_intake_plan(valid, ALLOWED)
        self.assertIsNone(err)
        assert plan is not None
        self.assertEqual(plan["ordered_sub_keys"], ["core", "consume"])
        self.assertEqual(plan["first_handoff_roles"], ["architect"])
        self.assertEqual(plan["acceptance_criteria"], ["双仓单测全绿", "文档口径一致"])

        bad_cases = [
            "not-a-dict",
            {**valid, "title": ""},
            {**valid, "main_project": "other"},
            {**valid, "kind": "bad"},
            {**valid, "sub_tasks": "not-a-list"},
            {**valid, "sub_tasks": ["bad"]},
            {**valid, "sub_tasks": [{**valid["sub_tasks"][0], "key": "mother"}]},
            {**valid, "sub_tasks": [{**valid["sub_tasks"][0], "project_id": "bad"}]},
            {**valid, "sub_tasks": [{**valid["sub_tasks"][0], "title": ""}]},
            {**valid, "sub_tasks": [{**valid["sub_tasks"][0], "blocked_by_keys": "bad"}]},
            # Cross-repo with only 1 repo
            {
                **valid,
                "sub_tasks": [
                    {**valid["sub_tasks"][1], "key": "a", "project_id": "arch-harness"},
                    {**valid["sub_tasks"][1], "key": "b", "project_id": "arch-harness"},
                ],
            },
            # Blocked by mother forbidden
            {
                **valid,
                "sub_tasks": [
                    {**valid["sub_tasks"][0], "blocked_by_keys": ["mother"]},
                    valid["sub_tasks"][1],
                ],
            },
            # Self dependency
            {
                **valid,
                "sub_tasks": [
                    {**valid["sub_tasks"][0], "blocked_by_keys": ["consume"]},
                    valid["sub_tasks"][1],
                ],
            },
            # Unknown dependency
            {
                **valid,
                "sub_tasks": [
                    {**valid["sub_tasks"][0], "blocked_by_keys": ["ghost"]},
                    valid["sub_tasks"][1],
                ],
            },
            # Dependency cycle
            {
                **valid,
                "sub_tasks": [
                    {**valid["sub_tasks"][0], "blocked_by_keys": ["core"]},
                    {**valid["sub_tasks"][1], "blocked_by_keys": ["consume"]},
                ],
            },
        ]
        for case in bad_cases:
            p, e = validate_intake_plan(case, ALLOWED)
            self.assertIsNone(p)
            self.assertIsNotNone(e)

    def test_validate_single_small_defaults_and_non_list_fields(self) -> None:
        plan, err = validate_intake_plan(
            {
                "title": "小修文案",
                "main_project": "role-hub",
                "kind": "single_small",
                "first_handoff_roles": "bad",
                "acceptance_criteria": "bad",
                "sub_tasks": [
                    {
                        "key": "s1",
                        "project_id": "role-hub",
                        "title": "更新说明",
                        "labels": "bad",
                        "blocked_by_keys": [],
                    }
                ],
            },
            ALLOWED,
        )
        self.assertIsNone(err)
        assert plan is not None
        self.assertEqual(plan["first_handoff_roles"], ["developer"])
        self.assertEqual(plan["acceptance_criteria"], [])
        self.assertEqual(plan["sub_tasks"][0]["labels"], [])

    def test_parse_intake_analysis_variants(self) -> None:
        ans_mode = parse_intake_analysis(
            {"mode": "answer", "title": "版本汇总", "answer": "role-hub v0.1.0\narch-harness v0.4.0"},
            fallback_project="role-hub",
        )
        self.assertEqual(ans_mode["mode"], "answer")
        self.assertEqual(ans_mode["title"], "版本汇总")
        self.assertIn("role-hub v0.1.0", ans_mode["answer"])

        ans_fallback = parse_intake_analysis(
            {"mode": "answer", "summary": "仅读说明"}, fallback_project="role-hub"
        )
        self.assertEqual(ans_fallback["mode"], "answer")
        self.assertEqual(ans_fallback["answer"], "仅读说明")

        ans_embedded = parse_intake_analysis(
            {"summary": '```json\n{"mode":"answer","title":"统计","answer":"共 3 仓"}\n```'},
            fallback_project="role-hub",
        )
        self.assertEqual(ans_embedded["mode"], "answer")

        clarify = parse_intake_analysis(
            {
                "mode": "clarify",
                "title": "主责仓确认",
                "question": "母单放哪？",
                "options": [{"label": "放 arch-harness", "value": "arch-harness", "detail": "定义源头"}],
            },
            fallback_project="role-hub",
        )
        self.assertEqual(clarify["mode"], "clarify")
        self.assertEqual(len(clarify["options"]), 1)

        plan_mode = parse_intake_analysis(
            {"mode": "plan", "plan": {"title": "T", "main_project": "role-hub", "kind": "single_small"}},
            fallback_project="role-hub",
        )
        self.assertEqual(plan_mode["mode"], "plan")

        embedded = parse_intake_analysis(
            {"summary": '```json\n{"mode":"clarify","question":"Q","options":[{"label":"A"}]}\n```'},
            fallback_project="role-hub",
        )
        self.assertEqual(embedded["mode"], "clarify")

        role_res = parse_intake_analysis(
            {"summary": "优化看板\n补充细节", "checklistItems": [{"text": "单测全绿"}]},
            fallback_project="role-hub",
        )
        self.assertEqual(role_res["mode"], "plan")
        self.assertEqual(role_res["plan"]["acceptance_criteria"], ["单测全绿"])

        raw_str = parse_intake_analysis("纯文本需求", fallback_project="role-hub")
        self.assertEqual(raw_str["mode"], "plan")
        self.assertEqual(raw_str["plan"]["main_project"], "role-hub")

        empty_str = parse_intake_analysis("", fallback_project="role-hub")
        self.assertEqual(empty_str["plan"]["title"], "新需求")

        bad_json = parse_intake_analysis("```json\n{bad}\n```", fallback_project="role-hub")
        self.assertEqual(bad_json["mode"], "plan")

        import json
        from pathlib import Path

        schema_path = Path(__file__).resolve().parents[2] / "schemas" / "intake_analysis.schema.json"
        schema_obj = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertEqual(schema_obj["properties"]["mode"]["enum"], ["answer", "clarify", "plan"])
        self.assertGreaterEqual(schema_obj["properties"]["answer"]["maxLength"], 2000)

    def test_issue_bodies_and_html_cards(self) -> None:
        plan, _ = validate_intake_plan(
            {
                "title": "跨仓 <安全> 改造",
                "summary": "a & b",
                "main_project": "arch-harness",
                "kind": "cross_repo",
                "first_handoff_roles": ["architect"],
                "acceptance_criteria": ["单测 <b>PASS</b>"],
                "sub_tasks": [
                    {
                        "key": "core",
                        "project_id": "arch-harness",
                        "title": "主仓枚举",
                        "body": "定义",
                        "labels": ["type:feature"],
                        "blocked_by_keys": [],
                    },
                    {
                        "key": "rh",
                        "project_id": "role-hub",
                        "title": "消费适配",
                        "body": "适配",
                        "labels": ["type:feature"],
                        "blocked_by_keys": ["core"],
                    },
                ],
            },
            ALLOWED,
        )
        assert plan is not None
        mbody = build_mother_issue_body(
            plan,
            [("arch-harness#30", "主仓枚举", []), ("role-hub#44", "消费适配", ["arch-harness#30"])],
        )
        self.assertIn("blocked-by arch-harness#30", mbody)
        self.assertIn("```yaml", mbody)
        mbody_no_ac = build_mother_issue_body({**plan, "acceptance_criteria": []})
        self.assertIn("见关联执行子单", mbody_no_ac)
        sbody = build_sub_issue_body(plan, plan["sub_tasks"][1], "arch-harness#29", ["arch-harness#30"])
        self.assertIn("Parent: arch-harness#29", sbody)
        self.assertIn("Blocked-By: arch-harness#30", sbody)

        c_html, c_mk = format_clarify_question_html_card(
            "选择<主仓>", "放哪个?", [{"label": "A", "detail": "详情<x>"}], [[{"text": "A", "callback_data": "act:1"}]]
        )
        self.assertIn("&lt;主仓&gt;", c_html)
        self.assertEqual(len(c_mk["inline_keyboard"]), 1)

        p_html, p_mk = format_intake_preview_html_card(
            plan, {"role-hub": ["src/a.py"]}, [[{"text": "✅ 确认建单", "callback_data": "act:2"}]]
        )
        self.assertIn("&lt;安全&gt;", p_html)
        self.assertIn("未提交改动", p_html)
        self.assertIn("blocked-by #1", p_html)
        self.assertEqual(len(p_mk["inline_keyboard"]), 1)

        small_html, _ = format_intake_preview_html_card(
            {**plan, "kind": "single_small", "sub_tasks": [], "acceptance_criteria": []}, {}, []
        )
        self.assertIn("不开楼", small_html)

        prog_html, prog_mk = format_intake_progress_html_card("产品", 12, {"text": "⏹ 停止", "callback_data": "act:s"})
        self.assertIn("12s", prog_html)
        assert prog_mk is not None
        self.assertEqual(prog_mk["inline_keyboard"][0][0]["text"], "⏹ 停止")

        cr_html, cr_mk = format_mother_created_html_card(
            "arch-harness",
            29,
            "统一错误码",
            mother_url="https://github.com/haigeerlab/arch-harness/issues/29",
            sub_lines=["arch-harness#30 枚举", "role-hub#44 适配"],
            handoff_roles=["architect"],
            project_name="AI 协作",
            project_sync="SKIPPED",
        )
        self.assertIn("arch-harness#29", cr_html)
        self.assertIn("SKIPPED", cr_html)
        assert cr_mk is not None
        self.assertEqual(cr_mk["inline_keyboard"][-1][0]["url"], "https://github.com/haigeerlab/arch-harness/issues/29")
