#!/usr/bin/env python3
"""Deterministic gate script for roles/product/ (stdlib only, no LLM)."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

_PM_ID_RE = re.compile(r"^PM-[1-9][0-9]*$")
_PLACEHOLDER_RE = re.compile(r"(?:<[^>]+>|\bTODO\b|\bTBD\b)")

_REQUIRED_SECTIONS = (
    ("goal", re.compile(r"(?:##\s*.*(?:目标|Goal))", re.IGNORECASE)),
    ("non_goals", re.compile(r"(?:##\s*.*(?:明确不做|Non[- ]Goals?))", re.IGNORECASE)),
    ("error_states", re.compile(r"(?:##\s*.*(?:异常态|边界|Error|Edge))", re.IGNORECASE)),
    ("acceptance", re.compile(r"(?:Given|When|Then|验收标准)", re.IGNORECASE)),
)


def check_product_result(result: dict[str, object], workspace: Path) -> list[str]:
    errors: list[str] = []
    if result.get("signoffAction") in ("REQUEST_CLOSE", "GRANT"):
        errors.append(f"product is forbidden from signoffAction={result.get('signoffAction')}")

    items = result.get("checklistItems", [])
    if isinstance(items, list):
        for item in items:
            cid = str(item.get("id", "")) if isinstance(item, dict) else ""
            if not _PM_ID_RE.match(cid):
                errors.append(f"invalid checklist id '{cid}': must match ^PM-[1-9][0-9]*$")

    artifacts = result.get("artifacts", [])
    if isinstance(artifacts, list):
        for art in artifacts:
            art_str = str(art)
            if _PLACEHOLDER_RE.search(art_str):
                errors.append(f"artifact path contains placeholder: {art_str}")
                continue
            if art_str.endswith(".md"):
                prd_path = (workspace / art_str).resolve()
                if not prd_path.is_relative_to(workspace.resolve()):
                    errors.append(f"artifact path escapes workspace: {art_str}")
                    continue
                if not prd_path.is_file():
                    errors.append(f"PRD file missing: {art_str}")
                    continue
                text = prd_path.read_text(encoding="utf-8")
                if _PLACEHOLDER_RE.search(text):
                    errors.append(f"PRD contains unresolved placeholders: {art_str}")
                for name, pat in _REQUIRED_SECTIONS:
                    if not pat.search(text):
                        errors.append(f"PRD missing required section '{name}' in {art_str}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--result", required=True)
    parser.add_argument("--workspace", required=True)
    args = parser.parse_args(argv)
    result = json.loads(Path(args.result).read_text(encoding="utf-8"))
    errors = check_product_result(result, Path(args.workspace))
    print(json.dumps({"role": "product", "ok": not errors, "errors": errors}, ensure_ascii=False))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
