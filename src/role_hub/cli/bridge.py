"""role-hub-bridge CLI (send / wait / inbox / status) with exit codes 0/1/2/124."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

from role_hub.adapters.ipc_server import send_ipc_request
from role_hub.core.models import SCHEMA_VERSION, ErrorCode, error_envelope
from role_hub.core.parsers import redact_secrets


def _exit_code_for_envelope(resp: dict[str, Any]) -> int:
    if resp.get("ok"):
        return 0
    err = resp.get("error") or {}
    code = err.get("code")
    if code == ErrorCode.ERR_TIMEOUT.value:
        return 124
    if code == ErrorCode.ERR_CONTRACT_INVALID.value:
        return 2
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="role-hub desktop bridge CLI")
    parser.add_argument("--socket", default=str(Path.home() / ".role-hub" / "bridge.sock"))
    parser.add_argument("--token-file", default=str(Path.home() / ".role-hub" / "bridge.token"))
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_send = sub.add_parser("send")
    p_send.add_argument("--project", required=True)
    p_send.add_argument("--issue", type=int, required=True)
    p_send.add_argument("--to", required=True)
    p_send.add_argument("--mode", choices=["sync_wait", "async_fire"], required=True)
    p_send.add_argument("--message", required=True)
    p_send.add_argument("--artifacts", default="")
    p_send.add_argument("--idempotency-key", required=True)

    p_wait = sub.add_parser("wait")
    p_wait.add_argument("--task-id", required=True)
    p_wait.add_argument("--timeout", type=int, default=180)

    p_inbox = sub.add_parser("inbox")
    p_inbox.add_argument("--project", required=True)
    p_inbox.add_argument("--issue", type=int, default=None)
    p_inbox.add_argument("--unread-only", action="store_true")

    p_status = sub.add_parser("status")
    p_status.add_argument("--project", default=None)

    p_tcreate = sub.add_parser("ticket-create")
    p_tcreate.add_argument("--repo-path", required=True)
    p_tcreate.add_argument("--project", default=None)
    p_tcreate.add_argument("--title", required=True)
    p_tcreate.add_argument("--type", choices=["feature", "bug", "chore"], default="feature")
    p_tcreate.add_argument("--summary", default="")
    p_tcreate.add_argument("--in-scope", action="append", default=[])
    p_tcreate.add_argument("--out-of-scope", action="append", default=[])
    p_tcreate.add_argument("--acceptance", action="append", default=[])
    p_tcreate.add_argument("--related-ref", action="append", default=[])
    p_tcreate.add_argument("--label", action="append", default=[])
    p_tcreate.add_argument("--dry-run", action="store_true")
    p_tcreate.add_argument("--idempotency-key", required=True)

    p_tickets = sub.add_parser("tickets")
    p_tickets.add_argument("--project", default=None)
    p_tickets.add_argument("--state", choices=["open", "closed", "all"], default="all")
    p_tickets.add_argument("--limit", type=int, default=15)
    p_tickets.add_argument("--query", default="")

    args = parser.parse_args(argv)
    token = os.environ.get("ROLE_HUB_BRIDGE_TOKEN") or (
        Path(args.token_file).read_text(encoding="utf-8").strip() if Path(args.token_file).exists() else ""
    )
    if args.cmd == "send":
        arts = [a.strip() for a in args.artifacts.split(",") if a.strip()]
        payload: dict[str, Any] = {
            "schemaVersion": SCHEMA_VERSION,
            "action": "send",
            "project": args.project,
            "issue": args.issue,
            "to": args.to,
            "mode": args.mode,
            "message": args.message,
            "artifacts": arts,
            "idempotencyKey": args.idempotency_key,
        }
    elif args.cmd == "wait":
        payload = {"schemaVersion": SCHEMA_VERSION, "action": "wait", "taskId": args.task_id, "timeout": args.timeout}
    elif args.cmd == "inbox":
        payload = {
            "schemaVersion": SCHEMA_VERSION,
            "action": "inbox",
            "project": args.project,
            "issue": args.issue,
            "unreadOnly": args.unread_only,
        }
    elif args.cmd == "ticket-create":
        payload = {
            "schemaVersion": SCHEMA_VERSION,
            "action": "ticket_create",
            "repoPath": args.repo_path,
            "project": args.project,
            "dryRun": args.dry_run,
            "title": args.title,
            "type": args.type,
            "summary": args.summary,
            "inScope": args.in_scope,
            "outOfScope": args.out_of_scope,
            "acceptance": args.acceptance,
            "relatedRefs": args.related_ref,
            "extraLabels": args.label,
            "idempotencyKey": args.idempotency_key,
        }
    elif args.cmd == "tickets":
        payload = {
            "schemaVersion": SCHEMA_VERSION,
            "action": "tickets",
            "project": args.project,
            "state": args.state,
            "limit": args.limit,
            "query": args.query,
        }
    else:
        payload = {"schemaVersion": SCHEMA_VERSION, "action": "status", "project": args.project}

    ipc_timeout = float(args.timeout) + 5.0 if args.cmd == "wait" and args.timeout > 0 else 30.0
    try:
        resp = send_ipc_request(args.socket, token, payload, timeout=ipc_timeout)
    except (OSError, ValueError) as exc:
        safe_msg = redact_secrets(str(exc), (token,)) if token else redact_secrets(str(exc))
        resp = error_envelope(ErrorCode.ERR_AGY_OFFLINE, f"bridge socket unavailable: {safe_msg}").to_dict()
    print(json.dumps(resp, ensure_ascii=False))
    return _exit_code_for_envelope(resp)


if __name__ == "__main__":
    raise SystemExit(main())
