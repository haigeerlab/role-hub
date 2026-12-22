"""Unit and IPC integration tests for stdio JSON-RPC 2.0 MCP server."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

from role_hub.adapters.ipc_server import BridgeIpcServer
from role_hub.cli.mcp_server import _load_bridge_token, handle_jsonrpc_message
from role_hub.core.models import TICKET_CREATE_CONTRACT_VERSION, ErrorCode, ok_envelope


class TestMcpServer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rh_mcp_", dir="/tmp")
        self.root = Path(self._tmp.name)
        self.sock_path = self.root / "bridge.sock"
        self.token_file = self.root / "bridge.token"
        self.token_file.write_text("tok-initial", encoding="utf-8")
        os.chmod(self.token_file, 0o600)
        self.seen_requests: list[dict[str, Any]] = []
        self.ticket_contract_version = TICKET_CREATE_CONTRACT_VERSION

        async def handler(req: dict[str, Any]) -> dict[str, Any]:
            self.seen_requests.append(req)
            action = req["action"]
            if action == "status":
                return ok_envelope({
                    "paused": False, "activeTasks": 0, "project": req.get("project"),
                    "ticketCreateContractVersion": self.ticket_contract_version,
                }).to_dict()
            if action == "inbox":
                return ok_envelope({"items": [], "unreadOnly": req.get("unreadOnly")}).to_dict()
            if action == "send":
                return ok_envelope({"taskId": "tsk_1", "mode": req["mode"], "status": "QUEUED"}).to_dict()
            if action == "wait":
                return ok_envelope({"taskId": req["taskId"], "status": "PASS"}).to_dict()
            if action == "ticket_create":
                return ok_envelope({"issueNumber": 9, "issueUrl": "https://github.com/o/r/issues/9"}).to_dict()
            if action == "tickets":
                return ok_envelope({"items": [], "count": 0}).to_dict()
            return ok_envelope({}).to_dict()

        self.server = BridgeIpcServer(self.sock_path, "tok-initial", handler)
        await self.server.start()

    async def asyncTearDown(self) -> None:
        await self.server.stop()
        self._tmp.cleanup()

    def _call(self, msg: Any) -> dict[str, Any] | None:
        return handle_jsonrpc_message(
            msg,
            socket_path=str(self.sock_path),
            token_loader=lambda: _load_bridge_token(self.token_file),
        )

    def test_initialize_negotiation_ping_and_notification(self) -> None:
        for req_ver, exp_ver in (
            ("2025-03-26", "2025-03-26"),
            ("2024-11-05", "2024-11-05"),
            ("2099-01-01", "2024-11-05"),
        ):
            resp = self._call(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": req_ver}}
            )
            assert resp is not None
            self.assertEqual(resp["result"]["protocolVersion"], exp_ver)
            self.assertEqual(resp["result"]["serverInfo"]["name"], "role-hub")
            self.assertIn("tools", resp["result"]["capabilities"])

        self.assertIsNone(self._call({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertIsNone(self._call({"jsonrpc": "2.0", "id": 9, "method": "notifications/cancelled"}))
        ping = self._call({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(ping, {"jsonrpc": "2.0", "id": 2, "result": {}})

    async def test_tools_list_and_all_four_calls_plus_token_hot_reload(self) -> None:
        listed = self._call({"jsonrpc": "2.0", "id": 10, "method": "tools/list"})
        assert listed is not None
        names = [t["name"] for t in listed["result"]["tools"]]
        self.assertEqual(
            names,
            [
                "role_hub_status",
                "role_hub_inbox",
                "role_hub_send",
                "role_hub_wait",
                "role_hub_ticket_create",
                "role_hub_tickets",
            ],
        )
        tc_tool = next(t for t in listed["result"]["tools"] if t["name"] == "role_hub_ticket_create")
        self.assertIn("repo_path", tc_tool["inputSchema"]["required"])
        self.assertNotIn("project", tc_tool["inputSchema"]["required"])
        self.assertIn("dry_run", tc_tool["inputSchema"]["properties"])

        cases = [
            ("role_hub_status", {"project": "pilot"}, "status"),
            ("role_hub_inbox", {"project": "pilot", "issue": 3, "unread_only": True}, "inbox"),
            (
                "role_hub_send",
                {
                    "project": "pilot",
                    "issue": 3,
                    "to": "designer",
                    "mode": "sync_wait",
                    "message": "check padding",
                    "artifacts": ["DESIGN.md"],
                    "idempotency_key": "bridge:pilot:3:k1",
                },
                "send",
            ),
            ("role_hub_wait", {"task_id": "tsk_1", "timeout": 30}, "wait"),
            (
                "role_hub_ticket_create",
                {
                    "repo_path": "/repos/pilot",
                    "project": "pilot",
                    "title": "Decision record",
                    "type": "chore",
                    "summary": "why",
                    "in_scope": ["a"],
                    "out_of_scope": ["b"],
                    "acceptance": ["c"],
                    "related_refs": ["o/r#1"],
                    "extra_labels": ["needs:arch"],
                    "idempotency_key": "desktop:pilot:t1",
                },
                "ticket_create",
            ),
            (
                "role_hub_ticket_create",
                {
                    "repo_path": "/repos/pilot",
                    "dry_run": True,
                    "title": "Preview decision",
                    "idempotency_key": "desktop:pilot:t2",
                },
                "ticket_create",
            ),
            (
                "role_hub_tickets",
                {"project": "pilot", "state": "open", "limit": 5, "query": "decision"},
                "tickets",
            ),
            (
                "role_hub_send",
                {
                    "project": "pilot",
                    "issue": 4,
                    "to": "security",
                    "mode": "async_fire",
                    "message": "audit auth flow",
                    "artifacts": ["docs/SECURITY.md"],
                    "idempotency_key": "bridge:pilot:4:sec1",
                },
                "send",
            ),
        ]
        for idx, (tool_name, args, exp_action) in enumerate(cases, start=1):
            resp = await asyncio.to_thread(
                self._call,
                {
                    "jsonrpc": "2.0",
                    "id": 100 + idx,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": args},
                },
            )
            assert resp is not None
            self.assertFalse(resp["result"]["isError"])
            body = json.loads(resp["result"]["content"][0]["text"])
            self.assertTrue(body["ok"])
            self.assertEqual(self.seen_requests[-1]["action"], exp_action)

        # Rotate token file & server token; handler must pick up new token without restart
        self.token_file.write_text("tok-rotated", encoding="utf-8")
        self.server._client_token = "tok-rotated"
        reloaded = await asyncio.to_thread(
            self._call,
            {
                "jsonrpc": "2.0",
                "id": 200,
                "method": "tools/call",
                "params": {"name": "role_hub_status", "arguments": {"project": "pilot"}},
            },
        )
        assert reloaded is not None
        self.assertFalse(reloaded["result"]["isError"])

    async def test_ticket_create_rejects_legacy_daemon_before_write(self) -> None:
        self.ticket_contract_version = 1
        resp = await asyncio.to_thread(
            self._call,
            {"jsonrpc": "2.0", "id": 19, "method": "tools/call", "params": {
                "name": "role_hub_ticket_create",
                "arguments": {
                    "repo_path": "/repos/pilot", "project": "pilot", "title": "Preview",
                    "idempotency_key": "legacy-preview", "dry_run": True,
                },
            }},
        )
        assert resp is not None
        self.assertTrue(resp["result"]["isError"])
        body = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(body["error"]["code"], ErrorCode.ERR_CONTRACT_INVALID.value)
        self.assertEqual([req["action"] for req in self.seen_requests], ["status"])

    def test_error_codes_and_offline_socket(self) -> None:
        self.assertEqual(self._call("not-a-dict")["error"]["code"], -32600)
        self.assertEqual(self._call({"jsonrpc": "1.0", "id": 1, "method": "ping"})["error"]["code"], -32600)
        self.assertEqual(self._call({"jsonrpc": "2.0", "id": 2, "method": "unknown/method"})["error"]["code"], -32601)

        bad_params = [
            "not-an-object",
            {"name": "no_such_tool", "arguments": {}},
            {"name": "role_hub_inbox", "arguments": {}},
            {"name": "role_hub_inbox", "arguments": {"project": "p", "issue": True}},
            {"name": "role_hub_wait", "arguments": {"task_id": "t", "timeout": 999}},
            {
                "name": "role_hub_send",
                "arguments": {
                    "project": "p",
                    "issue": 1,
                    "to": "invalid-role",
                    "mode": "sync_wait",
                    "message": "hi",
                    "idempotency_key": "k",
                },
            },
            {
                "name": "role_hub_send",
                "arguments": {
                    "project": "p",
                    "issue": 1,
                    "to": "qa",
                    "mode": "sync_wait",
                    "message": "hi",
                    "artifacts": [123],
                    "idempotency_key": "k",
                },
            },
            {
                "name": "role_hub_ticket_create",
                "arguments": {"project": "p", "title": "t", "idempotency_key": "k"},
            },
            {
                "name": "role_hub_ticket_create",
                "arguments": {"repo_path": "rel/p", "title": "t", "idempotency_key": "k"},
            },
            {
                "name": "role_hub_ticket_create",
                "arguments": {"repo_path": "/repos/p", "dry_run": "yes", "title": "t", "idempotency_key": "k"},
            },
            {
                "name": "role_hub_ticket_create",
                "arguments": {"repo_path": "/repos/p", "project": "p", "title": "t", "type": "epic",
                              "idempotency_key": "k"},
            },
            {
                "name": "role_hub_ticket_create",
                "arguments": {"repo_path": "/repos/p", "project": "p", "title": "t", "in_scope": [1],
                              "idempotency_key": "k"},
            },
            {
                "name": "role_hub_ticket_create",
                "arguments": {"repo_path": "/repos/p", "project": "p", "title": "t",
                              "extra_labels": ["signoff:qa"], "idempotency_key": "k"},
            },
            {
                "name": "role_hub_tickets",
                "arguments": {"state": "archived"},
            },
            {
                "name": "role_hub_tickets",
                "arguments": {"limit": 100},
            },
        ]
        for idx, params in enumerate(bad_params):
            resp = self._call({"jsonrpc": "2.0", "id": 300 + idx, "method": "tools/call", "params": params})
            assert resp is not None
            self.assertEqual(resp["error"]["code"], -32602)

        offline = handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 400, "method": "tools/call", "params": {"name": "role_hub_status"}},
            socket_path=str(self.root / "missing.sock"),
            token_loader=lambda: "tok",
        )
        assert offline is not None
        self.assertTrue(offline["result"]["isError"])
        body = json.loads(offline["result"]["content"][0]["text"])
        self.assertEqual(body["error"]["code"], ErrorCode.ERR_AGY_OFFLINE.value)

    def test_main_parse_error_jsonrpc(self) -> None:
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch

        from role_hub.cli.mcp_server import main

        buf = io.StringIO()
        with patch("sys.stdin", io.StringIO("{bad json\n\n")), redirect_stdout(buf):
            rc = main()
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue().strip())
        self.assertEqual(parsed["error"]["code"], -32700)
        self.assertIsNone(parsed["id"])

    def test_wait_timeout_propagation_and_truncated_ipc_response(self) -> None:
        from unittest.mock import patch

        with patch("role_hub.cli.mcp_server.send_ipc_request") as mock_send:
            mock_send.return_value = ok_envelope({"taskId": "tsk_1", "status": "PASS"}).to_dict()
            resp = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 501,
                    "method": "tools/call",
                    "params": {"name": "role_hub_wait", "arguments": {"task_id": "tsk_1", "timeout": 180}},
                },
                socket_path=str(self.sock_path),
                token_loader=lambda: "tok-secret",
            )
            assert resp is not None
            self.assertFalse(resp["result"]["isError"])
            self.assertEqual(mock_send.call_args.kwargs["timeout"], 185.0)

        with patch(
            "role_hub.cli.mcp_server.send_ipc_request",
            side_effect=json.JSONDecodeError("Expecting tok-secret", "", 0),
        ):
            truncated = handle_jsonrpc_message(
                {"jsonrpc": "2.0", "id": 502, "method": "tools/call", "params": {"name": "role_hub_status"}},
                socket_path=str(self.sock_path),
                token_loader=lambda: "tok-secret",
            )
            assert truncated is not None
            self.assertTrue(truncated["result"]["isError"])
            text = truncated["result"]["content"][0]["text"]
            self.assertNotIn("tok-secret", text)
            body = json.loads(text)
            self.assertEqual(body["error"]["code"], ErrorCode.ERR_AGY_OFFLINE.value)
