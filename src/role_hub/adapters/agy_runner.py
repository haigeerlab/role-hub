"""Headless agy CLI runner using G0-1 verified flags, sandbox isolation, and killpg (C03, C05)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from role_hub.core.models import ErrorCode, ProcessFingerprint
from role_hub.core.parsers import redact_secrets

STRIPPED_ENV_KEYS = frozenset(
    {
        "TG_BOT_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "ROLE_HUB_BRIDGE_TOKEN",
        "ROLE_HUB_TG_TOKEN",
        "GH_TOKEN",
        "GITHUB_TOKEN",
    }
)


def compute_cmd_fingerprint(argv: list[str]) -> str:
    joined = "\x00".join(argv)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:24]


def build_agy_command(
    prompt: str,
    schema_path: str | Path,
    *,
    agy_bin: str = "agy",
    mode: str = "plan",
    effort: str = "medium",
    timeout_sec: int = 300,
    model: str | None = None,
    conversation_id: str | None = None,
    sandbox: bool = True,
    add_dirs: tuple[str | Path, ...] | list[str | Path] = (),
    project: str | None = None,
) -> list[str]:
    """Build standalone headless agy argv verified in G0-1 (no --server flag)."""
    argv = [
        agy_bin,
        "-p",
        prompt,
        "--output-format",
        "stream-json",
        "--json-schema",
        str(schema_path),
        "--mode",
        mode,
        "--effort",
        effort,
        "--print-timeout",
        f"{max(1, int(timeout_sec))}s",
    ]
    if model and model.strip():
        argv.extend(["--model", model.strip()])
    seen_dirs: set[str] = set()
    for raw_dir in add_dirs:
        dstr = str(raw_dir).strip()
        if dstr and dstr not in seen_dirs:
            seen_dirs.add(dstr)
            argv.extend(["--add-dir", dstr])
    if project and project.strip():
        argv.extend(["--project", project.strip()])
    if sandbox:
        argv.append("--sandbox")
    if conversation_id:
        argv.extend(["-r", conversation_id])
    return argv


def build_isolated_env(
    empty_gh_config_dir: str | Path,
    *,
    base_env: dict[str, str] | None = None,
    readonly_gh_token: str | None = None,
) -> dict[str, str]:
    """Strip gateway secrets, bridge token, and writable GitHub creds (C03, AB-09)."""
    source = dict(os.environ if base_env is None else base_env)
    cleaned = {k: v for k, v in source.items() if k not in STRIPPED_ENV_KEYS and not k.startswith("ROLE_HUB_")}
    cleaned["GH_CONFIG_DIR"] = str(empty_gh_config_dir)
    if readonly_gh_token:
        cleaned["GH_TOKEN"] = readonly_gh_token
    return cleaned


def build_sandbox_exec_prefix(deny_dir: str | Path, profile_path: Path) -> list[str] | None:
    """Create a macOS sandbox-exec deny profile blocking access to ~/.role-hub/ when available."""
    sb_bin = shutil.which("sandbox-exec")
    if not sb_bin:
        return None
    resolved_deny = str(Path(deny_dir).resolve()).replace("\\", "\\\\").replace('"', '\\"')
    profile_text = f'(version 1)\n(allow default)\n(deny file-read* file-write* (subpath "{resolved_deny}"))\n'
    profile_path.write_text(profile_text, encoding="utf-8")
    os.chmod(profile_path, 0o600)
    return [sb_bin, "-f", str(profile_path)]


def parse_stream_json(stdout: str) -> tuple[dict[str, Any] | None, str | None, dict[str, Any]]:
    """Parse NDJSON output from `agy -p --output-format stream-json`."""
    conv_id: str | None = None
    usage: dict[str, Any] = {}
    structured: dict[str, Any] | None = None
    result_status: str | None = None

    for line in stdout.splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        etype = event.get("event")
        if etype == "init" and isinstance(event.get("conversation_id"), str):
            conv_id = event["conversation_id"]
        elif etype == "result" and isinstance(event.get("result"), dict):
            res = event["result"]
            if isinstance(res.get("conversation_id"), str):
                conv_id = res["conversation_id"]
            if isinstance(res.get("usage"), dict):
                usage = res["usage"]
            result_status = str(res.get("status", ""))
            if isinstance(res.get("structured_output"), dict):
                structured = res["structured_output"]

    if structured is not None and result_status in (None, "", "SUCCESS"):
        return structured, conv_id, usage
    return None, conv_id, usage


def kill_process_group(pgid: int, *, grace_sec: float = 3.0) -> None:
    """Terminate an entire session process group (SIGTERM -> SIGKILL)."""
    if pgid <= 0 or pgid == os.getpgrp():
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + grace_sec
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return


def inspect_live_process(pgid: int) -> ProcessFingerprint | None:
    """Inspect a live process group via `ps` returning (pgid, start_epoch_hint, cmd_fingerprint)."""
    if pgid <= 0:
        return None
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return None
    except PermissionError:
        return None
    proc = subprocess.run(
        ["ps", "-o", "lstart=", "-o", "command=", "-p", str(pgid)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    line = proc.stdout.strip()
    parts = line.split()
    if len(parts) < 6:
        return None
    lstart = " ".join(parts[:5])
    cmd = " ".join(parts[5:])
    start_hash = int(hashlib.sha256(lstart.encode("utf-8")).hexdigest()[:12], 16)
    cmd_fp = hashlib.sha256(cmd.encode("utf-8")).hexdigest()[:24]
    return ProcessFingerprint(pgid=pgid, proc_start_time=start_hash, cmd_fingerprint=cmd_fp)


class AgyRunner:
    """Runs isolated headless agy calls and probes subscription health via `agy usage`."""

    def __init__(
        self,
        *,
        agy_bin: str = "agy",
        state_dir: str | Path | None = None,
        use_sandbox_exec: bool = False,
    ) -> None:
        self._agy_bin = agy_bin
        self._state_dir = Path(state_dir) if state_dir else None
        self._use_sandbox_exec = use_sandbox_exec

    def check_health(self, *, timeout_sec: float = 15.0) -> dict[str, Any]:
        """0-token subscription health probe using `agy usage` (verified in G0-1)."""
        try:
            proc = subprocess.run(
                [self._agy_bin, "usage"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec,
                shell=False,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "ok": False,
                "error_code": ErrorCode.ERR_AGY_OFFLINE.value,
                "detail": redact_secrets(str(exc)),
            }
        output = redact_secrets((proc.stdout or proc.stderr or "").strip())
        if proc.returncode != 0:
            lowered = output.lower()
            code = (
                ErrorCode.ERR_QUOTA_EXCEEDED if "quota" in lowered or "limit" in lowered else ErrorCode.ERR_AGY_OFFLINE
            )
            return {"ok": False, "error_code": code.value, "detail": output[:300]}
        return {"ok": True, "error_code": None, "detail": output[:300]}

    async def acheck_health(self, *, timeout_sec: float = 15.0) -> dict[str, Any]:
        return await asyncio.to_thread(self.check_health, timeout_sec=timeout_sec)

    def run_role(
        self,
        prompt: str,
        schema_path: str | Path,
        *,
        cwd: str | Path,
        empty_gh_config_dir: str | Path,
        mode: str = "plan",
        effort: str = "medium",
        timeout_sec: int = 300,
        model: str | None = None,
        conversation_id: str | None = None,
        readonly_gh_token: str | None = None,
        on_start: Any | None = None,
        extra_secrets: tuple[str, ...] = (),
        subprocess_grace_sec: float = 10.0,
        add_dirs: tuple[str | Path, ...] | list[str | Path] = (),
        project: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        argv = build_agy_command(
            prompt,
            schema_path,
            agy_bin=self._agy_bin,
            mode=mode,
            effort=effort,
            timeout_sec=timeout_sec,
            model=model,
            conversation_id=conversation_id,
            sandbox=True,
            add_dirs=add_dirs,
            project=project,
        )
        profile_path: Path | None = None
        if self._use_sandbox_exec:
            if self._state_dir is None:
                return {
                    "ok": False,
                    "error_code": ErrorCode.ERR_CONTRACT_INVALID.value,
                    "message": "state_dir is required when use_sandbox_exec=True",
                    "structured_output": None,
                    "conversation_id": None,
                    "usage": {},
                }
            profile_path = Path(empty_gh_config_dir) / "deny_state.sb"
            prefix = build_sandbox_exec_prefix(self._state_dir, profile_path)
            if prefix is None:
                return {
                    "ok": False,
                    "error_code": ErrorCode.ERR_AGY_OFFLINE.value,
                    "message": "sandbox-exec is required when use_sandbox_exec=True (fail-closed)",
                    "structured_output": None,
                    "conversation_id": None,
                    "usage": {},
                }
            argv = [*prefix, *argv]

        env = build_isolated_env(empty_gh_config_dir, readonly_gh_token=readonly_gh_token)
        if cancel_event is not None and cancel_event.is_set():
            return {
                "ok": False,
                "error_code": "CANCELLED",
                "cancelled": True,
                "message": "cancelled by owner",
                "structured_output": None,
                "conversation_id": None,
                "usage": {},
            }
        proc = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            start_new_session=True,
        )
        pgid = os.getpgid(proc.pid)
        fp = inspect_live_process(pgid) or ProcessFingerprint(
            pgid=pgid,
            proc_start_time=int(time.time()),
            cmd_fingerprint=compute_cmd_fingerprint(argv),
        )
        if on_start is not None:
            on_start(fp)
        try:
            stdout, stderr = proc.communicate(timeout=timeout_sec + subprocess_grace_sec)
        except subprocess.TimeoutExpired:
            kill_process_group(pgid)
            if proc.poll() is None:
                proc.kill()
            proc.communicate()
            return {
                "ok": False,
                "error_code": ErrorCode.ERR_TIMEOUT.value,
                "timeout_kind": "EXEC_TIMEOUT",
                "message": f"agy execution exceeded {timeout_sec}s",
                "structured_output": None,
                "conversation_id": None,
                "usage": {},
            }
        finally:
            if profile_path is not None:
                profile_path.unlink(missing_ok=True)

        safe_err = redact_secrets((stderr or "").strip(), extra_secrets)
        if proc.returncode != 0:
            if cancel_event is not None and cancel_event.is_set():
                return {
                    "ok": False,
                    "error_code": "CANCELLED",
                    "cancelled": True,
                    "message": "cancelled by owner",
                    "structured_output": None,
                    "conversation_id": None,
                    "usage": {},
                }
            lowered = (safe_err + " " + redact_secrets(stdout or "", extra_secrets)).lower()
            code = (
                ErrorCode.ERR_QUOTA_EXCEEDED
                if ("quota" in lowered or "rate limit" in lowered)
                else ErrorCode.ERR_AGY_OFFLINE
            )
            return {
                "ok": False,
                "error_code": code.value,
                "message": safe_err[:400] or f"agy exited with code {proc.returncode}",
                "structured_output": None,
                "conversation_id": None,
                "usage": {},
            }

        structured, conv_id, usage = parse_stream_json(stdout or "")
        if structured is None:
            return {
                "ok": False,
                "error_code": ErrorCode.ERR_CONTRACT_INVALID.value,
                "message": "agy stream-json missing valid result.structured_output",
                "structured_output": None,
                "conversation_id": conv_id,
                "usage": usage,
            }
        return {
            "ok": True,
            "error_code": None,
            "message": "",
            "structured_output": structured,
            "conversation_id": conv_id,
            "usage": usage,
        }

    async def arun_role(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self.run_role, *args, **kwargs)
