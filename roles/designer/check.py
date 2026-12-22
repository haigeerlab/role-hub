#!/usr/bin/env python3
"""Deterministic gate script for roles/designer/ v0.2 (stdlib only, no LLM)."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

_UI_ID_RE = re.compile(r"^UI-[1-9][0-9]*$")
_RAW_COLOR_RE = re.compile(r"(?:#[0-9a-fA-F]{3,8}\b|\brgba?\s*\()")
_RAW_GRADIENT_RE = re.compile(r"linear-gradient\s*\([^)]*(?:#[0-9a-fA-F]{3,8}|\brgba?\s*\()", re.IGNORECASE)
_SEVEN_STATES = ("Default", "Hover", "Focus", "Disabled", "Loading", "Empty", "Error")
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
_CONSOLE_ZERO_RE = re.compile(r"console\s+errors?\s*:\s*0\b", re.IGNORECASE)
_RESPONSIVE_RE = re.compile(r"(?:responsive|breakpoint|响应式|断点)", re.IGNORECASE)
_DARK_THEME_RE = re.compile(r"(?:dark\s*mode|dark\s*theme|暗黑|深色|theme\s+mapping)", re.IGNORECASE)
_GLOBAL_TOKEN_CHANGE_RE = re.compile(
    r"(?:global\s+token\s+change[*_`]*\s*:\s*[*_`]*yes\b|底层共用\s*token\s*变更[*_`]*\s*[:：]\s*[*_`]*是)",
    re.IGNORECASE,
)
_CANVAS_PLACEHOLDER_RE = re.compile(
    r"(?:\bpending\s*:|\btbd\b|<project-id>|占位|placeholder)",
    re.IGNORECASE,
)


def _state_has_substantive_entry(text: str, state: str) -> bool:
    """Verify state appears with descriptive content (not just a bare comma-separated header)."""
    pattern = re.compile(rf"\b{re.escape(state)}\b", re.IGNORECASE)
    for line in text.splitlines():
        if not pattern.search(line):
            continue
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        # Require either table separator, colon/dash description, or meaningful line length beyond bare keyword list
        if "|" in stripped:
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if len(cells) >= 2 and any(pattern.search(c) for c in cells):
                other_nonempty = [c for c in cells if c and not pattern.fullmatch(c) and set(c) != {"-"}]
                if other_nonempty:
                    return True
        if re.search(rf"\b{re.escape(state)}\b\s*[*_`]*\s*[:：—-]\s*\S+", stripped, re.IGNORECASE):
            return True
    return False


def check_designer_result(result: dict[str, object], workspace: Path) -> list[str]:
    errors: list[str] = []
    action = str(result.get("signoffAction", "NONE"))
    if action == "REQUEST_CLOSE":
        errors.append("designer is strictly forbidden from REQUEST_CLOSE")

    items = result.get("checklistItems", [])
    if isinstance(items, list):
        for item in items:
            cid = str(item.get("id", "")) if isinstance(item, dict) else ""
            if not _UI_ID_RE.match(cid):
                errors.append(f"invalid checklist id '{cid}': must match ^UI-[1-9][0-9]*$")
            if action == "GRANT" and isinstance(item, dict) and not item.get("checked", False):
                errors.append(f"unchecked item [{cid}] blocks signoff:design GRANT")

    artifacts = [str(a) for a in (result.get("artifacts") or [])] if isinstance(result.get("artifacts"), list) else []
    summary = str(result.get("summary", ""))

    if action == "GRANT":
        has_screenshot = any(a.lower().endswith(_IMAGE_EXTS) for a in artifacts)
        if not has_screenshot:
            errors.append("signoff:design GRANT requires real screenshot artifact path")
        if not _CONSOLE_ZERO_RE.search(summary):
            errors.append("signoff:design GRANT requires 'Console errors: 0' evidence in summary")

    design_docs = [a for a in artifacts if a.endswith("03-design.md") or a.endswith("-design.md")]
    for doc_rel in design_docs:
        doc_path = (workspace / doc_rel).resolve()
        if not doc_path.is_relative_to(workspace.resolve()):
            errors.append(f"design doc escapes workspace: {doc_rel}")
            continue
        if not doc_path.is_file():
            errors.append(f"design doc missing: {doc_rel}")
            continue
        text = doc_path.read_text(encoding="utf-8")
        if "design_canvas" not in text and "stitch" not in text.lower() and "canvas" not in text.lower():
            errors.append(f"design doc missing design_canvas reference: {doc_rel}")
        else:
            for idx, line in enumerate(text.splitlines(), start=1):
                if "design_canvas" in line and _CANVAS_PLACEHOLDER_RE.search(line) and "SPEC_ONLY" not in line:
                    errors.append(f"placeholder design_canvas reference is not allowed at {doc_rel}:{idx}")
        if "Token 增量" not in text and "Token Mapping" not in text:
            errors.append(f"design doc missing Component & Token Mapping Table: {doc_rel}")

        missing_states = [st for st in _SEVEN_STATES if st.lower() not in text.lower()]
        if missing_states:
            errors.append(f"design doc missing interaction states {missing_states} in {doc_rel}")
        else:
            shallow_states = [st for st in _SEVEN_STATES if not _state_has_substantive_entry(text, st)]
            if shallow_states:
                errors.append(
                    f"design doc lists states without substantive specification {shallow_states} in {doc_rel}"
                )

        if not _RESPONSIVE_RE.search(text):
            errors.append(f"design doc missing responsive/breakpoint section: {doc_rel}")
        if not _DARK_THEME_RE.search(text):
            errors.append(f"design doc missing dark mode/theme mapping section: {doc_rel}")

        if _GLOBAL_TOKEN_CHANGE_RE.search(text):
            if "needs:arch" not in text and "needs:arch" not in summary:
                errors.append(f"global token change declared without 'needs:arch' escalation: {doc_rel}")

        for idx, line in enumerate(text.splitlines(), start=1):
            if _RAW_GRADIENT_RE.search(line):
                lowered = line.lower()
                if "var(" not in lowered and "exception" not in lowered and "例外" not in line:
                    errors.append(f"raw gradient with literal color at {doc_rel}:{idx}")
                    continue
            if _RAW_COLOR_RE.search(line):
                lowered = line.lower()
                if (
                    "var(" not in lowered
                    and "token" not in lowered
                    and "exception" not in lowered
                    and "例外" not in line
                ):
                    errors.append(f"unmapped raw color at {doc_rel}:{idx}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--result", required=True)
    parser.add_argument("--workspace", required=True)
    args = parser.parse_args(argv)
    result = json.loads(Path(args.result).read_text(encoding="utf-8"))
    errors = check_designer_result(result, Path(args.workspace))
    print(json.dumps({"role": "designer", "ok": not errors, "errors": errors}, ensure_ascii=False))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
