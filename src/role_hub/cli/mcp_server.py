"""Thin stdio JSON-RPC MCP wrapper forwarding desktop tool calls over bridge.sock."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from role_hub.adapters.ipc_server import send_ipc_request
from role_hub.core.models import SCHEMA_VERSION, ErrorCode, error_envelope


def dispatch_mcp_call(socket_path: str, client_token: str, params: dict[str, Any]) -> dict[str, Any]:
    req = {"schemaVersion": SCHEMA_VERSION, **params}
    try:
        return send_ipc_request(socket_path, client_token, req)
    except OSError as exc:
        return error_envelope(ErrorCode.ERR_AGY_OFFLINE, f"bridge unavailable: {exc}").to_dict()


def main() -> int:
    sock_path = os.environ.get("ROLE_HUB_SOCKET", str(Path.home() / ".role-hub" / "bridge.sock"))
    token_file = Path(os.environ.get("ROLE_HUB_TOKEN_FILE", str(Path.home() / ".role-hub" / "bridge.token")))
    token = os.environ.get("ROLE_HUB_BRIDGE_TOKEN") or (
        token_file.read_text(encoding="utf-8").strip() if token_file.exists() else ""
    )
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        req = json.loads(raw)
        resp = dispatch_mcp_call(sock_path, token, req)
        print(json.dumps(resp, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
