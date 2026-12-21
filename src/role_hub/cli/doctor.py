"""role-hub doctor environment & static role-harness preflight check."""

from __future__ import annotations

import argparse
import json
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

import yaml

from role_hub.core.models import ok_envelope

STATIC_ROLES = ("product", "designer", "architect", "dev-hotfix", "qa")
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


def run_doctor(*, repo_root: Path, offline: bool = False, state_dir: Path | None = None) -> dict[str, Any]:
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

    if offline:
        checks["telegram"] = {"ok": True, "status": "SKIPPED", "reason": "offline mode"}
    else:
        checks["telegram"] = {"ok": False, "status": "BLOCKED", "reason": "Stage B TG Bot not yet configured"}

    overall_ok = (
        checks["python"]["ok"]
        and checks["constraints"]["ok"]
        and checks["socket_mode"]["ok"]
        and (checks["roles"]["ok"] or (offline and checks["roles"]["status"] == "PENDING"))
    )
    return ok_envelope({"ok": overall_ok, "offline": offline, "checks": checks}).to_dict()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="role-hub environment doctor")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    result = run_doctor(
        repo_root=Path(args.repo),
        offline=args.offline,
        state_dir=Path(args.state_dir) if args.state_dir else None,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        data = result["data"] or {}
        print(f"role-hub doctor ok={data.get('ok')} offline={data.get('offline')}")
    return 0 if (result["data"] or {}).get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
