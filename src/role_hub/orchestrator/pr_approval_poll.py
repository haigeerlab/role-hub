"""PR approval polling helper extracted from scheduler.py."""

from __future__ import annotations

import time
from typing import Any

from role_hub.core.notifications import (
    NotificationTarget,
    format_pr_approval_card,
    format_pr_approval_html_card,
)
from role_hub.core.parsers import format_t4_approval_command
from role_hub.core.pr_approvals import (
    MERGE_ACTION_METHODS,
    ApprovalActionKind,
    PrSnapshot,
    evaluate_pr_approvals,
    filter_notified_watermark,
    update_ready_since_map,
)
from role_hub.orchestrator import architecture_remediation, architecture_review, pr_waiting, release_authorization


def _build_pr_approval_buttons(
    dispatcher: Any,
    proj: Any,
    snap: PrSnapshot,
    rule_id: str,
    actions: tuple[ApprovalActionKind, ...],
) -> list[dict[str, str]]:
    btn_labels = {
        ApprovalActionKind.APPROVE_T4: "✅ 批准 T4",
        ApprovalActionKind.MERGE_SQUASH: "🚀 Squash 合并",
        ApprovalActionKind.MERGE_COMMIT: "🚀 Merge 合并",
        ApprovalActionKind.MERGE_REBASE: "🚀 Rebase 合并",
    }
    buttons: list[dict[str, str]] = []
    for action in actions:
        if action == ApprovalActionKind.NOTIFY_ONLY:
            continue
        if action == ApprovalActionKind.APPROVE_T4:
            if not format_t4_approval_command(snap.base_ref, snap.head_sha):
                continue
            act_type = "pr_approve_t4"
        elif action in MERGE_ACTION_METHODS:
            act_type = "pr_merge_request" if proj.pr_approvals.confirm_before_merge else "pr_merge_execute"
        else:
            continue
        aid = dispatcher.store.create_callback_action(
            proj.tg_chat_id,
            proj.project_id,
            act_type,
            {
                "pr_number": snap.number,
                "rule_id": rule_id,
                "action": action.value,
                "base_ref": snap.base_ref,
                "base_sha": snap.base_sha,
                "head_sha": snap.head_sha,
                "url": snap.url,
            },
        )
        buttons.append({"text": btn_labels[action], "callback_data": f"act:{aid}"})
    return buttons


