"""Pinned Telegram dashboard refreshers (zero-token read-only projections)."""

from __future__ import annotations

import datetime
import time
from typing import Any

from role_hub.core.notifications import (
    NotificationTarget,
    derive_next_handoff_roles,
    format_active_dashboard_card,
    format_assets_dashboard_card,
    resolve_notification_thread,
)
from role_hub.core.pr_approvals import PrSnapshot, evaluate_pr_approvals
from role_hub.orchestrator import architecture_review, issue_control


def announce_thread_for_chat(group: list[Any]) -> int | None:
    target = next((p for p in group if p.announce_thread_id is not None), group[0])
    return resolve_notification_thread(
        target=NotificationTarget.ANNOUNCE,
        explicit_thread_id=None,
        default_thread_id=target.default_thread_id,
        announce_thread_id=target.announce_thread_id,
        ops_thread_id=target.ops_thread_id,
    )


async def tick_assets_dashboard(
    dispatcher: Any,
    chat_id: int,
    *,
    force: bool = False,
    now_ts: int | None = None,
) -> int:
    """Refresh pinned dashboard card #1 (repos, versions, and latest 10 commits)."""
    group = [p for p in dispatcher.projects.values() if p.tg_chat_id == chat_id]
    if not group or not any(p.enable_pinned_dashboards for p in group):
        return 0
    repos_data: list[dict[str, Any]] = []
    commits_agg: list[dict[str, Any]] = []
    project_url = next((p.project_board_url for p in group if p.project_board_url), "")
    for proj in group:
        version = ""
        healthy = True
        try:
            rels = await dispatcher.github.alist_releases(proj.repo, limit=3)
            pub = next((r for r in rels if not r.get("isDraft") and r.get("tagName")), None)
            if pub is not None:
                version = str(pub["tagName"])
        except Exception:
            healthy = False
        try:
            commits = await dispatcher.github.alist_recent_commits(
                proj.repo, branch=proj.staging_branch, limit=5
            )
            for c in commits:
                commits_agg.append({"project_id": proj.project_id, **c})
            if not version and commits:
                version = f"sha:{commits[0]['sha'][:7]}"
        except Exception:
            healthy = False
        repos_data.append(
            {
                "project_id": proj.project_id,
                "version": version,
                "healthy": healthy,
                "description": proj.description,
            }
        )
    commits_agg.sort(key=lambda x: str(x.get("date") or ""), reverse=True)
    html_text, bhash, markup = format_assets_dashboard_card(
        repos_data, commits_agg[:10], project_url=project_url
    )
    return dispatcher.enqueue_pinned_dashboard(
        chat_id,
        "assets",
        html_text,
        bhash,
        markup,
        thread_id=announce_thread_for_chat(group),
        force=force,
        now_ts=now_ts,
    )


