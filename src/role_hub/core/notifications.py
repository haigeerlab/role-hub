"""Pure notification tiering, routing, truncation, and card formatters (C01 zero I/O)."""

from __future__ import annotations

import hashlib
import re
from enum import Enum

from role_hub.core.cards import (
    compute_business_hash,
    derive_next_handoff_roles,
    escape_html,
    format_active_dashboard_card,
    format_assets_dashboard_card,
    format_handoff_reminder_html_card,
    format_issue_completed_html_card,
    format_new_issue_html_card,
    format_release_html_card,
    format_t4_pending_html_card,
    truncate_html_lines,
)
from role_hub.core.parsers import format_t4_approval_command

__all__ = [
    "NotificationTarget",
    "NotificationTier",
    "compute_business_hash",
    "compute_card_hash",
    "derive_next_handoff_roles",
    "escape_html",
    "extract_issue_numbers_from_text",
    "format_active_dashboard_card",
    "format_assets_dashboard_card",
    "format_handoff_reminder_html_card",
    "format_issue_completed_html_card",
    "format_issue_status_card",
    "format_new_issue_card",
    "format_new_issue_html_card",
    "format_new_issues_batch_card",
    "format_release_card",
    "format_release_html_card",
    "format_t4_pending_card",
    "format_t4_pending_html_card",
    "is_silent_tier",
    "is_t4_pending_check",
    "resolve_notification_thread",
    "should_emit_health_alert",
    "truncate_html_lines",
    "truncate_tg_message",
]


class NotificationTier(str, Enum):
    """Four-level Telegram noise-control funnel."""

    P0_URGENT = "p0"
    P1_SUMMARY = "p1"
    P2_CARD_UPDATE = "p2"
    P3_SUPPRESSED = "p3"


class NotificationTarget(str, Enum):
    """Logical Telegram destination thread category."""

    ANNOUNCE = "announce"
    PROJECT = "project"
    OPS = "ops"
    EXPLICIT = "explicit"


_ISSUE_REF_RE = re.compile(r"(?<![A-Za-z0-9/&#])#([1-9][0-9]*)\b")
_SIGNOFF_ICON = {
    "PASS": "✅",
    "STALE": "⚠️",
    "PENDING": "⏳",
    "FAIL": "❌",
}
_T4_PENDING_STATES = frozenset({"action_required", "pending", "failure"})


def is_silent_tier(tier: NotificationTier) -> bool:
    """Return True when a notification tier must set Telegram disable_notification=True."""
    return tier in (NotificationTier.P1_SUMMARY, NotificationTier.P2_CARD_UPDATE)


def resolve_notification_thread(
    *,
    target: NotificationTarget,
    explicit_thread_id: int | None,
    default_thread_id: int | None,
    announce_thread_id: int | None,
    ops_thread_id: int | None,
) -> int | None:
    """Resolve effective Telegram thread_id with deterministic fallback chains."""
    if target == NotificationTarget.EXPLICIT:
        return explicit_thread_id if explicit_thread_id is not None else default_thread_id
    if target == NotificationTarget.ANNOUNCE:
        return announce_thread_id if announce_thread_id is not None else default_thread_id
    if target == NotificationTarget.OPS:
        if ops_thread_id is not None:
            return ops_thread_id
        return announce_thread_id if announce_thread_id is not None else default_thread_id
    return default_thread_id


def truncate_tg_message(
    text: str,
    *,
    max_chars: int = 600,
    max_lines: int = 10,
    detail_url: str | None = None,
) -> str:
    """Truncate outbound Telegram text by line and character caps without altering short messages."""
    lines = text.splitlines()
    truncated = False
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True
    body = "\n".join(lines)
    suffix = f"\n🔗 详情：{detail_url}" if detail_url else ""
    if not truncated and len(body) <= max_chars:
        return text

    url_already_present = bool(detail_url and detail_url in body)
    effective_suffix = "" if url_already_present else suffix
    budget = max(1, max_chars - 1 - len(effective_suffix))
    if len(body) > budget:
        body = body[:budget].rstrip()
        truncated = True
        if detail_url and url_already_present and detail_url not in body:
            fallback_budget = max(1, max_chars - 1 - len(suffix))
            body = body[:fallback_budget].rstrip()
    if not truncated:
        return body + effective_suffix
    if detail_url and detail_url in body:
        return f"{body}…"
    return f"{body}…{suffix}"


def extract_issue_numbers_from_text(text: str) -> list[int]:
    """Extract unique positive GitHub issue numbers (`#123`) in order, skipping URL fragments."""
    seen: set[int] = set()
    out: list[int] = []
    for match in _ISSUE_REF_RE.finditer(text):
        num = int(match.group(1))
        if num not in seen:
            seen.add(num)
            out.append(num)
    return out


