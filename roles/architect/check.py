#!/usr/bin/env python3
"""Deterministic gate script for roles/architect/ (stdlib only, no LLM)."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

_ARCH_ID_RE = re.compile(r"^ARCH-[1-9][0-9]*$")
_ALLOWED_PREFIXES = ("docs/", "spec/", "adr/", "schemas/")
_ALLOWED_SUFFIXES = (".md", ".yaml", ".yml", ".json")
_FORBIDDEN_PREFIXES = (".github/", ".harness/", "src/", "apps/", "packages/", "roles/")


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


def check_architect_result(
    result: dict[str, object],
    changed_files: list[str] | None = None,
) -> list[str]:
    errors: list[str] = []
    action = str(result.get("signoffAction", "NONE"))
    if action == "REQUEST_CLOSE":
        errors.append("architect is forbidden from REQUEST_CLOSE")

    items = result.get("checklistItems", [])
    if isinstance(items, list):
        for item in items:
            cid = str(item.get("id", "")) if isinstance(item, dict) else ""
            if not _ARCH_ID_RE.match(cid):
                errors.append(f"invalid checklist id '{cid}': must match ^ARCH-[1-9][0-9]*$")
            if action == "GRANT" and isinstance(item, dict) and not item.get("checked", False):
                errors.append(f"unchecked item [{cid}] blocks signoff:arch GRANT")

    for rel in changed_files or []:
        if not _is_allowed_doc_path(rel):
            errors.append(f"architect modified forbidden business code path: {rel}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--result", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--changed-files", required=True)
    args = parser.parse_args(argv)
    result = json.loads(Path(args.result).read_text(encoding="utf-8"))
    cf_path = Path(args.changed_files)
    if not cf_path.is_file():
        print(
            json.dumps(
                {"role": "architect", "ok": False, "errors": [f"changed-files missing: {cf_path.name}"]},
                ensure_ascii=False,
            )
        )
        return 1
    changed = [ln.strip() for ln in cf_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    errors = check_architect_result(result, changed)
    print(json.dumps({"role": "architect", "ok": not errors, "errors": errors}, ensure_ascii=False))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
