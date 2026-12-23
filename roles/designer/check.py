#!/usr/bin/env python3
"""Deterministic gate script for roles/designer/ v0.4 (stdlib only, no LLM)."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

_UI_ID_RE = re.compile(r"^UI-[1-9][0-9]*$")
_HEX_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b")
_RGBA_RE = re.compile(r"\brgba?\s*\(", re.IGNORECASE)
_RAW_COLOR_RE = re.compile(r"(?:#[0-9a-fA-F]{3,8}\b|\brgba?\s*\()")
_GRADIENT_START_RE = re.compile(r"(?:linear|radial|conic)-gradient\s*\(", re.IGNORECASE)
_LOCAL_HOME_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])/(?:Users|home)/[^/\s'\"`<>)]+|(?<![A-Za-z0-9_])[A-Za-z]:[\\/]Users[\\/][^\s'\"`<>)]+",
    re.IGNORECASE,
)
_VISUAL_ASSETS_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?[*_`]*visual_assets[*_`]*\s*[:：]\s*(.+?)\s*$",
    re.IGNORECASE,
)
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
_DERIVED_FROM_LINE_RE = re.compile(r"derived_from[*_`]*\s*[:：]\s*([^\n]+)", re.IGNORECASE)
_DERIVED_FROM_VAL_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*@[0-9]+\.[0-9]+\.[0-9]+$")
_TOKEN_CONTEXT_RE = re.compile(
    r"(?:var\(|token|surface[-.]|text[-.]|border[-.]|brand[-.]|status[-.]|"
    r"danger[-.]|warning[-.]|info[-.]|success[-.]|\bcanvas\b|\bpanel\b|\bborder\b|contrast|:\s*1\b)",
    re.IGNORECASE,
)


def _normalize_hex(raw: str) -> str:
    h = raw.strip().lstrip("#").upper()
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return f"#{h}"


def load_known_token_hexes(workspace: Path) -> set[str]:
    """Collect registered hex colors from workspace/tokens.json (supports both _shared and bank schemas)."""
    known: set[str] = set()
    tokens_path = workspace / "tokens.json"
    if not tokens_path.is_file():
        return known
    try:
        data = json.loads(tokens_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return known

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)
        elif isinstance(node, str):
            for m in _HEX_RE.finditer(node):
                known.add(_normalize_hex(m.group(0)))

    _walk(data)
    return known


def is_unmapped_raw_color_line(line: str, known_hexes: set[str]) -> bool:
    if not _RAW_COLOR_RE.search(line):
        return False
    lowered = line.lower()
    if "exception" in lowered or "例外" in line:
        return False
    has_token_ref = "var(" in lowered or "token" in lowered
    hex_matches = [_normalize_hex(m.group(0)) for m in _HEX_RE.finditer(line)]
    if _RGBA_RE.search(line):
        if not has_token_ref:
            return True
        if hex_matches and known_hexes and not all(h in known_hexes for h in hex_matches):
            return True
        return False
    if known_hexes:
        if all(h in known_hexes for h in hex_matches) and _TOKEN_CONTEXT_RE.search(line):
            return False
        return True
    return not has_token_ref


def _redact_local_paths(text: str) -> str:
    return _LOCAL_HOME_PATH_RE.sub("<redacted-local-path>", text)


def _extract_gradient_calls(line: str) -> list[str]:
    """Extract balanced CSS gradient(...) calls handling nested var()/rgba() parens."""
    calls: list[str] = []
    for match in _GRADIENT_START_RE.finditer(line):
        start = match.start()
        depth = 0
        end = match.end() - 1
        for idx in range(end, len(line)):
            if line[idx] == "(":
                depth += 1
            elif line[idx] == ")":
                depth -= 1
                if depth == 0:
                    calls.append(line[start : idx + 1])
                    break
        else:
            calls.append(line[start:])
    return calls


def _state_has_substantive_entry(text: str, state: str) -> bool:
    pattern = re.compile(rf"\b{re.escape(state)}\b", re.IGNORECASE)
    for line in text.splitlines():
        if not pattern.search(line):
            continue
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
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

    # Reject local user-home absolute paths without echoing sensitive values
    if _LOCAL_HOME_PATH_RE.search(summary):
        errors.append("local absolute path detected in summary")
    sensitive_indices: set[int] = set()
    for idx, artifact in enumerate(artifacts):
        if _LOCAL_HOME_PATH_RE.search(artifact):
            errors.append(f"local absolute path detected in artifacts[{idx}]")
            sensitive_indices.add(idx)

    if action == "GRANT":
        has_screenshot = any(a.lower().endswith(_IMAGE_EXTS) for a in artifacts)
        if not has_screenshot:
            errors.append("signoff:design GRANT requires real screenshot artifact path")
        if not _CONSOLE_ZERO_RE.search(summary):
            errors.append("signoff:design GRANT requires 'Console errors: 0' evidence in summary")

    known_hexes = load_known_token_hexes(workspace)
    design_docs = [
        a
        for idx, a in enumerate(artifacts)
        if idx not in sensitive_indices and (a.endswith("03-design.md") or a.endswith("-design.md"))
    ]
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

        # Reject placeholder values on explicit optional visual_assets field declarations
        for idx, line in enumerate(text.splitlines(), start=1):
            m = _VISUAL_ASSETS_LINE_RE.match(line)
            if not m:
                continue
            val = m.group(1).strip().strip("`*_ ")
            if re.fullmatch(r"none", val, re.IGNORECASE) or re.fullmatch(
                r"(?:(?:TBD|pending)\s*\(\s*SPEC_ONLY\s*\)|SPEC_ONLY)", val, re.IGNORECASE
            ):
                continue
            if _CANVAS_PLACEHOLDER_RE.search(val):
                errors.append(f"placeholder visual_assets reference is not allowed at {doc_rel}:{idx}")

        # Optional derived_from lineage format validation (required format if declared)
        for m in _DERIVED_FROM_LINE_RE.finditer(text):
            raw_val = m.group(1).strip().strip("`*_ ")
            token_val = raw_val.split()[0].strip("`*_ ") if raw_val else ""
            if not _DERIVED_FROM_VAL_RE.match(token_val):
                safe_token = _redact_local_paths(token_val)
                errors.append(
                    f"invalid derived_from lineage '{safe_token}': expected <style-id>@<semver> in {doc_rel}"
                )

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
            if _LOCAL_HOME_PATH_RE.search(line):
                errors.append(f"local absolute path detected at {doc_rel}:{idx}")
            grad_calls = _extract_gradient_calls(line)
            if grad_calls:
                lowered = line.lower()
                if "exception" not in lowered and "例外" not in line:
                    bad_grad = any(_RAW_COLOR_RE.search(call) for call in grad_calls)
                    if bad_grad:
                        errors.append(f"raw gradient with literal color at {doc_rel}:{idx}")
                        continue
            if is_unmapped_raw_color_line(line, known_hexes):
                errors.append(f"unmapped raw color at {doc_rel}:{idx}")
    return [_redact_local_paths(err) for err in errors]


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
