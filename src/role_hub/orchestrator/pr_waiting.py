"""Explain why a non-auto-merge PR has no actionable approval yet."""

from __future__ import annotations

from typing import Any

from role_hub.core.notifications import NotificationTarget
from role_hub.core.pr_approvals import evaluate_ci_green, is_t4_incomplete_check


def waiting_reason(snap: Any, raw: dict[str, Any], policy: Any) -> str | None:
    if snap.state != "OPEN" or snap.has_auto_merge:
        return None
    if raw.get("isCrossRepository") is not False:
        return "外部仓 PR，需人工核验来源及改动"
    if snap.is_draft:
        return "草稿 PR，等待转为正式审查"
    if snap.labels & policy.ignore_labels:
        return "PR 已暂停或暂不合并"
    if snap.base_ref not in policy.allowed_base_refs:
        return "目标分支不在合并授权范围"
    if snap.mergeable == "CONFLICTING" or snap.merge_state_status == "DIRTY":
        return "分支存在合并冲突，等待修复"
    if snap.review_decision in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}:
        return "GitHub 审查尚未完成，等待审查或整改"
    if any(is_t4_incomplete_check(item) for item in snap.checks):
        return "等待 T4 门禁及架构审查"
    green, reason = evaluate_ci_green(snap.checks)
    if not green:
        return "CI 正在运行或尚未通过" if reason in {"no_checks", "check_in_progress"} else "CI 未通过，等待整改"
    if snap.merge_state_status not in {"CLEAN", "HAS_HOOKS"}:
        return "GitHub 合并条件未满足，等待解除阻塞"
    return None


def notify_waiting(dispatcher: Any, proj: Any, snap: Any, raw: dict[str, Any],
                   notified: dict[str, int], ts: int, *, reason: str | None = None) -> None:
    reason = reason or waiting_reason(snap, raw, proj.pr_approvals)
    if reason is None:
        return
    key = f"waiting:{snap.number}:{snap.base_ref}:{snap.head_sha}:{reason}"
    if key in notified:
        return
    dispatcher._enqueue_tg_alert(
        proj, f"PR #{snap.number} 等待处理 · {reason}\n查看 PR 以核对当前状态。",
        disable_notification=True, target=NotificationTarget.ANNOUNCE,
        reply_markup={"inline_keyboard": [[{"text": "查看 PR",
                                           "url": f"https://github.com/{proj.repo}/pull/{snap.number}"}]]},
    )
    notified[key] = ts
