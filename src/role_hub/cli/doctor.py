"""role-hub doctor environment & static role-harness preflight check."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

import yaml

from role_hub.adapters.agy_runner import AgyRunner
from role_hub.adapters.github import GitHubAdapter
from role_hub.adapters.telegram import TelegramAdapter
from role_hub.core.models import ok_envelope
from role_hub.core.parsers import redact_secrets
from role_hub.orchestrator.dispatcher import load_projects_config

STATIC_ROLES = ("product", "designer", "architect", "dev-hotfix", "qa", "security")
REQUIRED_ROLE_FILES = ("persona.md", "contract.yaml", "tools.yaml", "check.py")


def validate_roles_dir(roles_dir: Path) -> dict[str, Any]:
    missing: list[str] = []
    invalid: list[str] = []
    if not roles_dir.is_dir():
        return {"ok": False, "status": "PENDING", "missing": list(STATIC_ROLES), "invalid": []}
    for role in STATIC_ROLES:
        rdir = roles_dir / role
        if not rdir.is_dir():
            missing.append(role)
            continue
        for fname in REQUIRED_ROLE_FILES:
            fpath = rdir / fname
            if not fpath.is_file():
                missing.append(f"{role}/{fname}")
                continue
            if fname.endswith(".yaml"):
                try:
                    data = yaml.safe_load(fpath.read_text(encoding="utf-8"))
                    if not isinstance(data, dict) or data.get("schemaVersion") != 1:
                        invalid.append(f"{role}/{fname}: schemaVersion must be 1")
                except yaml.YAMLError as exc:
                    invalid.append(f"{role}/{fname}: {exc}")
    ok = not missing and not invalid
    return {"ok": ok, "status": "PASS" if ok else "FAIL", "missing": missing, "invalid": invalid}


def _load_tg_token(state_dir: Path | None) -> tuple[str, str]:
    """Load Telegram Bot token from env or 0600 state file without exposing its value."""
    env_tok = os.environ.get("ROLE_HUB_TG_TOKEN", "").strip()
    if env_tok:
        return env_tok, "env"
    if state_dir is None:
        return "", "missing"
    token_file = state_dir / "tg.token"
    if not token_file.is_file():
        return "", "missing"
    mode = stat.S_IMODE(token_file.stat().st_mode)
    if mode != 0o600:
        return "", f"bad_mode:{oct(mode)}"
    return token_file.read_text(encoding="utf-8").strip(), "file:0600"


def run_doctor(
    *,
    repo_root: Path,
    offline: bool = False,
    state_dir: Path | None = None,
    config_path: Path | None = None,
    telegram_factory: Any | None = None,
    github_adapter: Any | None = None,
    agy_runner: Any | None = None,
) -> dict[str, Any]:
    checks: dict[str, Any] = {}
    checks["python"] = {
        "ok": sys.version_info >= (3, 10),
        "version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
    }
    checks["constraints"] = {
        "ok": (repo_root / "CONSTRAINTS.md").is_file(),
        "path": "CONSTRAINTS.md",
    }
    checks["roles"] = validate_roles_dir(repo_root / "roles")
    checks["agy_bin"] = {"ok": shutil.which("agy") is not None, "status": "PASS" if shutil.which("agy") else "BLOCKED"}
    checks["gh_bin"] = {"ok": shutil.which("gh") is not None, "status": "PASS" if shutil.which("gh") else "BLOCKED"}

    if state_dir is not None and (state_dir / "bridge.sock").exists():
        mode = stat.S_IMODE((state_dir / "bridge.sock").stat().st_mode)
        checks["socket_mode"] = {"ok": mode == 0o600, "mode": oct(mode)}
    else:
        checks["socket_mode"] = {"ok": True, "status": "SKIPPED"}

    cfg_file = config_path or ((state_dir / "projects.yaml") if state_dir is not None else None)
    if cfg_file is not None and cfg_file.is_file():
        try:
            projects = load_projects_config(cfg_file)
            checks["projects_config"] = {"ok": True, "status": "PASS", "projectCount": len(projects)}
        except (OSError, ValueError, KeyError, yaml.YAMLError) as exc:
            checks["projects_config"] = {"ok": False, "status": "FAIL", "error": redact_secrets(str(exc))[:200]}
    else:
        checks["projects_config"] = {"ok": offline, "status": "SKIPPED" if offline else "BLOCKED"}

    if offline:
        checks["telegram"] = {"ok": True, "status": "SKIPPED", "reason": "offline mode"}
        checks["gh_auth"] = {"ok": True, "status": "SKIPPED", "reason": "offline mode"}
        checks["agy_health"] = {"ok": True, "status": "SKIPPED", "reason": "offline mode"}
    else:
        token, token_source = _load_tg_token(state_dir)
        if not token:
            checks["telegram"] = {
                "ok": False,
                "status": "BLOCKED",
                "reason": f"TG token unavailable ({token_source})",
            }
        else:
            try:
                tg = telegram_factory(token) if telegram_factory is not None else TelegramAdapter(token)
                me = tg.get_me()
                can_read = bool(me.get("can_read_all_group_messages"))
                checks["telegram"] = {
                    "ok": can_read,
                    "status": "PASS" if can_read else "FAIL",
                    "username": me.get("username"),
                    "can_read_all_group_messages": can_read,
                    "token_mode": token_source,
                }
            except Exception as exc:
                checks["telegram"] = {"ok": False, "status": "FAIL", "error": str(exc)[:240]}

        gh = github_adapter if github_adapter is not None else GitHubAdapter()
        try:
            gh_res = gh.check_auth()
            checks["gh_auth"] = {
                "ok": bool(gh_res.get("ok")),
                "status": "PASS" if gh_res.get("ok") else "BLOCKED",
            }
        except Exception as exc:
            checks["gh_auth"] = {"ok": False, "status": "FAIL", "error": redact_secrets(str(exc))[:200]}

        runner = agy_runner if agy_runner is not None else AgyRunner()
        health = runner.check_health()
        checks["agy_health"] = {
            "ok": bool(health.get("ok")),
            "status": "PASS" if health.get("ok") else "BLOCKED",
            "error_code": health.get("error_code"),
        }

    overall_ok = (
        checks["python"]["ok"]
        and checks["constraints"]["ok"]
        and checks["socket_mode"]["ok"]
        and (checks["roles"]["ok"] or (offline and checks["roles"]["status"] == "PENDING"))
    )
    if not offline:
        overall_ok = (
            overall_ok
            and checks["telegram"]["ok"]
            and checks["gh_auth"]["ok"]
            and checks["agy_health"]["ok"]
            and checks["projects_config"]["ok"]
        )
    return ok_envelope({"ok": overall_ok, "offline": offline, "checks": checks}).to_dict()


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "doctor":
        raw_argv = raw_argv[1:]
    parser = argparse.ArgumentParser(description="role-hub environment doctor")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--config", default=None)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(raw_argv)

    result = run_doctor(
        repo_root=Path(args.repo),
        offline=args.offline,
        state_dir=Path(args.state_dir) if args.state_dir else None,
        config_path=Path(args.config) if args.config else None,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        data = result["data"] or {}
        print(f"role-hub doctor ok={data.get('ok')} offline={data.get('offline')}")
    return 0 if (result["data"] or {}).get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
