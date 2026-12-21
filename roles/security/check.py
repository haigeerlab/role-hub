#!/usr/bin/env python3
"""Deterministic gate script for roles/security/ (stdlib only, no LLM)."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

_SEC_ID_RE = re.compile(r"^SEC-[1-9][0-9]*$")
_ALLOWED_PREFIXES = ("docs/", "spec/", "adr/", "schemas/")
_ALLOWED_SUFFIXES = (".md", ".yaml", ".yml", ".json")
_FORBIDDEN_PREFIXES = (".github/", ".harness/", "src/", "apps/", "packages/", "roles/")

_SECRET_OR_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("telegram_token", re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})\b")),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{12,}")),
    ("local_home_path", re.compile(r"/(?:Users|home)/[^/\s'\"]+")),
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)


def _is_allowed_doc_path(rel_path: str) -> bool:
    if "\x00" in rel_path or "\\" in rel_path or rel_path.startswith("/"):
        return False
    norm = rel_path.removeprefix("./")
    if not norm or norm.startswith(_FORBIDDEN_PREFIXES):
        return False
    if any(seg in ("", ".", "..") for seg in norm.split("/")):
        return False
    if not norm.endswith(_ALLOWED_SUFFIXES):
        return False
    if "/" not in norm:
        return norm.endswith(".md")
    return norm.startswith(_ALLOWED_PREFIXES)


def _scan_sensitive_text(field_name: str, value: object, errors: list[str]) -> None:
    if not isinstance(value, str) or not value:
        return
    for kind, pattern in _SECRET_OR_PATH_PATTERNS:
        if pattern.search(value):
            errors.append(f"sensitive {kind} detected in {field_name}")


def check_security_result(
    result: dict[str, object],
    changed_files: list[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    action = str(result.get("signoffAction", "NONE"))
    status = str(result.get("status", ""))
    if action == "REQUEST_CLOSE":
        errors.append("security is forbidden from REQUEST_CLOSE")
    if action == "GRANT" and status != "PASS":
        errors.append(f"signoff:security GRANT requires status=PASS (got '{status}')")

    _scan_sensitive_text("summary", result.get("summary"), errors)
    _scan_sensitive_text("ownerReason", result.get("ownerReason"), errors)

    items = result.get("checklistItems", [])
    if isinstance(items, list):
        for idx, item in enumerate(items):
            cid = str(item.get("id", "")) if isinstance(item, dict) else ""
            if not _SEC_ID_RE.match(cid):
                errors.append(f"invalid checklist id '{cid}': must match ^SEC-[1-9][0-9]*$")
            if isinstance(item, dict):
                if action == "GRANT" and item.get("checked") is not True:
                    errors.append(f"unchecked item [{cid}] blocks signoff:security GRANT")
                _scan_sensitive_text(f"checklistItems[{idx}].text", item.get("text"), errors)

    for rel in changed_files or []:
        if not _is_allowed_doc_path(rel):
            errors.append(f"security modified forbidden business code path: {rel}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--result", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--changed-files", required=True)
    args = parser.parse_args(argv)
    result = json.loads(Path(args.result).read_text(encoding="utf-8"))
    if not isinstance(result, dict):
        print(
            json.dumps(
                {"role": "security", "ok": False, "errors": ["result must be a JSON object"]},
                ensure_ascii=False,
            )
        )
        return 1
    cf_path = Path(args.changed_files)
    if not cf_path.is_file():
        print(
            json.dumps(
                {"role": "security", "ok": False, "errors": [f"changed-files missing: {cf_path.name}"]},
                ensure_ascii=False,
            )
        )
        return 1
    changed = [ln.strip() for ln in cf_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    errors = check_security_result(result, changed)
    print(json.dumps({"role": "security", "ok": not errors, "errors": errors}, ensure_ascii=False))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