async def tick_active_dashboard(
    dispatcher: Any,
    chat_id: int,
    *,
    force: bool = False,
    now_ts: int | None = None,
    open_prs_by_project: dict[str, list[dict[str, Any]]] | None = None,
) -> int:
    """Refresh pinned dashboard card #2 (PR approvals/circuit pending + active issues & handoff roles)."""
    group = [p for p in dispatcher.projects.values() if p.tg_chat_id == chat_id]
    if not group or not any(p.enable_pinned_dashboards for p in group):
        return 0
    ts = int(time.time()) if now_ts is None else now_ts
    hhmm = datetime.datetime.fromtimestamp(ts).strftime("%H:%M")
    pr_alerts: list[dict[str, Any]] = []
    active_issues: list[dict[str, Any]] = []
    stale_repos: list[str] = []
    group_ids = {p.project_id for p in group}
    for proj in group:
        if proj.pr_approvals.enabled:
            try:
                if open_prs_by_project is not None and proj.project_id in open_prs_by_project:
                    prs = open_prs_by_project[proj.project_id]
                else:
                    prs = await dispatcher.github.alist_open_prs_with_status(proj.repo, limit=50)
                for raw_pr in prs:
                    if not isinstance(raw_pr, dict):
                        continue
                    snap = PrSnapshot.from_github_dict(raw_pr, repo=proj.repo)
                    eval_res = evaluate_pr_approvals(
                        snap, proj.pr_approvals, now_ts=ts, ignore_grace_period=True
                    )
                    for match in eval_res.matches:
                        pr_alerts.append(
                            {
                                "project_id": proj.project_id,
                                "pr_number": snap.number,
                                "title": snap.title,
                                "reason": (match.reason_title if architecture_review.approval_review_passed(
                                    dispatcher, proj, raw_pr
                                ) else "等待架构师 / AGY 审查"),
                            }
                        )
            except Exception:
                stale_repos.append(proj.project_id)
        try:
            issues = await dispatcher.github.alist_issues(proj.repo, state="open", limit=30)
            for iss in issues:
                num = int(iss["number"])
                labels = [
                    str(lbl["name"]) if isinstance(lbl, dict) else str(lbl) for lbl in iss.get("labels", [])
                ]
                parent_ref = ""
                raw_parent = iss.get("parent")
                if isinstance(raw_parent, dict) and raw_parent.get("number"):
                    p_repo = raw_parent.get("repository")
                    p_name = (
                        str(p_repo.get("name") or "")
                        if isinstance(p_repo, dict)
                        else str(raw_parent.get("repo") or proj.project_id)
                    )
                    parent_ref = f"{p_name or proj.project_id}#{int(raw_parent['number'])}"
                sub_summary = ""
                is_cross = False
                raw_sub = iss.get("subIssuesSummary")
                if isinstance(raw_sub, dict) and int(raw_sub.get("total") or 0) > 0:
                    sub_summary = f"{int(raw_sub.get('completed') or 0)}/{int(raw_sub['total'])}"
                    is_cross = True
                status_text = ""
                if proj.release_flow:
                    control = issue_control.control_state(dispatcher, proj, num)["state"]
                    status_text = {"paused": "已暂停", "pausing": "暂停中", "cancelling": "清理中",
                                   "cleanup_failed": "清理待重试", "cancelled": "取消处理中"}.get(control, "")
                    if not status_text and "stage:in-staging" in labels:
                        status_text = "待发布"
                active_issues.append(
                    {
                        "ref": f"{proj.project_id}#{num}",
                        "title": str(iss.get("title") or ""),
                        "status_text": status_text,
                        "handoff_roles": derive_next_handoff_roles(labels, release_flow=proj.release_flow),
                        "parent_ref": parent_ref,
                        "sub_summary": sub_summary,
                        "is_cross_repo": is_cross,
                    }
                )
        except Exception:
            if proj.project_id not in stale_repos:
                stale_repos.append(proj.project_id)
    cb_alerts = [c for c in dispatcher.store.list_open_circuit_breakers() if c["project_id"] in group_ids]
    agy_ok = bool(dispatcher.last_agy_health.get("ok", True))
    active_workers = dispatcher.store.count_running_tasks()
    paused = all(dispatcher.is_project_paused(p.project_id) for p in group)
    stale_note = f"上次同步过期：{', '.join(stale_repos)}" if stale_repos else ""
    html_text, bhash, markup = format_active_dashboard_card(
        pr_alerts,
        cb_alerts,
        active_issues,
        agy_ok=agy_ok,
        repo_count=len(group),
        active_workers=active_workers,
        max_workers=dispatcher.max_concurrency,
        paused=paused,
        updated_hhmm=hhmm,
        stale_note=stale_note,
    )
    return dispatcher.enqueue_pinned_dashboard(
        chat_id,
        "active",
        html_text,
        bhash,
        markup,
        thread_id=announce_thread_for_chat(group),
        force=force,
        now_ts=now_ts,
    )
