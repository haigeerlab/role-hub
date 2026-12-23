"""Owner-operated recovery for failed managed development tasks."""

from __future__ import annotations

import asyncio
from typing import Any

from role_hub.core.models import ErrorCode, error_envelope, ok_envelope
from role_hub.orchestrator import issue_control

_REASONS = {
    ErrorCode.ERR_CONTRACT_INVALID.value: "开发结果未通过交付检查，已有工作已保留。",
    ErrorCode.ERR_AGY_OFFLINE.value: "开发服务暂时不可用，已有工作已保留。",
    ErrorCode.ERR_QUOTA_EXCEEDED.value: "开发服务额度暂时不足，请稍后重试。",
    ErrorCode.ERR_TIMEOUT.value: "开发任务运行超时，已有工作已保留。",
    ErrorCode.ERR_WORKTREE_CONFLICT.value: "需求独立工作树暂时不可用，请核验后重试。",
    ErrorCode.ERR_LOCK_BUSY.value: "当前工单正在处理其他任务，请稍后重试。",
    ErrorCode.ERR_CIRCUIT_OPEN.value: "整改已达到自动处理上限，等待 Owner 裁决。",
}
_RETRYABLE = frozenset(_REASONS) - {ErrorCode.ERR_CIRCUIT_OPEN.value}


def _key(issue_id: int) -> str:
    return f"development_recovery:{issue_id}"


def _failed_task(dispatcher: Any, proj: Any, issue_id: int) -> dict[str, Any] | None:
    latest = dispatcher.store.get_poll_watermark(proj.project_id, _key(issue_id)) or {}
    task_id = latest.get("task_id")
    if not isinstance(task_id, str):
        return None
    row = dispatcher.store.get_task(task_id)
    if (row and row["project_id"] == proj.project_id and row["issue_id"] == issue_id
            and row["to_role"] == "dev-hotfix" and row["status"] in {"BLOCKED", "FAIL"}
            and isinstance(row.get("payload"), dict) and row["payload"].get("execution_mode") == "accept-edits"):
        return row
    return None


def recovery_buttons(dispatcher: Any, proj: Any, issue_id: int, thread_id: int | None) -> list[dict[str, str]]:
    task = _failed_task(dispatcher, proj, issue_id)
    if not task or dispatcher.store.has_active_issue_tasks(proj.project_id, issue_id):
        return []
    actions = [("issue_error_details", "ℹ️ 详情")]
    if task["error_code"] in _RETRYABLE:
        actions.insert(0, ("issue_retry", "🔄 重试"))
    return [{"text": label, "callback_data": "act:" + dispatcher.store.create_callback_action(
        proj.tg_chat_id, proj.project_id, action,
        {"issue_id": issue_id, "task_id": task["task_id"], "thread_id": thread_id},
    )} for action, label in actions]


async def run_managed_task(dispatcher: Any, proj: Any, task_id: str, role_id: str, issue_id: int,
                           message: str, **kwargs: Any) -> dict[str, Any]:
    dispatcher.store.set_poll_watermark(proj.project_id, _key(issue_id), {"task_id": task_id})
    thread = kwargs.get("reply_thread_id")
    if not issue_control.blocked(dispatcher, proj, issue_id):
        issue_control.sync_controls(dispatcher, proj, issue_id, None,
                                    issue_control.control_buttons(dispatcher, proj, issue_id, thread), "开发中")
    result = await dispatcher._execute_task(proj, task_id, role_id, issue_id, message, **kwargs)
    task = dispatcher.store.get_task(task_id)
    if not task or issue_control.blocked(dispatcher, proj, issue_id):
        return result
    failed = task["status"] in {"BLOCKED", "FAIL"}
    buttons = issue_control.control_buttons(dispatcher, proj, issue_id, thread)
    old_card = task["payload"].get("recovery_card") if isinstance(task["payload"], dict) else None
    mid = (old_card["message_id"] if isinstance(old_card, dict) and old_card.get("chat_id") == proj.tg_chat_id
           and type(old_card.get("message_id")) is int and old_card["message_id"] > 0 else None)
    if failed:
        label = "等待处理"
        reason = _REASONS.get(task["error_code"], "开发任务未完成，请查看工单。")
        dispatcher._enqueue_tg_alert(proj, f"⚠️ 工单 #{issue_id} 开发等待处理\n{reason}", thread_id=thread,
                                     reply_markup=issue_control.control_markup(buttons))
    elif task["status"] == "PASS":
        label = "✅ 重试完成" if mid else "✅ 开发完成"
    else:
        label = "开发已停止"
    issue_control.sync_controls(dispatcher, proj, issue_id, mid, buttons, label)
    return result


