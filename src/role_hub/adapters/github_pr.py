"""Pull request query and controlled merge helpers for GitHubAdapter (C06)."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from role_hub.core.parsers import is_valid_sha40
from role_hub.core.pr_approvals import T4_CONTEXT

PR_STATUS_JSON_FIELDS = (
    "number,title,body,url,state,isDraft,baseRefName,baseRefOid,headRefName,headRefOid,"
    "autoMergeRequest,mergeable,mergeStateStatus,reviewDecision,"
    "labels,createdAt,updatedAt,isCrossRepository,statusCheckRollup,files"
)
ALLOWED_MERGE_METHODS = frozenset({"squash", "merge", "rebase"})


def _fill_t4_description(run_fn: Callable[..., Any], repo: str, pr: dict[str, Any], *, live: bool = False) -> None:
    """gh omits StatusContext.description. Only a live candidate needs the success reason."""
    head = pr.get("headRefOid")
    checks = pr.get("statusCheckRollup")
    if not is_valid_sha40(head) or not isinstance(checks, list) or pr.get("isDraft"):
        return
    guards = [item for item in checks if isinstance(item, dict) and item.get("context") == T4_CONTEXT]
    if len(guards) != 1 or guards[0].get("description"):
        return
    state = str(guards[0].get("state")).upper()
    if state != "PENDING" and not (live and state == "SUCCESS"):
        return
    try:
        raw = run_fn(["api", f"repos/{repo}/commits/{head}/status"], timeout=10.0)
        result = json.loads(raw.stdout)
    except (RuntimeError, subprocess.TimeoutExpired, OSError, ValueError):
        return  # Preserve missing evidence without aborting the other PRs.
    if not isinstance(result, dict) or result.get("sha") != head or not isinstance(result.get("statuses"), list):
        return
    latest = [s for s in result["statuses"] if isinstance(s, dict) and s.get("context") == T4_CONTEXT]
    if len(latest) == 1 and str(latest[0].get("state")).upper() == state:
        guards[0]["description"] = latest[0].get("description")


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
    prs = data if isinstance(data, list) else []
    for pr in prs:
        if isinstance(pr, dict):
            _fill_t4_description(run_fn, repo, pr)
    return prs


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
    if not isinstance(data, dict):
        return {}
    _fill_t4_description(run_fn, repo, data, live=True)
    return data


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


def comment_pr_review_once(
    run_fn: Callable[..., Any],
    write_body: Callable[[str], Path],
    repo: str,
    pr_number: int,
    body: str,
    *,
    expected_base_ref: str | None = None,
    expected_base_sha: str | None = None,
    expected_head_sha: str | None = None,
) -> None:
    """Post a PR review/approval comment idempotently with optional live target verification."""
    check_target = any(x is not None for x in (expected_base_ref, expected_base_sha, expected_head_sha))
    fields = (
        "comments,isCrossRepository,state,baseRefName,baseRefOid,headRefOid"
        if check_target
        else "comments,isCrossRepository"
    )
    result = run_fn(["pr", "view", str(pr_number), "--repo", repo, "--json", fields])
    pr = json.loads(result.stdout)
    if pr.get("isCrossRepository") is not False or not isinstance(pr.get("comments"), list):
        raise RuntimeError("review comment PR identity not verified")
    if check_target and (
        pr.get("state") != "OPEN"
        or (expected_base_ref is not None and pr.get("baseRefName") != expected_base_ref)
        or (expected_base_sha is not None and pr.get("baseRefOid") != expected_base_sha)
        or (expected_head_sha is not None and pr.get("headRefOid") != expected_head_sha)
    ):
        raise RuntimeError("review comment PR target drifted")
    if any(comment.get("viewerDidAuthor") is True and comment.get("body") == body
           for comment in pr["comments"] if isinstance(comment, dict)):
        return
    body_path = write_body(body)
    try:
        run_fn(["pr", "comment", str(pr_number), "--repo", repo, "--body-file", str(body_path)])
    finally:
        body_path.unlink(missing_ok=True)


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


def ensure_managed_pr(
    run_fn: Callable[..., Any], write_body: Callable[[str], Path], repo: str, base: str, branch: str,
    head: str, issue_id: int,
) -> dict[str, Any]:
    """Create or recover the one same-repository issue PR with a deterministic reference."""
    if (type(issue_id) is not int or issue_id <= 0 or branch != f"rolehub/issue-{issue_id}"
            or not is_valid_sha40(head) or not base or base.startswith("-")):
        raise ValueError("invalid managed PR identity")
    reference = f"Refs #{issue_id}"
    body = f"RoleHub 受管工单开发交付。合并后由正式 Release 关闭工单。\n\n{reference}\n"

    def lookup() -> dict[str, Any] | None:
        proc = run_fn(["pr", "list", "--repo", repo, "--state", "all", "--head", branch,
                          "--limit", "50", "--json", PR_STATUS_JSON_FIELDS])
        data = json.loads(proc.stdout)
        if not isinstance(data, list):
            raise RuntimeError("invalid managed PR lookup")
        found = [pr for pr in data if pr.get("headRefName") == branch and pr.get("isCrossRepository") is False]
        if not found:
            return None
        active = [pr for pr in found if pr.get("state") == "OPEN"]
        matches = active or [pr for pr in found if pr.get("state") == "MERGED" and pr.get("headRefOid") == head]
        if not matches and all(pr.get("state") == "MERGED" for pr in found):
            return None
        if len(matches) != 1:
            raise RuntimeError("managed branch has ambiguous or closed pull requests")
        pr = matches[0]
        if (pr.get("baseRefName") != base or str(pr.get("body") or "").strip() != body.strip()
                or type(pr.get("number")) is not int or pr["number"] <= 0):
            raise RuntimeError("managed PR has changed or lacks verified issue association")
        return pr

    def confirmed_lookup(*, after_create: bool = False) -> dict[str, Any] | None:
        for attempt in range(3):
            pr = lookup()
            if pr is None and not after_create:
                return None
            if pr is not None and pr.get("headRefOid") == head:
                return pr
            if attempt < 2:
                time.sleep(2)
        raise RuntimeError("managed PR head could not be verified")

    existing = confirmed_lookup()
    if existing:
        return existing
    path = write_body(body)
    try:
        run_fn(["pr", "create", "--repo", repo, "--base", base, "--head", branch,
                   "--title", f"fix: 交付工单 #{issue_id}", "--body-file", str(path)], timeout=60.0)
    finally:
        path.unlink(missing_ok=True)
    confirmed = confirmed_lookup(after_create=True)
    if confirmed is None:
        raise RuntimeError("managed PR creation could not be verified")
    return confirmed
