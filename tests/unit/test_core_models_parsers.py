"""L1 unit tests for core.models and core.parsers."""

from __future__ import annotations

import unittest
from typing import Any

from role_hub.core.models import (
    HEADLESS_ROLES,
    ROLE_CHECKLIST_PREFIXES,
    ROLE_DISPLAY_NAMES,
    ROLE_SIGNOFF_LABELS,
    ErrorCode,
    ResultStatus,
    RoleId,
    SignoffAction,
    error_envelope,
    ok_envelope,
)
from role_hub.core.parsers import (
    compute_request_hash,
    extract_artifact_index,
    find_allowed_refs,
    find_forbidden_auto_close_refs,
    format_signoff_marker,
    is_valid_project_id,
    is_valid_sha40,
    parse_checklist_lines,
    parse_signoff_marker,
    redact_secrets,
    validate_bridge_request,
    validate_relative_artifact_path,
    validate_role_result,
    validate_tg_update,
)

VALID_SHA = "a" * 40


class TestModelsAndParsers(unittest.TestCase):
    def test_hotfix_display_name_and_legacy_mention_use_the_same_role(self) -> None:
        from role_hub.core.routing import parse_tg_intent

        for name in (ROLE_DISPLAY_NAMES["dev-hotfix"], "热修值班"):
            for sender, expected in ((1, "mention"), (2, "auth_denied")):
                with self.subTest(name=name, sender=sender):
                    decision = parse_tg_intent(from_id=sender, from_is_bot=False, text=f"@{name} #1",
                                               thread_id=None, owner_tg_ids={1}, collaborator_tg_ids={2})
                    self.assertEqual(decision.action, expected)
                    self.assertEqual(decision.target_role, "dev-hotfix")

    def test_envelopes(self) -> None:
        ok = ok_envelope({"x": 1}).to_dict()
        self.assertEqual(ok, {"schemaVersion": 1, "ok": True, "data": {"x": 1}, "error": None})
        ok_empty = ok_envelope().to_dict()
        self.assertEqual(ok_empty["data"], {})
        err = error_envelope(ErrorCode.ERR_AUTH_DENIED, "denied", retryable=False, details={"k": "v"}).to_dict()
        self.assertFalse(err["ok"])
        self.assertIsNone(err["data"])
        self.assertEqual(err["error"]["code"], "ERR_AUTH_DENIED")
        err2 = error_envelope("CUSTOM_ERR", "msg").to_dict()
        self.assertEqual(err2["error"]["code"], "CUSTOM_ERR")

    def test_hash_sha_project_id(self) -> None:
        h1 = compute_request_hash({"b": 2, "a": 1})
        h2 = compute_request_hash({"a": 1, "b": 2})
        self.assertEqual(h1, h2)
        self.assertTrue(is_valid_sha40(VALID_SHA))
        self.assertFalse(is_valid_sha40(VALID_SHA + "\n"))
        self.assertFalse(is_valid_sha40("abc"))
        self.assertTrue(is_valid_project_id("pilot-app_1.0"))
        self.assertFalse(is_valid_project_id("pilot\n"))
        self.assertFalse(is_valid_project_id("../escape"))
        self.assertFalse(is_valid_project_id("a..b"))

    def test_relative_artifact_path(self) -> None:
        self.assertTrue(validate_relative_artifact_path("docs/reqs/1/01-prd.md")[0])
        self.assertTrue(validate_relative_artifact_path("N/A")[0])
        self.assertTrue(validate_relative_artifact_path("https://example.invalid/doc")[0])
        for bad in ["", 123, "/etc/passwd", "C:\\foo", "a\\b", "../secret", "a//b", "a\x00b"]:
            self.assertFalse(validate_relative_artifact_path(bad)[0], f"expected reject for {bad!r}")

    def test_extract_artifact_index_valid_and_invalid(self) -> None:
        body = (
            "Intro\n"
            "<!-- role-hub:artifact-index:begin -->\n"
            "```yaml\n"
            "schemaVersion: 1\n"
            "prd: 'docs/reqs/128/01-prd.md'\n"
            "prototype: 'N/A'\n"
            "design_canvas: 'https://stitch.example.invalid/p/128'\n"
            "design_doc: 'docs/reqs/128/03-design.md'\n"
            "tokens: 'packages/tokens/tokens.json'\n"
            "adr: 'N/A'\n"
            "openapi: 'N/A'\n"
            "test_plan: 'docs/reqs/128/04-test-plan.md'\n"
            "test_routes: ['/billing/export']\n"
            "test_ids: ['export-btn']\n"
            "prs: [135]\n"
            "```\n"
            "<!-- role-hub:artifact-index:end -->\n"
        )
        idx, err, msg = extract_artifact_index(body)
        self.assertIsNone(err, msg)
        assert idx is not None
        self.assertEqual(idx.prs, (135,))
        self.assertEqual(idx.test_routes, ("/billing/export",))

        cases = [
            123,
            "no markers",
            "<!-- role-hub:artifact-index:begin -->\nunclosed",
            "<!-- role-hub:artifact-index:begin -->\n[invalid: yaml\n<!-- role-hub:artifact-index:end -->",
            "<!-- role-hub:artifact-index:begin -->\n- list\n<!-- role-hub:artifact-index:end -->",
            body.replace("prs: [135]", "prs: [135]\nextra: 1"),
            body.replace("schemaVersion: 1", "schemaVersion: true"),
            body.replace("prd: 'docs/reqs/128/01-prd.md'", "prd: ''"),
            body.replace("prd: 'docs/reqs/128/01-prd.md'", "prd: '../../etc/passwd'"),
            body.replace("test_routes: ['/billing/export']", "test_routes: 'bad'"),
            body.replace("test_ids: ['export-btn']", "test_ids: [123]"),
            body.replace("prs: [135]", "prs: [0]"),
        ]
        for bad in cases:
            bad_val: Any = bad
            parsed, err_code, _ = extract_artifact_index(bad_val)
            self.assertIsNone(parsed)
            self.assertEqual(err_code, ErrorCode.ERR_CONTRACT_INVALID)

    def test_security_role_constants_and_schema(self) -> None:
        self.assertEqual(RoleId.SECURITY.value, "security")
        self.assertIn("security", HEADLESS_ROLES)
        self.assertEqual(ROLE_DISPLAY_NAMES["security"], "安全审计")
        self.assertEqual(ROLE_SIGNOFF_LABELS["security"], "signoff:security")
        self.assertEqual(ROLE_CHECKLIST_PREFIXES["security"], "SEC")

        sec_ok = {
            "schemaVersion": 1,
            "role": "security",
            "status": "PASS",
            "summary": "security audit passed",
            "artifacts": ["docs/reqs/1/05-security.md"],
            "checklistItems": [{"id": "SEC-1", "checked": True, "text": "Auth — ok"}],
            "signoffAction": "GRANT",
            "headSha": VALID_SHA,
            "needsOwner": False,
            "ownerReason": None,
        }
        res, err, msg = validate_role_result(sec_ok)
        self.assertIsNone(err, msg)
        assert res is not None
        self.assertEqual(res.role, "security")
        self.assertEqual(res.checklist_items[0].item_id, "SEC-1")
        self.assertEqual(res.checklist_items[0].prefix, "SEC")

        sec_zero = dict(sec_ok, checklistItems=[{"id": "SEC-0", "checked": True, "text": "bad"}])
        self.assertEqual(validate_role_result(sec_zero)[1], ErrorCode.ERR_CONTRACT_INVALID)

    def test_checklists_signoff_marker_and_refs(self) -> None:
        text = (
            "- [ ] [UI-1] Header — wrong spacing\n"
            "- [x] [QA-2] Export — button works\n"
            "- [ ] [SEC-3] Auth — missing rate limit\n"
            "- [x] [SEC-0] Auth — invalid zero id\n"
            "- [ ] bad line\n"
        )
        items = parse_checklist_lines(text)
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0].item_id, "UI-1")
        self.assertFalse(items[0].checked)
        self.assertEqual(items[1].item_id, "QA-2")
        self.assertTrue(items[1].checked)
        self.assertEqual(items[2].item_id, "SEC-3")
        self.assertFalse(items[2].checked)
        none_val: Any = None
        self.assertEqual(parse_checklist_lines(none_val), [])

        marker = format_signoff_marker("designer", VALID_SHA, "PASS")
        self.assertEqual(parse_signoff_marker(marker), {"role": "designer", "sha": VALID_SHA, "status": "PASS"})
        sec_marker = format_signoff_marker("security", VALID_SHA, "PASS")
        self.assertEqual(parse_signoff_marker(sec_marker), {"role": "security", "sha": VALID_SHA, "status": "PASS"})
        self.assertIsNone(parse_signoff_marker("plain text"))
        self.assertIsNone(parse_signoff_marker(none_val))

        self.assertEqual(
            find_forbidden_auto_close_refs("Fixes: #12 and Closes org/repo#34 and Resolve #56"),
            [12, 34, 56],
        )
        self.assertEqual(find_forbidden_auto_close_refs("Refs #12"), [])
        self.assertEqual(find_forbidden_auto_close_refs(none_val), [])
        self.assertEqual(find_allowed_refs("Refs #12, ref #99"), [12, 99])
        self.assertEqual(find_allowed_refs(none_val), [])

    def test_validate_role_result(self) -> None:
        good = {
            "schemaVersion": 1,
            "role": "designer",
            "status": "PASS",
            "summary": "all good",
            "artifacts": ["docs/reqs/1/03-design.md"],
            "checklistItems": [{"id": "UI-1", "checked": True, "text": "Header — ok"}],
            "signoffAction": "GRANT",
            "headSha": VALID_SHA,
            "needsOwner": False,
            "ownerReason": None,
        }
        res, err, msg = validate_role_result(good)
        self.assertIsNone(err, msg)
        assert res is not None
        self.assertEqual(res.status, ResultStatus.PASS)
        self.assertEqual(res.signoff_action, SignoffAction.GRANT)

        self.assertEqual(validate_role_result("not-dict")[1], ErrorCode.ERR_CONTRACT_INVALID)
        bad_schema = dict(good, role="hacker")
        self.assertEqual(validate_role_result(bad_schema)[1], ErrorCode.ERR_CONTRACT_INVALID)
        bad_art = dict(good, artifacts=["../../.ssh/id_rsa"])
        self.assertEqual(validate_role_result(bad_art)[1], ErrorCode.ERR_CONTRACT_INVALID)
        bad_chk = dict(good, checklistItems=[{"id": "BAD-1", "checked": True, "text": "x"}])
        self.assertEqual(validate_role_result(bad_chk)[1], ErrorCode.ERR_CONTRACT_INVALID)

    def test_validate_tg_update(self) -> None:
        valid = {
            "update_id": 10,
            "message": {
                "message_id": 5,
                "chat": {"id": -1001},
                "from": {"id": 42, "is_bot": False},
                "text": "@qa hi",
                "message_thread_id": 9,
                "reply_to_message": {"message_id": 4},
            },
        }
        parsed, err, _ = validate_tg_update(valid)
        self.assertIsNone(err)
        assert parsed is not None
        self.assertEqual(parsed["kind"], "message")
        self.assertEqual(parsed["thread_id"], 9)
        self.assertEqual(parsed["reply_to_message_id"], 4)

        valid_cb = {
            "update_id": 11,
            "callback_query": {
                "id": "cbq-1",
                "from": {"id": 42, "is_bot": False},
                "data": "dash:refresh_active",
                "message": {"message_id": 7, "chat": {"id": -1001}, "message_thread_id": 1},
            },
        }
        cb_parsed, cb_err, _ = validate_tg_update(valid_cb)
        self.assertIsNone(cb_err)
        assert cb_parsed is not None
        self.assertEqual(cb_parsed["kind"], "callback_query")
        self.assertEqual(cb_parsed["callback_id"], "cbq-1")
        self.assertEqual(cb_parsed["data"], "dash:refresh_active")
        self.assertEqual(cb_parsed["thread_id"], 1)

        invalids = [
            "bad",
            {"update_id": -1},
            {"update_id": 1},
            {"update_id": 1, "callback_query": "bad"},
            {"update_id": 1, "callback_query": {"id": "", "from": {"id": 1}, "data": "x", "message": {}}},
            {"update_id": 1, "callback_query": {"id": "a", "from": {}, "data": "x", "message": {}}},
            {"update_id": 1, "callback_query": {"id": "a", "from": {"id": 1}, "data": "", "message": {}}},
            {"update_id": 1, "callback_query": {"id": "a", "from": {"id": 1}, "data": "x" * 65, "message": {}}},
            {"update_id": 1, "callback_query": {"id": "a", "from": {"id": 1}, "data": "ok"}},
            {
                "update_id": 1,
                "callback_query": {
                    "id": "a",
                    "from": {"id": 1},
                    "data": "ok",
                    "message": {"message_id": 0, "chat": {"id": 1}},
                },
            },
            {
                "update_id": 1,
                "callback_query": {
                    "id": "a",
                    "from": {"id": 1},
                    "data": "ok",
                    "message": {"message_id": 1, "chat": {}},
                },
            },
            {
                "update_id": 1,
                "callback_query": {
                    "id": "a",
                    "from": {"id": 1},
                    "data": "ok",
                    "message": {"message_id": 1, "chat": {"id": 1}, "message_thread_id": "bad"},
                },
            },
            {"update_id": 1, "message": {"message_id": 0, "chat": {"id": 1}, "from": {"id": 1}}},
            {"update_id": 1, "message": {"message_id": 1, "chat": {}, "from": {"id": 1}}},
            {"update_id": 1, "message": {"message_id": 1, "chat": {"id": 1}, "from": {}}},
            {"update_id": 1, "message": {"message_id": 1, "chat": {"id": 1}, "from": {"id": 1}, "text": 123}},
            {
                "update_id": 1,
                "message": {
                    "message_id": 1,
                    "chat": {"id": 1},
                    "from": {"id": 1},
                    "text": "x",
                    "message_thread_id": "bad",
                },
            },
        ]
        for bad in invalids:
            self.assertEqual(validate_tg_update(bad)[1], ErrorCode.ERR_CONTRACT_INVALID)

    def test_validate_bridge_request(self) -> None:
        send_ok = {
            "schemaVersion": 1,
            "action": "send",
            "project": "pilot-app",
            "issue": 12,
            "to": "designer",
            "mode": "sync_wait",
            "message": "check spacing",
            "artifacts": ["docs/reqs/12/03-design.md"],
            "idempotencyKey": "bridge:pilot-app:12:i1",
        }
        self.assertIsNone(validate_bridge_request(send_ok)[1])
        self.assertIsNone(
            validate_bridge_request({"schemaVersion": 1, "action": "wait", "taskId": "t1", "timeout": 10})[1]
        )
        self.assertIsNone(
            validate_bridge_request({"schemaVersion": 1, "action": "inbox", "project": "pilot-app", "issue": 1})[1]
        )
        self.assertIsNone(validate_bridge_request({"schemaVersion": 1, "action": "status"})[1])

        bad_reqs = [
            "nope",
            {"schemaVersion": 2, "action": "status"},
            {"schemaVersion": 1, "action": "delete"},
            dict(send_ok, project="../bad"),
            dict(send_ok, issue=0),
            dict(send_ok, to="owner"),
            dict(send_ok, mode="weird"),
            dict(send_ok, message=" "),
            dict(send_ok, idempotencyKey=""),
            dict(send_ok, artifacts="bad"),
            dict(send_ok, artifacts=["../secret"]),
            {"schemaVersion": 1, "action": "wait", "taskId": ""},
            {"schemaVersion": 1, "action": "wait", "taskId": "t1", "timeout": 9999},
            {"schemaVersion": 1, "action": "inbox", "project": "../x"},
            {"schemaVersion": 1, "action": "inbox", "project": "pilot", "issue": -1},
            {"schemaVersion": 1, "action": "status", "project": "../x"},
        ]
        for bad in bad_reqs:
            self.assertEqual(validate_bridge_request(bad)[1], ErrorCode.ERR_CONTRACT_INVALID)

    def test_redact_secrets(self) -> None:
        fake_tg = "123456789" + ":" + "mock_fake_token_" + "1234567890"
        fake_gh = "ghp" + "_" + "mockfake" + "0" * 16
        fake_home = "/" + "Users/" + "alice/secret"
        raw = f"err {fake_tg} and {fake_gh} Bearer mocktokenvalue12345 {fake_home} custom=XYZ"
        red = redact_secrets(raw, extra_secrets=("XYZ",))
        self.assertNotIn(fake_tg, red)
        self.assertNotIn(fake_gh, red)
        self.assertNotIn("alice", red)
        self.assertNotIn("XYZ", red)
        self.assertIn("[REDACTED_TG_TOKEN]", red)
        self.assertIn("[REDACTED_GH_TOKEN]", red)
        self.assertIn("<HOME>", red)
        none_val: Any = None
        self.assertEqual(redact_secrets(none_val), "")
