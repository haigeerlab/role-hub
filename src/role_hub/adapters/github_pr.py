"""Pull request query and controlled merge helpers for GitHubAdapter (C06)."""

from __future__ import annotations

import json
from typing import Any, Callable

from role_hub.core.parsers import is_valid_sha40

PR_STATUS_JSON_FIELDS = (
    "number,title,body,url,state,isDraft,baseRefName,baseRefOid,headRefName,headRefOid,"
    "autoMergeRequest,mergeable,mergeStateStatus,reviewDecision,"
    "labels,createdAt,updatedAt,isCrossRepository,statusCheckRollup"
)
ALLOWED_MERGE_METHODS = frozenset({"squash", "merge", "rebase"})


def list_open_prs_with_status(
    run_fn: Callable[..., Any],
    repo: str,
    *,
    limit: int = 50,
) -> list[dict[str, Any]]:
    proc = run_fn(
        [
            "pr",
            "list",
            "--repo",
            repo,
            "--state",
            "open",
            "--limit",
            str(limit),
            "--json",
            PR_STATUS_JSON_FIELDS,
        ]
    )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh pr list returned invalid JSON: {exc}") from exc
    return data if isinstance(data, list) else []


def get_pr_with_status(
    run_fn: Callable[..., Any],
    repo: str,
    pr_number: int,
) -> dict[str, Any]:
    num = int(pr_number)
    if num <= 0:
        raise ValueError("pr_number must be a positive integer")
    proc = run_fn(
        [
            "pr",
            "view",
            str(num),
            "--repo",
            repo,
            "--json",
            PR_STATUS_JSON_FIELDS,
        ]
    )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"gh pr view returned invalid JSON: {exc}") from exc
    return data if isinstance(data, dict) else {}


def merge_pr(
    run_fn: Callable[..., Any],
    repo: str,
    pr_number: int,
    *,
    method: str = "squash",
    head_sha: str,
    delete_branch: bool = True,
) -> None:
    num = int(pr_number)
    if num <= 0:
        raise ValueError("pr_number must be a positive integer")
    norm_method = str(method or "").strip().lower()
    if norm_method not in ALLOWED_MERGE_METHODS:
        raise ValueError(f"unsupported merge method: {method!r}")
    if not is_valid_sha40(head_sha):
        raise ValueError("head_sha must be a 40-char lowercase hex SHA")
    args = [
        "pr",
        "merge",
        str(num),
        "--repo",
        repo,
        f"--{norm_method}",
        "--match-head-commit",
        head_sha,
    ]
    if delete_branch:
        args.append("--delete-branch")
    run_fn(args, timeout=30.0)


def close_registered_branch_prs(run_fn: Callable[..., Any], repo: str, branch: str, expected_head: str) -> None:
    """Close only open same-repository PRs for an already verified managed issue branch."""
    if not branch.startswith("rolehub/issue-") or not is_valid_sha40(expected_head):
        raise ValueError("invalid managed issue branch or remote head")
    proc = run_fn(["pr", "list", "--repo", repo, "--state", "open", "--head", branch,
                   "--limit", "50", "--json", "number,headRefName,headRefOid,isCrossRepository,state"])
    prs = json.loads(proc.stdout)
    if not isinstance(prs, list):
        raise RuntimeError("invalid branch PR lookup")
    for pr in prs:
        if (pr.get("isCrossRepository") is not False or pr.get("headRefName") != branch
                or pr.get("state") != "OPEN"):
            continue
        if pr.get("headRefOid") != expected_head:
            raise RuntimeError("registered branch PR head changed")
        number = pr.get("number")
        if type(number) is not int or number <= 0:
            raise RuntimeError("invalid PR number")
        run_fn(["pr", "close", str(number), "--repo", repo])
