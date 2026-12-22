"""Unit tests for pure L1 desktop ticket helpers and standard label specs."""

from __future__ import annotations

import unittest

from role_hub.core.models import STANDARD_GITHUB_LABEL_NAMES, STANDARD_GITHUB_LABELS
from role_hub.core.tickets import (
    compute_missing_labels,
    filter_ticket_summaries,
    format_desktop_ticket_body,
    format_desktop_ticket_created_html,
    validate_desktop_ticket_input,
)


class TestCoreTickets(unittest.TestCase):
    def test_standard_labels_unique_and_well_formed(self) -> None:
        self.assertEqual(len(STANDARD_GITHUB_LABEL_NAMES), len(STANDARD_GITHUB_LABELS))
        for spec in STANDARD_GITHUB_LABELS:
            self.assertRegex(spec["color"], r"^[0-9a-f]{6}$")
            self.assertTrue(spec["name"].strip())
            self.assertTrue(spec["description"].strip())
        self.assertIn("type:feature", STANDARD_GITHUB_LABEL_NAMES)
        self.assertIn("stage:prep", STANDARD_GITHUB_LABEL_NAMES)
        self.assertIn("needs:qa", STANDARD_GITHUB_LABEL_NAMES)
        self.assertIn("needs:security", STANDARD_GITHUB_LABEL_NAMES)

    def test_validate_desktop_ticket_input_valid_and_invalid(self) -> None:
        self.assertIsNotNone(validate_desktop_ticket_input("not-a-dict")[1])
        self.assertIsNotNone(validate_desktop_ticket_input({"title": "t", "idempotency_key": "k"})[1])
        self.assertIsNotNone(validate_desktop_ticket_input({"project": "p", "title": " ", "idempotency_key": "k"})[1])
        self.assertIsNotNone(
            validate_desktop_ticket_input({"project": "p", "title": "x" * 121, "idempotency_key": "k"})[1]
        )
        self.assertIsNotNone(
            validate_desktop_ticket_input({"project": "p", "title": "t", "type": "epic", "idempotency_key": "k"})[1]
        )
        self.assertIsNotNone(validate_desktop_ticket_input({"project": "p", "title": "t"})[1])

        ok, err = validate_desktop_ticket_input(
            {
                "project": "role-hub",
                "title": "  AI   collab   onboard  ",
                "type": "CHORE",
                "summary": "record decisions",
                "inScope": ["onboard 7 repos", "  ", "sync labels"],
                "outOfScope": ["bench repo: local only"],
                "acceptance": ["doctor passes"],
                "relatedRefs": ["org/repo#1"],
                "extraLabels": ["needs:arch", "needs:arch", "ui-change"],
                "idempotencyKey": "desktop:k1",
            }
        )
        self.assertIsNone(err)
        assert ok is not None
        self.assertEqual(ok["title"], "AI collab onboard")
        self.assertEqual(ok["type"], "chore")
        self.assertEqual(ok["in_scope"], ["onboard 7 repos", "sync labels"])
        self.assertEqual(ok["extra_labels"], ["needs:arch", "ui-change"])
        self.assertEqual(ok["idempotency_key"], "desktop:k1")

        minimal, err2 = validate_desktop_ticket_input(
            {
                "project": "p",
                "title": "t",
                "idempotency_key": "k2",
            }
        )
        self.assertIsNone(err2)
        assert minimal is not None
        self.assertEqual(minimal["type"], "feature")
        self.assertEqual(minimal["in_scope"], [])

        for bad_payload in (
            {"project": "p", "title": "t", "in_scope": "not-a-list", "idempotency_key": "k"},
            {"project": "p", "title": "t", "in_scope": [123], "idempotency_key": "k"},
            {"project": "p", "title": "t", "summary": 456, "idempotency_key": "k"},
            {"project": "p", "title": "t", "type": 1, "idempotency_key": "k"},
            {"project": "p", "title": 1, "idempotency_key": "k"},
            {"project": "p", "title": "t", "extra_labels": ["signoff:qa"], "idempotency_key": "k"},
            {"project": "p", "title": "t", "extra_labels": ["stage:in-staging"], "idempotency_key": "k"},
            {"project": "p", "title": "t", "extra_labels": ["status:ready-for-prod"], "idempotency_key": "k"},
            {"project": "p", "title": "t", "extra_labels": ["--bad"], "idempotency_key": "k"},
        ):
            self.assertIsNotNone(validate_desktop_ticket_input(bad_payload)[1], bad_payload)

    def test_validate_clean_str_list_max_items(self) -> None:
        raw = [f"item-{i}" for i in range(25)]
        parsed, err = validate_desktop_ticket_input(
            {"project": "p", "title": "t", "in_scope": raw, "idempotency_key": "k"}
        )
        self.assertIsNone(err)
        assert parsed is not None
        self.assertEqual(len(parsed["in_scope"]), 20)

    def test_format_desktop_ticket_body_full_and_minimal(self) -> None:
        body = format_desktop_ticket_body(
            {
                "summary": "ctx",
                "type": "chore",
                "in_scope": ["do A"],
                "out_of_scope": ["skip B because C"],
                "acceptance": ["green checks"],
                "related_refs": ["org/repo#42"],
            }
        )
        self.assertIn("## 背景与目标\nctx", body)
        self.assertIn("- [ ] do A", body)
        self.assertIn("- skip B because C", body)
        self.assertIn("- [ ] green checks", body)
        self.assertIn("- org/repo#42", body)
        self.assertIn("<!-- role-hub:artifacts:start -->", body)

        empty_body = format_desktop_ticket_body({"type": "bug"})
        self.assertIn("（待补充）", empty_body)
        self.assertIn("- 无", empty_body)
        self.assertNotIn("## 关联引用", empty_body)

    def test_compute_missing_labels_case_insensitive(self) -> None:
        sample = (
            {"name": "type:feature", "color": "111111", "description": "a"},
            {"name": "Needs:QA", "color": "222222", "description": "b"},
            {"name": "stage:prep", "color": "333333", "description": "c"},
        )
        missing = compute_missing_labels({"TYPE:FEATURE", "needs:qa"}, sample)
        self.assertEqual([m["name"] for m in missing], ["stage:prep"])

    def test_filter_ticket_summaries_and_html_card(self) -> None:
        items = [
            {
                "project": "role-hub",
                "repo": "org/role-hub",
                "number": 1,
                "title": "Onboard <script> & labels",
                "state": "open",
                "labels": [{"name": "type:chore"}, "needs:qa"],
                "url": "https://github.com/org/role-hub/issues/1",
                "createdAt": "2026-12-22T00:00:00Z",
            },
            {
                "project": "kb",
                "repo": "org/kb",
                "number": 2,
                "title": "Other task",
                "state": "closed",
                "labels": [],
                "url": "https://github.com/org/kb/issues/2",
                "createdAt": "2026-12-21T00:00:00Z",
            },
        ]
        filtered = filter_ticket_summaries(items, query="onboard", limit=1)
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["state"], "OPEN")
        self.assertEqual(filtered[0]["labels"], ["type:chore", "needs:qa"])

        capped = filter_ticket_summaries(items, limit=1)
        self.assertEqual(len(capped), 1)

        text, markup = format_desktop_ticket_created_html(
            "role-hub",
            1,
            "Onboard <script> & labels",
            ticket_type="chore",
            issue_url="https://github.com/org/role-hub/issues/1",
            in_scope=["do <b>A</b>"],
            out_of_scope=["skip B"],
            project_board_name="AI 协作",
            project_sync="DONE",
        )
        self.assertIn("&lt;script&gt;", text)
        self.assertIn("&lt;b&gt;A&lt;/b&gt;", text)
        self.assertIn("AI 协作", text)
        self.assertIn("DONE", text)
        self.assertEqual(markup["inline_keyboard"][0][0]["url"], "https://github.com/org/role-hub/issues/1")

        plain_text, empty_markup = format_desktop_ticket_created_html(
            "role-hub",
            2,
            "No url",
            ticket_type="feature",
            issue_url="",
            in_scope=[],
            out_of_scope=[],
        )
        self.assertIn("功能需求", plain_text)
        self.assertEqual(empty_markup["inline_keyboard"], [])

    def test_validate_bridge_request_ticket_actions(self) -> None:
        from role_hub.core.parsers import validate_bridge_request

        ok_create, err_c, _ = validate_bridge_request(
            {
                "schemaVersion": 1,
                "action": "ticket_create",
                "project": "role-hub",
                "title": "Decision",
                "type": "chore",
                "idempotencyKey": "desktop:k1",
            }
        )
        self.assertIsNotNone(ok_create)
        self.assertIsNone(err_c)

        for bad in (
            {"schemaVersion": 1, "action": "ticket_create", "project": "../bad", "title": "t", "idempotencyKey": "k"},
            {"schemaVersion": 1, "action": "ticket_create", "project": "p", "title": " ", "idempotencyKey": "k"},
            {"schemaVersion": 1, "action": "ticket_create", "project": "p", "title": "t", "type": "x",
             "idempotencyKey": "k"},
            {"schemaVersion": 1, "action": "ticket_create", "project": "p", "title": "t", "idempotencyKey": " "},
            {"schemaVersion": 1, "action": "ticket_create", "project": "p", "title": "t",
             "summary": 1, "idempotencyKey": "k"},
            {"schemaVersion": 1, "action": "ticket_create", "project": "p", "title": "t",
             "inScope": "oops", "idempotencyKey": "k"},
            {"schemaVersion": 1, "action": "ticket_create", "project": "p", "title": "t",
             "extraLabels": ["signoff:arch"], "idempotencyKey": "k"},
            {"schemaVersion": 1, "action": "tickets", "project": "../bad"},
            {"schemaVersion": 1, "action": "tickets", "state": "archived"},
            {"schemaVersion": 1, "action": "tickets", "limit": 99},
            {"schemaVersion": 1, "action": "tickets", "query": 123},
        ):
            res, err_code, _ = validate_bridge_request(bad)
            self.assertIsNone(res)
            self.assertIsNotNone(err_code)

        ok_list, err_l, _ = validate_bridge_request(
            {"schemaVersion": 1, "action": "tickets", "project": "role-hub", "state": "open", "limit": 10}
        )
        self.assertIsNotNone(ok_list)
        self.assertIsNone(err_l)