async def handle_recovery(dispatcher: Any, proj: Any, msg_id: int, callback_id: str, action: str,
                          payload: dict[str, Any]) -> dict[str, Any]:
    issue_id = int(payload["issue_id"])
    row = _failed_task(dispatcher, proj, issue_id)
    if not row or row["task_id"] != payload.get("task_id"):
        await dispatcher._answer_cb_safe(callback_id, "原任务状态已更新，请查看最新卡片。", show_alert=True)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "stale recovery action").to_dict()
    thread = payload.get("thread_id")

    def refresh_current() -> None:
        closed = dispatcher.store.get_issue_close_reason(proj.project_id, issue_id)
        if closed:
            issue_control.sync_controls(dispatcher, proj, issue_id, msg_id, [], issue_control.closed_label(closed))
            return
        rows = issue_control.card_state(dispatcher, proj.project_id, issue_id).get("rows", [])
        first = rows[0][0] if rows and rows[0] else {}
        label = first.get("text", "") if first.get("callback_data") == "done" else ""
        buttons = issue_control.control_buttons(dispatcher, proj, issue_id, thread, start=label == "▶️ 已恢复")
        if first and not label:
            # An outstanding cancellation confirmation is the sole shared action row without a status label.
            buttons = [first, *buttons]
        elif not label:
            state = issue_control.control_state(dispatcher, proj, issue_id)["state"]
            label = {"paused": "⏸ 已暂停", "cleanup_failed": "⚠️ 清理待重试"}.get(state, "等待处理")
            if state == "active" and dispatcher.store.has_active_issue_tasks(proj.project_id, issue_id):
                label = "开发中"
        issue_control.sync_controls(dispatcher, proj, issue_id, msg_id, buttons, label)

    if action == "issue_error_details":
        code = row["error_code"] if row["error_code"] in _REASONS else "UNKNOWN"
        refresh_current()
        await dispatcher._answer_cb_safe(callback_id, f"任务 {row['task_id']}\n错误码：{code}", show_alert=True)
        return ok_envelope({"action": action}).to_dict()

    def ready() -> bool:
        current = _failed_task(dispatcher, proj, issue_id)
        return bool(current and current["task_id"] == row["task_id"] and current["error_code"] in _RETRYABLE
                    and not dispatcher.is_project_paused(proj.project_id)
                    and not issue_control.blocked(dispatcher, proj, issue_id)
                    and not dispatcher.store.has_active_issue_tasks(proj.project_id, issue_id)
                    and proj.enables_role("dev-hotfix")
                    and dispatcher.store.get_issue_creation_notice(proj.project_id, issue_id))

    if not ready():
        refresh_current()
        await dispatcher._answer_cb_safe(callback_id, "工单暂停、已处理或正在执行，请查看最新状态。", show_alert=True)
        return error_envelope(ErrorCode.ERR_LOCK_BUSY, "recovery unavailable").to_dict()
    try:
        remote = await dispatcher.github.aget_issue(proj.repo, issue_id)
    except (RuntimeError, OSError, ValueError):
        remote = {}
    still_ready = ready()
    if (not isinstance(remote, dict) or remote.get("number") != issue_id
            or remote.get("state") != "OPEN" or not still_ready):
        if still_ready:
            issue_control.sync_controls(
                dispatcher, proj, issue_id, msg_id,
                issue_control.control_buttons(dispatcher, proj, issue_id, thread), "等待核验",
            )
        else:
            refresh_current()
        await dispatcher._answer_cb_safe(callback_id, "未能确认工单仍处于打开状态，请稍后重试。", show_alert=True)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "issue not confirmed open").to_dict()
    original = row["payload"]
    note = original.get("text") or original.get("message")
    if not isinstance(note, str) or not note.strip():
        await dispatcher._answer_cb_safe(callback_id, "原任务缺少可重试内容，请重新发起开发。", show_alert=True)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "missing original request").to_dict()
    new_payload = {**original, "recovery_card": {"chat_id": proj.tg_chat_id, "message_id": msg_id}}
    new_id = dispatcher.store.create_task(project_id=proj.project_id, issue_id=issue_id, from_role="owner",
                                         to_role="dev-hotfix", mode="tg_retry", payload=new_payload)
    dispatcher.store.set_poll_watermark(proj.project_id, _key(issue_id), {"task_id": new_id})
    task = asyncio.create_task(dispatcher.execute_task(proj, new_id, "dev-hotfix", issue_id, note,
                                                       mode="accept-edits", reply_thread_id=thread))
    dispatcher._background_tasks.add(task)
    task.add_done_callback(dispatcher._background_tasks.discard)
    issue_control.sync_controls(
        dispatcher, proj, issue_id, msg_id,
        issue_control.control_buttons(dispatcher, proj, issue_id, thread), "🔄 已安排重试",
    )
    await dispatcher._answer_cb_safe(callback_id, "已安排原工单重试，保留现有工作。")
    return ok_envelope({"action": action, "taskId": new_id}).to_dict()
