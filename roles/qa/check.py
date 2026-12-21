#!/usr/bin/env python3
"""Deterministic anti-cheat gate script for roles/qa/ (stdlib only, no LLM)."""

from __future__ import annotations

import argparse
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

_QA_ID_RE = re.compile(r"^QA-[1-9][0-9]*$")
_SKIP_RE = re.compile(
    r"(?:\.skip\s*\(|\.only\s*\(|test\.fixme\s*\(|\bxit\s*\(|pytest\.mark\.skip|@unittest\.skip|skipIf|skipif|skipTest\s*\()"
)
_WEAK_ASSERT_RE = re.compile(r"(?:expect\s*\(\s*true\s*\)\s*\.toBe\s*\(\s*true\s*\)|\bassert\s+True\b)")
_DELETED_ASSERT_RE = re.compile(r"^\s*(?:expect\s*\(|self\.assert|assert\b)")
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")


def _validate_independent_report(report_path: Path) -> list[str]:
    if not report_path.is_file():
        return [f"independent test report file missing: {report_path.name}"]
    text = report_path.read_text(encoding="utf-8")
    if report_path.suffix.lower() == ".xml":
        try:
            root = ET.fromstring(text)
        except ET.ParseError as exc:
            return [f"invalid JUnit XML report: {exc}"]
        suites = [root] if root.tag == "testsuite" else list(root.findall(".//testsuite"))
        try:
            total_tests = sum(int(s.attrib.get("tests", 0)) for s in suites)
            failures = sum(int(s.attrib.get("failures", 0)) + int(s.attrib.get("errors", 0)) for s in suites)
            skipped = sum(int(s.attrib.get("skipped", 0)) for s in suites)
        except ValueError as exc:
            return [f"invalid numeric attribute in JUnit XML report: {exc}"]
        elem_failures = len(root.findall(".//failure")) + len(root.findall(".//error"))
        elem_skipped = len(root.findall(".//skipped"))
        elem_cases = len(root.findall(".//testcase"))
        total_tests = max(total_tests, elem_cases)
        failures = max(failures, elem_failures)
        skipped = max(skipped, elem_skipped)
        if total_tests <= 0:
            return ["JUnit report shows 0 executed tests"]
        if failures > 0:
            return [f"JUnit report shows {failures} failing tests"]
        if skipped > 0:
            return [f"JUnit report shows {skipped} skipped tests"]
        return []

    if report_path.suffix.lower() == ".json":
        try:
            data = json.loads(text)
        except ValueError as exc:
            return [f"invalid Playwright JSON report: {exc}"]
        if not isinstance(data, dict):
            return ["Playwright JSON report must be an object"]
        stats = data.get("stats") or {}
        if not isinstance(stats, dict):
            return ["Playwright JSON report missing stats object"]
        expected = int(stats.get("expected", 0))
        unexpected = int(stats.get("unexpected", 0))
        skipped = int(stats.get("skipped", 0))
        exit_code = int(data.get("exitCode", 0 if unexpected == 0 else 1))
        console_errors = int(data.get("consoleErrors", 0))
        network_errors = int(data.get("networkErrors", 0))
        if expected <= 0:
            return ["test report shows 0 passed executed tests"]
        if exit_code != 0 or unexpected > 0:
            return [f"test report indicates failure (exitCode={exit_code}, unexpected={unexpected})"]
        if skipped > 0:
            return [f"test report shows {skipped} skipped tests"]
        if console_errors > 0 or network_errors > 0:
            return [f"test report shows consoleErrors={console_errors}, networkErrors={network_errors}"]
        return []

    return [f"unsupported report format: {report_path.suffix}"]


def check_qa_result(
    result: dict[str, object],
    *,
    diff_text: str = "",
    report_path: Path | None = None,
) -> list[str]:
    errors: list[str] = []
    status = str(result.get("status", ""))
    action = str(result.get("signoffAction", "NONE"))

    items = result.get("checklistItems", [])
    if isinstance(items, list):
        for item in items:
            cid = str(item.get("id", "")) if isinstance(item, dict) else ""
            if not _QA_ID_RE.match(cid):
                errors.append(f"invalid checklist id '{cid}': must match ^QA-[1-9][0-9]*$")
            if action in ("REQUEST_CLOSE", "GRANT") and isinstance(item, dict) and not item.get("checked", False):
                errors.append(f"unchecked item [{cid}] blocks {action}")

    # Anti-cheat diff scan
    for line in diff_text.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added = line[1:]
            if _SKIP_RE.search(added):
                errors.append("anti-cheat: added skip/fixme marker in test diff")
            if _WEAK_ASSERT_RE.search(added):
                errors.append("anti-cheat: added meaningless weak assertion in test diff")
        elif line.startswith("-"):
            removed = line[1:]
            if _DELETED_ASSERT_RE.search(removed):
                errors.append("anti-cheat: deleted existing assertion in test diff")

    # Independent execution proof required for PASS / REQUEST_CLOSE
    if status == "PASS" or action == "REQUEST_CLOSE":
        artifacts = (
            [str(a) for a in (result.get("artifacts") or [])] if isinstance(result.get("artifacts"), list) else []
        )
        if not any(a.lower().endswith(_IMAGE_EXTS) for a in artifacts):
            errors.append("PASS/REQUEST_CLOSE requires screenshot evidence artifact")
        if report_path is None:
            errors.append("PASS/REQUEST_CLOSE rejected: missing independent test runner report")
        else:
            errors.extend(_validate_independent_report(report_path))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--result", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--diff", default=None)
    parser.add_argument("--report", default=None)
    args = parser.parse_args(argv)
    result = json.loads(Path(args.result).read_text(encoding="utf-8"))
    diff_text = ""
    if args.diff is not None:
        diff_path = Path(args.diff)
        if not diff_path.is_file():
            print(
                json.dumps(
                    {"role": "qa", "ok": False, "errors": [f"diff file missing: {diff_path.name}"]},
                    ensure_ascii=False,
                )
            )
            return 1
        diff_text = diff_path.read_text(encoding="utf-8")
    report_path = Path(args.report) if args.report else None
    errors = check_qa_result(result, diff_text=diff_text, report_path=report_path)
    print(json.dumps({"role": "qa", "ok": not errors, "errors": errors}, ensure_ascii=False))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