def compute_card_hash(text: str) -> str:
    """Return a short deterministic SHA-256 digest for idempotent P2 card edits."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def should_emit_health_alert(
    *,
    prev_ok: bool,
    current_ok: bool,
    prev_error_code: str | None,
    current_error_code: str | None,
    last_alert_ts: int,
    now_ts: int,
    cooldown_sec: int = 1800,
) -> tuple[bool, str]:
    """Decide whether a health probe transition should emit an alert or recovery card."""
    if not current_ok:
        if prev_ok or current_error_code != prev_error_code or (now_ts - last_alert_ts) >= cooldown_sec:
            return True, "alert"
        return False, "cooldown"
    if not prev_ok and last_alert_ts > 0:
        return True, "recovered"
    return False, "healthy"


def is_t4_pending_check(check: dict[str, object]) -> bool:
    """Return True if a GitHub statusCheckRollup item indicates a pending T4 guard check."""
    label = f"{check.get('context', '')} {check.get('name', '')}".lower()
    if "t4-guard" not in label and "t4_guard" not in label:
        return False
    state = str(check.get("state", "")).lower()
    conclusion = str(check.get("conclusion", "")).lower()
    status = str(check.get("status", "")).lower()
    description = str(check.get("description", "")).lower()
    if state == "success" or conclusion == "success":
        return False
    return (
        state in _T4_PENDING_STATES
        or conclusion in _T4_PENDING_STATES
        or status in _T4_PENDING_STATES
        or "/t4-approve" in description
    )


def format_release_card(
    project_id: str,
    tag: str,
    title: str,
    url: str,
    closed_issues: list[tuple[int, str]],
    *,
    notes_excerpt: str = "",
) -> str:
    """Format a quiet P1 release announcement card."""
    heading = f"🚀【{project_id} · 发版】{tag}"
    if title and title.strip() and title.strip() != tag:
        heading = f"{heading} — {title.strip()}"
    lines = [heading]
    if closed_issues:
        for iid, ititle in closed_issues[:5]:
            clean = ititle.strip()
            lines.append(f"• #{iid} {clean}" if clean else f"• #{iid}")
        remaining = len(closed_issues) - 5
        if remaining > 0:
            lines.append(f"• …及其他 {remaining} 项")
    elif notes_excerpt.strip():
        first_line = notes_excerpt.strip().splitlines()[0].strip()
        lines.append(f"• {first_line}")
    if url:
        lines.append(f"🔗 {url}")
    return truncate_tg_message("\n".join(lines), detail_url=url or None)


def format_new_issue_card(
    project_id: str,
    issue_id: int,
    title: str,
    labels: list[str],
    url: str,
    *,
    author: str = "",
) -> str:
    """Format a quiet P1 single new-issue card."""
    lines = [f"🆕【{project_id} · 新工单】#{issue_id} {title.strip()}"]
    meta: list[str] = []
    if author.strip():
        meta.append(f"发起：{author.strip()}")
    if labels:
        meta.append(f"标签：{', '.join(sorted(set(labels))[:5])}")
    if meta:
        lines.append(" | ".join(meta))
    if url:
        lines.append(f"🔗 {url}")
    return truncate_tg_message("\n".join(lines), detail_url=url or None)


def format_new_issues_batch_card(
    project_id: str,
    items: list[tuple[int, str, str]],
    repo_url: str,
) -> str:
    """Format a quiet P1 coalesced batch card when >3 issues arrive in one poll."""
    lines = [f"🆕【{project_id} · 新增 {len(items)} 条工单】"]
    for iid, ititle, _ in items[:5]:
        lines.append(f"• #{iid} {ititle.strip()}")
    remaining = len(items) - 5
    if remaining > 0:
        lines.append(f"• …及其他 {remaining} 项")
    if repo_url:
        lines.append(f"🔗 {repo_url}")
    return truncate_tg_message("\n".join(lines), detail_url=repo_url or None)


def format_t4_pending_card(
    project_id: str,
    pr_number: int,
    title: str,
    url: str,
    *,
    head_sha: str = "",
    base_ref: str = "",
) -> str:
    """Format an urgent P0 T4 approval alert card."""
    command = format_t4_approval_command(base_ref, head_sha)
    lines = [f"🔔【{project_id} · 待拍板】PR #{pr_number} 触发 T4 门禁"]
    if title.strip():
        lines.append(f"标题：{title.strip()}")
    if command:
        lines.append(f"请核验后执行：{command}")
    else:
        lines.append("审批目标信息缺失，请在 GitHub 核验后审批。")
    if url:
        lines.append(f"🔗 {url}")
    return truncate_tg_message("\n".join(lines), detail_url=url or None)


def format_issue_status_card(
    project_id: str,
    issue_id: int,
    title: str,
    stage: str,
    signoffs: dict[str, str],
    open_items: int,
    url: str,
) -> str:
    """Format a compact P2 in-place editable status card for an issue topic."""
    lines = [
        f"📌【{project_id} · #{issue_id}】{title.strip()}",
        f"阶段：{stage} | 待改项：{open_items}",
    ]
    if signoffs:
        parts = [f"{role}{_SIGNOFF_ICON.get(status, status)}" for role, status in sorted(signoffs.items())]
        lines.append(f"签收：{' · '.join(parts)}")
    if url:
        lines.append(f"🔗 {url}")
    return truncate_tg_message("\n".join(lines), detail_url=url or None)
