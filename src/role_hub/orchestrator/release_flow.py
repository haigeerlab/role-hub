"""Close managed plugin issues only after proven merge, CI, and a published release."""

from __future__ import annotations

import re
from typing import Any

from role_hub.core.parsers import is_valid_sha40
from role_hub.core.pr_approvals import evaluate_ci_green
from role_hub.orchestrator.issue_control import blocked, cleanup_issue_worktrees

# A deliberate same-repository PR association, not arbitrary issue mentions in release notes.
_REFERENCE = re.compile(r"(?i)[ \t]*Refs?[ \t]+#([1-9][0-9]*)[ \t]*")


def _references(pr: dict[str, Any]) -> set[int]:
    return {int(match[1]) for line in str(pr.get("body") or "").splitlines()
            if (match := _REFERENCE.fullmatch(line))}


def _local_target(pr: dict[str, Any], proj: Any) -> bool:
    return pr.get("baseRefName") == proj.staging_branch and pr.get("isCrossRepository") is False


def _possibly_local_target(pr: dict[str, Any], proj: Any) -> bool:
    # Missing metadata cannot establish that an associated PR is unrelated.
    return pr.get("baseRefName") in {None, "", proj.staging_branch} and pr.get("isCrossRepository") is not True


async def close_released_issues(
    dispatcher: Any, proj: Any, release: dict[str, Any],
) -> tuple[list[tuple[int, str]], bool]:
    if not proj.release_flow or release.get("isDraft") or release.get("isPrerelease"):
        return [], False
    tag = str(release.get("tagName") or "")
    if not tag or not release.get("publishedAt"):
        return [], False
    release_sha = await dispatcher.github.aresolve_release_commit(proj.repo, tag)
    prs = await dispatcher.github.alist_merged_prs(proj.repo)
    open_prs = await dispatcher.github.alist_open_prs_with_status(proj.repo, limit=50)
    pending_refs: set[int] = set()
    for pr in open_prs:
        if _possibly_local_target(pr, proj):
            pending_refs.update(_references(pr))
    candidates: dict[int, list[dict[str, Any]]] = {}
    for pr in prs:
        if not _possibly_local_target(pr, proj):
            continue
        if pr.get("state") != "MERGED" or not _local_target(pr, proj):
            pending_refs.update(_references(pr))
            continue
        for num in _references(pr):
            if (dispatcher.store.get_issue_creation_notice(proj.project_id, num)
                    and not dispatcher.store.has_issue_closure(proj.project_id, num)):
                candidates.setdefault(num, []).append(pr)

    closed: list[tuple[int, str]] = []
    retry = False
    for num, related in candidates.items():
        if num in pending_refs:
            continue  # A subsequent release must contain the still-open work.
        issue = await dispatcher.github.aget_issue(proj.repo, num)
        if str(issue.get("state") or "").upper() != "OPEN":
            continue
        draft = dispatcher.store.find_intake_mother(proj.project_id, num)
        included = True
        for pr in related:
            sha = str((pr.get("mergeCommit") or {}).get("oid") or "")
            if not is_valid_sha40(sha) or not await dispatcher.github.aincludes_commit(proj.repo, sha, release_sha):
                included = False
                break
        if not included:
            continue
        checks = [evaluate_ci_green(tuple(pr.get("statusCheckRollup") or ())) for pr in related]
        if not all(ok for ok, _ in checks):
            retry |= all(ok or reason == "check_in_progress" for ok, reason in checks)
            continue
        if dispatcher.store.has_active_issue_tasks(proj.project_id, num) or blocked(dispatcher, proj, num):
            retry = True
            continue
        released_heads = frozenset(str(pr.get("headRefOid") or "") for pr in related)
        if draft and draft["plan"].get("sub_tasks"):
            dispatcher.store.set_poll_watermark(proj.project_id, f"mother_release:{num}", {
                "tag": tag, "prs": sorted(int(pr["number"]) for pr in related), "heads": sorted(released_heads),
            })
            continue
        if not await cleanup_issue_worktrees(
            dispatcher, proj, num, discard=False, released_heads=released_heads,
        ):
            retry = True
            continue
        pr_refs = ", ".join(f"#{int(pr['number'])}" for pr in related)
        comment = f"已随版本 `{tag}` 发布（PR {pr_refs}，CI 通过）。"
        if dispatcher.store.enqueue_release_closure(proj.project_id, proj.repo, num, comment):
            closed.append((num, str(issue.get("title") or "")))
    return closed, retry


async def close_completed_mothers(dispatcher: Any, proj: Any) -> None:
    """A coordination mother closes after all of its tracked children actually closed for release."""
    if not proj.release_flow:
        return
    issues = await dispatcher.github.alist_issues(proj.repo, state="open", limit=50)
    for issue in issues:
        num = int(issue["number"])
        if dispatcher.store.has_issue_closure(proj.project_id, num) or blocked(dispatcher, proj, num):
            continue
        if not dispatcher.store.get_issue_creation_notice(proj.project_id, num):
            continue
        if dispatcher.store.has_active_issue_tasks(proj.project_id, num):
            continue
        draft = dispatcher.store.find_intake_mother(proj.project_id, num)
        if not draft or draft.get("status") != "CREATED":
            continue
        subs = draft["plan"].get("sub_tasks") or []
        if not subs:
            continue
        numbers = draft["created_state"].get("sub_numbers", {})
        completed = True
        for sub in subs:
            child = dispatcher.projects.get(sub["project_id"])
            child_id = numbers.get(sub["key"])
            if (child is None or child.tg_chat_id != proj.tg_chat_id or not child.release_flow or not child_id
                    or dispatcher.store.get_issue_close_reason(child.project_id, int(child_id)) != "released"):
                completed = False
                break
            info = await dispatcher.github.aget_issue(child.repo, int(child_id))
            if str(info.get("state") or "").upper() != "CLOSED":
                completed = False
                break
        if not completed:
            continue
        # Check the mother's own PRs as well as its children: a mother can contain implementation work.
        open_prs = await dispatcher.github.alist_open_prs_with_status(proj.repo, limit=50)
        if any(num in _references(pr) and _possibly_local_target(pr, proj) for pr in open_prs):
            continue
        merged = await dispatcher.github.alist_merged_prs(proj.repo)
        if any(num in _references(pr) and _possibly_local_target(pr, proj)
               and (pr.get("state") != "MERGED" or not _local_target(pr, proj)) for pr in merged):
            continue
        related = [pr for pr in merged if num in _references(pr) and _local_target(pr, proj)
                   and pr.get("state") == "MERGED"]
        evidence = dispatcher.store.get_poll_watermark(proj.project_id, f"mother_release:{num}") or {}
        if related and sorted(int(pr["number"]) for pr in related) != evidence.get("prs"):
            continue
        if dispatcher.store.list_active_worktrees(proj.project_id, num) and not evidence.get("heads"):
            continue
        if await cleanup_issue_worktrees(dispatcher, proj, num, discard=False,
                                         released_heads=frozenset(evidence.get("heads", []))):
            dispatcher.store.enqueue_release_closure(proj.project_id, proj.repo, num, "关联子单均已发布并关闭。")