async def tick_pr_approval_poll(
    dispatcher: Any,
    proj: Any,
    *,
    now_ts: int | None = None,
    open_prs: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Poll open PRs against declarative pr_approvals rules with dedup, grace period, and cold-start seed."""
    policy = proj.pr_approvals
    if not policy.enabled:
        return []
    ts = int(time.time()) if now_ts is None else now_ts
    prs = (
        open_prs
        if open_prs is not None
        else await dispatcher.github.alist_open_prs_with_status(proj.repo, limit=50)
    )
    wm = dispatcher.store.get_poll_watermark(proj.project_id, "pr_approval") or {}
    raw_notified = wm.get("notified") if isinstance(wm.get("notified"), dict) else {}
    prev_ready = wm.get("ready_since") if isinstance(wm.get("ready_since"), dict) else {}
    prev_seeded = (
        {str(r) for r in wm.get("seeded_rules", [])}
        if isinstance(wm.get("seeded_rules"), list)
        else set()
    )

    notified = filter_notified_watermark(raw_notified, now_ts=ts)
    cold_start_rules = (
        {
            r.rule_id
            for r in policy.rules
            if r.enabled and r.rule_id != "t4_guard_pending" and r.rule_id not in prev_seeded
        }
        if policy.cold_start_seed
        else set()
    )
    active_ready: set[str] = set()
    alerted: list[dict[str, Any]] = []

    for raw_pr in prs:
        if not isinstance(raw_pr, dict):
            continue
        snap = PrSnapshot.from_github_dict(raw_pr, repo=proj.repo)
        if snap.number <= 0:
            continue
        eval_res = evaluate_pr_approvals(snap, policy, now_ts=ts, ready_since=prev_ready)
        active_ready.update(eval_res.active_ready_keys)
        if proj.release_flow:
            evidence = dispatcher.store.get_poll_watermark(proj.project_id, f"pr_arch_review:{snap.number}") or {}
            if evidence.get("state") == "blocked" and evidence.get("head") == snap.head_sha:
                await architecture_remediation.schedule_remediation(dispatcher, proj, raw_pr, evidence)

        if cold_start_rules:
            seed_res = evaluate_pr_approvals(snap, policy, now_ts=ts, ignore_grace_period=True)
            for match in seed_res.matches:
                if match.rule_id in cold_start_rules:
                    if not proj.release_flow:
                        notified[match.dedupe_key] = ts

        if proj.release_flow and (not eval_res.matches or raw_pr.get("isCrossRepository") is not False):
            pr_waiting.notify_waiting(dispatcher, proj, snap, raw_pr, notified, ts)

        version_files = {"pyproject.toml", "package.json", "VERSION", "plugin.json"}
        version_change = proj.release_flow and any(
            isinstance(f, dict) and (f.get("path") in version_files
                                     or str(f.get("path") or "").endswith("/plugin.json"))
            for f in (raw_pr.get("files") or [])
        )
        for match in eval_res.matches:
            dedupe_key = match.dedupe_key
            if proj.release_flow:
                dedupe_key += ":" + str(raw_pr.get("baseRefOid") or "")
            if match.rule_id in cold_start_rules or dedupe_key in notified:
                continue
            if proj.release_flow and not architecture_review.approval_review_passed(dispatcher, proj, raw_pr):
                architecture_review.request_review(dispatcher, proj, raw_pr)
                continue
            release_version = (
                await release_authorization.changed_version(dispatcher, proj, raw_pr) if version_change else None
            )
            reason = match.reason_title
            if release_version:
                reason = f"发版 v{release_version} · {reason}"
            elif version_change:
                reason = f"版本文件 PR · {reason}"
            if proj.tg_ui_mode == "html":
                action_buttons = _build_pr_approval_buttons(dispatcher, proj, snap, match.rule_id, match.actions)
                card, markup = format_pr_approval_html_card(
                    proj.project_id,
                    snap.number,
                    snap.title,
                    snap.url,
                    reason_title=reason,
                    reason_detail=(
                        "架构师 / AGY 已审查。" + match.reason_detail if proj.release_flow else match.reason_detail
                    ),
                    head_sha=snap.head_sha,
                    base_ref=snap.base_ref,
                    rule_id=match.rule_id,
                    action_buttons=action_buttons,
                )
                dispatcher._enqueue_tg_alert(
                    proj,
                    card,
                    disable_notification=not match.urgent,
                    target=NotificationTarget.ANNOUNCE,
                    detail_url=snap.url or None,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    reply_markup=markup,
                )
            else:
                card = format_pr_approval_card(
                    proj.project_id,
                    snap.number,
                    snap.title,
                    snap.url,
                    reason_title=reason,
                    head_sha=snap.head_sha,
                    base_ref=snap.base_ref,
                    rule_id=match.rule_id,
                )
                dispatcher._enqueue_tg_alert(
                    proj,
                    card,
                    disable_notification=not match.urgent,
                    target=NotificationTarget.ANNOUNCE,
                    detail_url=snap.url or None,
                )
            notified[dedupe_key] = ts
            alerted.append(
                {
                    "pr_number": snap.number,
                    "rule_id": match.rule_id,
                    "dedupe_key": dedupe_key,
                }
            )

    next_ready = update_ready_since_map(prev_ready, frozenset(active_ready), now_ts=ts)
    next_seeded = sorted(prev_seeded | cold_start_rules)
    if notified != raw_notified or next_ready != prev_ready or set(next_seeded) != prev_seeded:
        dispatcher.store.set_poll_watermark(
            proj.project_id,
            "pr_approval",
            {
                "notified": notified,
                "ready_since": next_ready,
                "seeded_rules": next_seeded,
            },
        )
    return alerted
