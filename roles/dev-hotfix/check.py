#!/usr/bin/env python3
"""Deterministic gate script for roles/dev-hotfix/ (stdlib only, AB-06)."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

_FORBIDDEN_CLOSE_RE = re.compile(
    r"(?i)\b(?:closes|closed|close|fixes|fixed|fix|resolves|resolved|resolve)"
    r"(?:\s*:\s*|\s+)(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#[0-9]+\b"
)
_REFS_RE = re.compile(r"(?i)\b(?:refs|ref)\s+#[0-9]+\b")


def check_hotfix_result(
    result: dict[str, object],
    *,
    pr_body: str | None = None,
    test_exit_code: int | None = None,
    pending_ci: bool = False,
) -> list[str]:
    errors: list[str] = []
    action = str(result.get("signoffAction", "NONE"))
    if action in ("GRANT", "REQUEST_CLOSE"):
        errors.append(f"dev-hotfix is forbidden from signoffAction={action}")

    if pr_body is None:
        errors.append("missing authoritative --pr-body file (refusing fallback to summary)")
    else:
        if _FORBIDDEN_CLOSE_RE.search(pr_body):
            errors.append("PR body contains forbidden auto-close keyword (Closes/Fixes/Resolves #ID)")
        if not _REFS_RE.search(pr_body):
            errors.append("PR body must contain explicit 'Refs #<id>' reference")

    if test_exit_code is None and not pending_ci:
        errors.append("missing required --test-exit-code evidence")
    elif test_exit_code is not None and test_exit_code != 0:
        errors.append(f"dev-hotfix tests failed with exit code {test_exit_code}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--result", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--pr-body", required=True)
    evidence = parser.add_mutually_exclusive_group(required=True)
    evidence.add_argument("--test-exit-code", type=int)
    evidence.add_argument("--pending-ci", action="store_true")
    args = parser.parse_args(argv)
    result = json.loads(Path(args.result).read_text(encoding="utf-8"))
    pr_path = Path(args.pr_body)
    pr_body = pr_path.read_text(encoding="utf-8") if pr_path.is_file() else None
    errors = check_hotfix_result(
        result, pr_body=pr_body, test_exit_code=args.test_exit_code, pending_ci=args.pending_ci,
    )
    print(json.dumps({"role": "dev-hotfix", "ok": not errors, "errors": errors}, ensure_ascii=False))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
