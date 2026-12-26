"""Thin stdio JSON-RPC 2.0 MCP server forwarding desktop tool calls over bridge.sock."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

from role_hub.adapters.ipc_server import send_ipc_request
from role_hub.core.models import SCHEMA_VERSION, ErrorCode, error_envelope
from role_hub.core.parsers import redact_secrets

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "role-hub", "version": "0.1.11"}
VALID_ROLES = ("product", "designer", "architect", "dev-hotfix", "qa", "security")
VALID_MODES = ("sync_wait", "async_fire")

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "role_hub_status",
        "description": "Query role-hub daemon, agy health, active tasks, and last_green_sha (0 Token).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "Optional project_id."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "role_hub_inbox",
        "description": "Read asynchronous replies, alerts, or pending notices from role-hub inbox.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "issue": {"type": "integer"},
                "unread_only": {"type": "boolean"},
                "mark_read": {"type": "boolean"},
            },
            "required": ["project"],
            "additionalProperties": False,
        },
    },
    {
        "name": "role_hub_send",
        "description": "Send a message to a role-hub role over bridge.sock (mirrored to Telegram Topic).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "issue": {"type": "integer"},
                "to": {"type": "string", "enum": list(VALID_ROLES)},
                "mode": {"type": "string", "enum": list(VALID_MODES)},
                "message": {"type": "string"},
                "artifacts": {"type": "array", "items": {"type": "string"}},
                "idempotency_key": {"type": "string"},
            },
            "required": ["project", "issue", "to", "mode", "message", "idempotency_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "role_hub_wait",
        "description": "Wait for a sync_wait task result without cancelling background work on timeout.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "timeout": {"type": "integer", "minimum": 1, "maximum": 600, "default": 180},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "role_hub_ticket_create",
        "description": (
            "Idempotently create a standardized GitHub Issue with scope/non-goals and notify Telegram. "
            "Requires repo_path (absolute path to the target Git repo or linked worktree); the daemon "
            "verifies git origin and main repository ownership fail-closed. For cross-repo work, create "
            "one ticket per affected repo (aggregated via GitHub Project board); never file unrelated work "
            "under role-hub. Supports dry_run=true to preview the resolved target without side effects."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_path": {
                    "type": "string",
                    "description": "Required absolute local path to the target Git repo or linked worktree.",
                },
                "project": {
                    "type": "string",
                    "description": (
                        "Optional project_id. Auto-derived from repo_path if omitted; "
                        "must strictly match repo_path if provided."
                    ),
                },
                "title": {"type": "string"},
                "type": {"type": "string", "enum": ["feature", "bug", "chore"], "default": "feature"},
                "summary": {"type": "string"},
                "in_scope": {"type": "array", "items": {"type": "string"}},
                "out_of_scope": {"type": "array", "items": {"type": "string"}},
                "acceptance": {"type": "array", "items": {"type": "string"}},
                "related_refs": {"type": "array", "items": {"type": "string"}},
                "extra_labels": {"type": "array", "items": {"type": "string"}},
                "dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Preview resolved target without creating an Issue, notifying Telegram, "
                        "or claiming idempotency."
                    ),
                },
                "idempotency_key": {"type": "string"},
            },
            "required": ["repo_path", "title", "idempotency_key"],
            "additionalProperties": False,
        },
    },
    {
        "name": "role_hub_tickets",
        "description": "List recent GitHub Issues across one or all onboarded role-hub projects (0 Token).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string"},
                "state": {"type": "string", "enum": ["open", "closed", "all"], "default": "all"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 15},
                "query": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
]

_TOOL_NAMES = frozenset(tool["name"] for tool in MCP_TOOLS)


def dispatch_mcp_call(socket_path: str, client_token: str, params: dict[str, Any]) -> dict[str, Any]:
    req = {"schemaVersion": SCHEMA_VERSION, **params}
    raw_timeout = params.get("timeout")
    ipc_timeout = (
        float(raw_timeout) + 5.0
        if params.get("action") == "wait" and _is_strict_int(raw_timeout)
        else 30.0
    )
    try:
        return send_ipc_request(socket_path, client_token, req, timeout=ipc_timeout)
    except (OSError, ValueError) as exc:
        safe_msg = redact_secrets(str(exc), (client_token,)) if client_token else redact_secrets(str(exc))
        return error_envelope(ErrorCode.ERR_AGY_OFFLINE, f"bridge unavailable: {safe_msg}").to_dict()


def _load_bridge_token(token_file: Path) -> str:
    env_token = os.environ.get("ROLE_HUB_BRIDGE_TOKEN", "").strip()
    if env_token:
        return env_token
    if token_file.is_file():
        return token_file.read_text(encoding="utf-8").strip()
    return ""


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _jsonrpc_result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _jsonrpc_error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _build_ipc_payload(name: str, args: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    if name == "role_hub_status":
        project = args.get("project")
        if project is not None and not _is_nonempty_str(project):
            return None, "project must be a non-empty string"
        return {"action": "status", "project": project}, None

    if name == "role_hub_inbox":
        project = args.get("project")
        issue = args.get("issue")
        unread_only = args.get("unread_only", False)
        mark_read = args.get("mark_read", False)
        if not _is_nonempty_str(project):
            return None, "project is required and must be a non-empty string"
        if issue is not None and not _is_strict_int(issue):
            return None, "issue must be an integer"
        if not isinstance(unread_only, bool) or not isinstance(mark_read, bool):
            return None, "unread_only and mark_read must be booleans"
        return {
            "action": "inbox",
            "project": project,
            "issue": issue,
            "unreadOnly": unread_only,
            "markRead": mark_read,
        }, None

    if name == "role_hub_send":
        project = args.get("project")
        issue = args.get("issue")
        to_role = args.get("to")
        mode = args.get("mode")
        message = args.get("message")
        idem_key = args.get("idempotency_key")
        artifacts = args.get("artifacts", [])
        if not _is_nonempty_str(project) or not _is_nonempty_str(message) or not _is_nonempty_str(idem_key):
            return None, "project, message, and idempotency_key must be non-empty strings"
        if not _is_strict_int(issue):
            return None, "issue must be an integer"
        if to_role not in VALID_ROLES:
            return None, f"to must be one of {VALID_ROLES}"
        if mode not in VALID_MODES:
            return None, f"mode must be one of {VALID_MODES}"
        if not isinstance(artifacts, list) or not all(isinstance(a, str) for a in artifacts):
            return None, "artifacts must be a list of strings"
        return {
            "action": "send",
            "project": project,
            "issue": issue,
            "to": to_role,
            "mode": mode,
            "message": message,
            "artifacts": artifacts,
            "idempotencyKey": idem_key,
        }, None

    if name == "role_hub_wait":
        task_id = args.get("task_id")
        timeout = args.get("timeout", 180)
        if not _is_nonempty_str(task_id):
            return None, "task_id is required and must be a non-empty string"
        if not _is_strict_int(timeout) or not (1 <= timeout <= 600):
            return None, "timeout must be an integer between 1 and 600"
        return {"action": "wait", "taskId": task_id, "timeout": timeout}, None

    if name == "role_hub_ticket_create":
        from role_hub.core.tickets import validate_desktop_extra_labels, validate_repo_path_lexical

        repo_path, repo_err = validate_repo_path_lexical(args.get("repo_path"))
        if repo_err is not None or repo_path is None:
            return None, repo_err or "repo_path is required"
        project = args.get("project")
        if project is not None and not _is_nonempty_str(project):
            return None, "project must be a non-empty string if provided"
        dry_run = args.get("dry_run", False)
        if not isinstance(dry_run, bool):
            return None, "dry_run must be a boolean"
        title = args.get("title")
        ticket_type = args.get("type", "feature")
        idem_key = args.get("idempotency_key")
        summary = args.get("summary", "")
        if not _is_nonempty_str(title) or not _is_nonempty_str(idem_key):
            return None, "title and idempotency_key must be non-empty strings"
        if ticket_type not in ("feature", "bug", "chore"):
            return None, "type must be one of ('feature', 'bug', 'chore')"
        if not isinstance(summary, str):
            return None, "summary must be a string"
        list_fields = ("in_scope", "out_of_scope", "acceptance", "related_refs", "extra_labels")
        for lf in list_fields:
            val = args.get(lf, [])
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                return None, f"{lf} must be a list of strings"

        cleaned_extra = [x.strip() for x in args.get("extra_labels", []) if x.strip()]
        label_err = validate_desktop_extra_labels(cleaned_extra)
        if label_err is not None:
            return None, label_err
        return {
            "action": "ticket_create",
            "repoPath": repo_path,
            "project": project,
            "dryRun": dry_run,
            "title": title,
            "type": ticket_type,
            "summary": summary,
            "inScope": args.get("in_scope", []),
            "outOfScope": args.get("out_of_scope", []),
            "acceptance": args.get("acceptance", []),
            "relatedRefs": args.get("related_refs", []),
            "extraLabels": args.get("extra_labels", []),
            "idempotencyKey": idem_key,
        }, None

    if name == "role_hub_tickets":
        project = args.get("project")
        state = args.get("state", "all")
        limit = args.get("limit", 15)
        query = args.get("query", "")
        if project is not None and not _is_nonempty_str(project):
            return None, "project must be a non-empty string"
        if state not in ("open", "closed", "all"):
            return None, "state must be one of ('open', 'closed', 'all')"
        if not _is_strict_int(limit) or not (1 <= limit <= 50):
            return None, "limit must be an integer between 1 and 50"
        if not isinstance(query, str):
            return None, "query must be a string"
        return {"action": "tickets", "project": project, "state": state, "limit": limit, "query": query}, None

    return None, f"unknown tool: {name}"


def handle_jsonrpc_message(
    msg: Any,
    *,
    socket_path: str,
    token_loader: Callable[[], str],
) -> dict[str, Any] | None:
    """Handle a single JSON-RPC 2.0 MCP message; return None for notifications."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        msg_id = msg.get("id") if isinstance(msg, dict) else None
        return _jsonrpc_error(msg_id, -32600, "Invalid Request")

    method: str = msg["method"]
    if "id" not in msg or method.startswith("notifications/"):
        return None
    msg_id = msg["id"]

    if method == "initialize":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        requested = params.get("protocolVersion")
        negotiated = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else "2024-11-05"
        return _jsonrpc_result(
            msg_id,
            {"protocolVersion": negotiated, "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO},
        )

    if method == "ping":
        return _jsonrpc_result(msg_id, {})

    if method == "tools/list":
        return _jsonrpc_result(msg_id, {"tools": MCP_TOOLS})

    if method == "tools/call":
        params = msg.get("params")
        if not isinstance(params, dict):
            return _jsonrpc_error(msg_id, -32602, "params must be an object")
        name = params.get("name")
        raw_args = params.get("arguments", {})
        if not isinstance(name, str) or name not in _TOOL_NAMES:
            return _jsonrpc_error(msg_id, -32602, f"unknown tool: {name}")
        if not isinstance(raw_args, dict):
            return _jsonrpc_error(msg_id, -32602, "arguments must be an object")
        payload, err = _build_ipc_payload(name, raw_args)
        if err is not None or payload is None:
            return _jsonrpc_error(msg_id, -32602, err or "invalid tool arguments")
        resp = dispatch_mcp_call(socket_path, token_loader(), payload)
        return _jsonrpc_result(
            msg_id,
            {
                "content": [{"type": "text", "text": json.dumps(resp, ensure_ascii=False)}],
                "isError": not bool(resp.get("ok")),
            },
        )

    return _jsonrpc_error(msg_id, -32601, f"Method not found: {method}")


def main() -> int:
    sock_path = os.environ.get("ROLE_HUB_SOCKET", str(Path.home() / ".role-hub" / "bridge.sock"))
    token_file = Path(os.environ.get("ROLE_HUB_TOKEN_FILE", str(Path.home() / ".role-hub" / "bridge.token")))
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            print(json.dumps(_jsonrpc_error(None, -32700, "Parse error"), ensure_ascii=False), flush=True)
            continue
        out = handle_jsonrpc_message(
            msg,
            socket_path=sock_path,
            token_loader=lambda: _load_bridge_token(token_file),
        )
        if out is not None:
            print(json.dumps(out, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
