"""Owner-confirmed T4 comment submission, bound to the reviewed PR target."""

from __future__ import annotations

import subprocess
from typing import Any

from role_hub.core.models import ErrorCode, error_envelope, ok_envelope
from role_hub.core.notifications import is_t4_pending_check
from role_hub.core.parsers import format_t4_approval_command


def _mark_unavailable(dispatcher: Any, chat_id: int, msg_id: int, label: str) -> None:
    dispatcher.store.enqueue_outbox(
        "telegram",
        "edit_reply_markup",
        {
            "chat_id": chat_id,
            "message_id": msg_id,
            "reply_markup": {"inline_keyboard": [[{"text": label, "callback_data": "expired"}]]},
        },
    )


async def handle_approve_t4(
    dispatcher: Any,
    proj: Any,
    chat_id: int,
    msg_id: int,
    callback_id: str,
    act_payload: dict[str, Any],
) -> dict[str, Any]:
    pr_number = int(act_payload["pr_number"])
    expected_sha = act_payload.get("head_sha")
    expected_base = act_payload.get("base_ref")
    command = format_t4_approval_command(expected_base, expected_sha)
    try:
        prs = await dispatcher.github.alist_open_prs_with_status(proj.repo, limit=30)
    except (RuntimeError, subprocess.TimeoutExpired, OSError):
        _mark_unavailable(dispatcher, chat_id, msg_id, "⚠️ 查询失败 · 未提交")
        await dispatcher._answer_cb_safe(
            callback_id, f"PR #{pr_number} GitHub 查询失败，审批未提交，请到 GitHub 核验", show_alert=True
        )
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "t4 approval lookup failed").to_dict()
    target_pr = next((p for p in prs if int(p.get("number", 0)) == pr_number), None)
    if target_pr is None:
        _mark_unavailable(dispatcher, chat_id, msg_id, "⚠️ PR 已关闭或不可见")
        await dispatcher._answer_cb_safe(callback_id, f"PR #{pr_number} 已关闭或不可见", show_alert=True)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "pr not open").to_dict()
    live_sha = target_pr.get("headRefOid")
    live_base = target_pr.get("baseRefName")
    if command is None or live_sha != expected_sha or live_base != expected_base:
        await dispatcher._answer_cb_safe(
            callback_id, f"PR #{pr_number} 审批目标缺失或已变更，旧按钮失效，请核验新审批卡", show_alert=True
        )
        _mark_unavailable(dispatcher, chat_id, msg_id, "⚠️ 审批目标已失效")
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "t4 approval target mismatch").to_dict()
    rollup = target_pr.get("statusCheckRollup") or []
    if not isinstance(rollup, list) or not any(
        isinstance(check, dict) and is_t4_pending_check(check) for check in rollup
    ):
        _mark_unavailable(dispatcher, chat_id, msg_id, "⚠️ 当前无待处理 T4 审批")
        await dispatcher._answer_cb_safe(callback_id, f"PR #{pr_number} 当前没有待处理 T4 审批", show_alert=True)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "t4 approval no longer pending").to_dict()
    dispatcher.store.enqueue_outbox(
        "github",
        "comment",
        {"project_id": proj.project_id, "repo": proj.repo, "issue_id": pr_number, "body": command},
    )
    dispatcher.store.enqueue_outbox(
        "telegram",
        "edit_reply_markup",
        {
            "chat_id": chat_id,
            "message_id": msg_id,
            "reply_markup": {
                "inline_keyboard": [[{"text": "☑️ 已受理 T4 · 查看门禁", "url": str(target_pr.get("url") or "")}]]
                if target_pr.get("url")
                else []
            },
        },
    )
    await dispatcher._answer_cb_safe(callback_id, f"已受理 PR #{pr_number} 审批，等待 GitHub 门禁确认")
    return ok_envelope({"action": "approve_t4", "project": proj.project_id, "pr": pr_number}).to_dict()
