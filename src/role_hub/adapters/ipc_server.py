"""Unix Domain Socket IPC server (0600 + peer UID check + per-client token) (C03, AB-09)."""

from __future__ import annotations

import asyncio
import ctypes
import hmac
import json
import os
import secrets
import socket
import struct
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable

from role_hub.core.models import SCHEMA_VERSION, TICKET_CREATE_CONTRACT_VERSION, ErrorCode, error_envelope
from role_hub.core.parsers import redact_secrets, validate_bridge_request

RequestHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def get_peer_uid(sock: socket.socket) -> int | None:
    """Retrieve connected Unix-socket peer UID via getpeereid (macOS/BSD) or SO_PEERCRED (Linux)."""
    if sys.platform == "darwin" or "bsd" in sys.platform:
        libc = ctypes.CDLL(None)
        uid = ctypes.c_uint32()
        gid = ctypes.c_uint32()
        res = libc.getpeereid(sock.fileno(), ctypes.byref(uid), ctypes.byref(gid))
        if res != 0:
            return None
        return int(uid.value)
    so_peercred = getattr(socket, "SO_PEERCRED", None)
    if so_peercred is not None:
        raw = sock.getsockopt(socket.SOL_SOCKET, so_peercred, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", raw)
        return int(uid)
    return None


def generate_and_save_client_token(token_path: str | Path) -> str:
    """Generate a CSPRNG per-client token and save it with 0600 permissions."""
    path = Path(token_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    token = secrets.token_urlsafe(32)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token)
    os.chmod(path, 0o600)
    return token


class BridgeIpcServer:
    """Unix-socket-only IPC server for AGY desktop MCP/CLI bridge."""

    def __init__(
        self,
        socket_path: str | Path,
        client_token: str,
        handler: RequestHandler,
    ) -> None:
        if not client_token:
            raise ValueError("bridge client_token must not be empty")
        self._socket_path = Path(socket_path)
        self._client_token = client_token
        self._handler = handler
        self._server: asyncio.AbstractServer | None = None
        self._expected_uid = os.getuid()

    @property
    def socket_path(self) -> Path:
        return self._socket_path

    async def start(self) -> None:
        self._socket_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self._socket_path.parent, 0o700)
        if self._socket_path.exists():
            self._socket_path.unlink()
        self._server = await asyncio.start_unix_server(
            self._handle_client,
            path=str(self._socket_path),
            limit=1024 * 1024,
        )
        os.chmod(self._socket_path, 0o600)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self._socket_path.exists():
            self._socket_path.unlink()

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            sock = writer.get_extra_info("socket")
            peer_uid = get_peer_uid(sock) if sock is not None else None
            if peer_uid is None or peer_uid != self._expected_uid:
                await self._send_json(
                    writer,
                    error_envelope(ErrorCode.ERR_AUTH_DENIED, "peer UID mismatch").to_dict(),
                )
                return

            line = await asyncio.wait_for(reader.readline(), timeout=15.0)
            if not line:
                return
            try:
                raw_req = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                await self._send_json(
                    writer,
                    error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "invalid JSON payload").to_dict(),
                )
                return

            if not isinstance(raw_req, dict):
                await self._send_json(
                    writer,
                    error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "request must be a JSON object").to_dict(),
                )
                return

            supplied_token = raw_req.get("clientToken")
            if not isinstance(supplied_token, str) or not hmac.compare_digest(supplied_token, self._client_token):
                await self._send_json(
                    writer,
                    error_envelope(ErrorCode.ERR_AUTH_DENIED, "missing or invalid bridge client token").to_dict(),
                )
                return

            req_body = {k: v for k, v in raw_req.items() if k != "clientToken"}
            validated, err_code, err_msg = validate_bridge_request(req_body)
            if err_code is not None or validated is None:
                await self._send_json(
                    writer,
                    error_envelope(err_code or ErrorCode.ERR_CONTRACT_INVALID, err_msg or "invalid request").to_dict(),
                )
                return

            response = await self._handler(validated)
            await self._send_json(writer, response)
        except Exception as exc:
            await self._send_json(
                writer,
                error_envelope(
                    ErrorCode.ERR_CONTRACT_INVALID,
                    f"bridge handler error: {redact_secrets(str(exc), (self._client_token,))}",
                ).to_dict(),
            )
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                return

    @staticmethod
    async def _send_json(writer: asyncio.StreamWriter, payload: dict[str, Any]) -> None:
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        writer.write(encoded)
        await writer.drain()


def send_ipc_request(
    socket_path: str | Path,
    client_token: str,
    payload: dict[str, Any],
    *,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Synchronous Unix-socket client helper for role-hub-bridge CLI."""
    if payload.get("action") == "ticket_create":
        probe = send_ipc_request(
            socket_path, client_token, {"schemaVersion": SCHEMA_VERSION, "action": "status"}, timeout=timeout
        )
        if not probe.get("ok"):
            return probe
        if (probe.get("data") or {}).get("ticketCreateContractVersion") != TICKET_CREATE_CONTRACT_VERSION:
            return error_envelope(
                ErrorCode.ERR_CONTRACT_INVALID,
                "Running role-hub daemon lacks the safe ticket-create contract; restart the updated daemon.",
            ).to_dict()
    req = dict(payload)
    req["clientToken"] = client_token
    wire = (json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(socket_path))
        sock.sendall(wire)
        chunks: list[bytes] = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if b"\n" in chunk:
                break
    raw = b"".join(chunks).decode("utf-8").strip()
    return json.loads(raw)
