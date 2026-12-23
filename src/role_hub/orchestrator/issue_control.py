"""Owner-controlled plugin issue lifecycle, independent of the project-wide pause switch."""

from __future__ import annotations

import asyncio
import subprocess
import threading
from pathlib import Path
from typing import Any

from role_hub.adapters.git_worktree import (
    create_worktree,
    discard_remote_issue_branch,
    inspect_git_repo_identity,
    managed_worktree_head,
    remote_issue_branch_head,
    remove_managed_worktree,
    verify_safe_delete_target,
)
from role_hub.core.models import CloseReason, ErrorCode, IdemState, TaskStatus, error_envelope, ok_envelope


def control_state(dispatcher: Any, proj: Any, issue_id: int) -> dict[str, Any]:
    return dispatcher.store.get_poll_watermark(proj.project_id, f"issue_control:{issue_id}") or {"state": "active"}


def set_control_state(dispatcher: Any, proj: Any, issue_id: int, value: dict[str, Any]) -> None:
    dispatcher.store.set_poll_watermark(proj.project_id, f"issue_control:{issue_id}", value)


def blocked(dispatcher: Any, proj: Any, issue_id: int) -> bool:
    return issue_id > 0 and proj.release_flow and (
        dispatcher.store.has_issue_closure(proj.project_id, issue_id)
        or control_state(dispatcher, proj, issue_id)["state"] != "active"
    )


def recover_interrupted_control(dispatcher: Any, proj: Any, issue_id: int) -> None:
    ident = (proj.project_id, issue_id)
    if ident in getattr(dispatcher, "_active_issue_controls", set()):
        return
    current = control_state(dispatcher, proj, issue_id)
    state = current["state"]
    if state in {"pausing", "cancelling"}:
        set_control_state(dispatcher, proj, issue_id, {
            **current, "state": "paused" if state == "pausing" else "cleanup_failed",
        })


def control_buttons(
    dispatcher: Any, proj: Any, issue_id: int, thread_id: int | None, *, start: bool = False,
) -> list[dict[str, str]]:
    if not proj.release_flow or issue_id <= 0 or dispatcher.store.has_issue_closure(proj.project_id, issue_id):
        return []
    recover_interrupted_control(dispatcher, proj, issue_id)
    state = control_state(dispatcher, proj, issue_id)["state"]
    from role_hub.orchestrator import task_recovery

    recovery = task_recovery.recovery_buttons(dispatcher, proj, issue_id, thread_id) if state == "active" else []
    actions = []
    if state == "active":
        if start and not recovery and not dispatcher.store.has_active_issue_tasks(proj.project_id, issue_id):
            actions.append(("trigger_role", "▶️ 开始开发", {"role_id": "developer", "note": f"接手 #{issue_id}"}))
        actions.append(("issue_pause", "⏸ 暂停", {}))
    elif state == "paused":
        actions.append(("issue_resume", "▶️ 恢复", {}))
    elif state == "cleanup_failed":
        actions.append(("issue_cancel_request", "🔄 重试清理", {}))
    if state in {"active", "paused"}:
        actions.append(("issue_cancel_request", "🗑 取消", {}))
    result = recovery
    for action, label, extra in actions:
        aid = dispatcher.store.create_callback_action(
            proj.tg_chat_id, proj.project_id, action, {"issue_id": issue_id, "thread_id": thread_id, **extra}
        )
        result.append({"text": label, "callback_data": f"act:{aid}"})
    return result


def control_markup(buttons: list[dict[str, str]], label: str = "") -> dict[str, Any]:
    rows = [[{"text": label, "callback_data": "done"}]] if label else []
    if buttons and len(buttons[0]["text"]) > 8:
        rows.append([buttons[0]])
        buttons = buttons[1:]
    rows.extend(buttons[i:i + 2] for i in range(0, len(buttons), 2))
    return {"inline_keyboard": rows}


def closed_label(reason: str) -> str:
    if reason == CloseReason.CANCELLED.value:
        return "已取消"
    return "✅ 已发布 · 已关闭" if reason == CloseReason.RELEASED.value else "已关闭"


def card_state(dispatcher: Any, project_id: str, issue_id: int) -> dict[str, Any]:
    return dispatcher.store.get_poll_watermark(project_id, f"issue_cards:{issue_id}") or {}


def queue_card_edit(dispatcher: Any, proj: Any, issue_id: int, msg_id: int,
                    state: dict[str, Any], fixed: list) -> None:
    dispatcher.store.enqueue_outbox("telegram", "edit_reply_markup", {
        "project_id": proj.project_id, "chat_id": proj.tg_chat_id, "message_id": msg_id,
        "issue_card": [proj.project_id, issue_id], "card_revision": state["revision"],
        "reply_markup": {"inline_keyboard": state["rows"] + fixed},
    })


def sync_controls(dispatcher: Any, proj: Any, issue_id: int, msg_id: int | None,
                  buttons: list[dict[str, str]], label: str = "") -> None:
    dispatcher.store.sync_issue_cards(proj.project_id, issue_id, proj.tg_chat_id, msg_id,
                                      control_markup(buttons, label)["inline_keyboard"])


def active_stop_event(dispatcher: Any, proj: Any, issue_id: int, task_id: str) -> threading.Event | None:
    if not proj.release_flow or issue_id <= 0:
        return None
    event = threading.Event()
    dispatcher._issue_stop_events[task_id] = event
    return event


async def stop_issue_tasks(dispatcher: Any, proj: Any, issue_id: int) -> bool:
    active = dispatcher.store.list_active_issue_tasks(proj.project_id, issue_id)
    pending = []
    for row in active:
        tid = str(row["task_id"])
        event = dispatcher._issue_stop_events.get(tid)
        if row["status"] == "QUEUED":
            if event is not None:
                event.set()
            dispatcher.store.complete_task(tid, TaskStatus.CANCELLED)
            if event is not None:
                dispatcher._get_task_event(tid).set()
        elif event is not None:
            event.set()
            pending.append(dispatcher._get_task_event(tid))
        else:
            # An untracked running process cannot be safely stopped by guessing its identity.
            return False
    if pending:
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in pending)), timeout=35)
        except asyncio.TimeoutError:
            return False
    return not dispatcher.store.has_active_issue_tasks(proj.project_id, issue_id)


def ensure_development_worktree(dispatcher: Any, proj: Any, issue_id: int) -> Path:
    existing = dispatcher.store.list_active_worktrees(proj.project_id, issue_id)
    if existing:
        wt = existing[0]
        ok, resolved, _ = verify_safe_delete_target(
            wt["worktree_path"], proj.worktree_root, require_git_worktree=True,
            registered_check=lambda p: dispatcher.store.is_worktree_registered(proj.project_id, p),
        )
        if not ok or resolved is None:
            raise RuntimeError("registered development worktree unavailable")
        return resolved
    branch = f"rolehub/issue-{issue_id}"
    path = create_worktree(proj.local_path, proj.worktree_root, branch, base_ref=proj.staging_branch)
    dispatcher.store.register_worktree(proj.project_id, issue_id, "dev-hotfix", str(path), branch)
    return path


async def cleanup_issue_worktrees(
    dispatcher: Any, proj: Any, issue_id: int, *, discard: bool, released_heads: frozenset[str] = frozenset(),
) -> bool:
    if dispatcher.store.has_active_issue_tasks(proj.project_id, issue_id):
        return False
    ok = True
    key = f"worktree_cleanup:{issue_id}"
    evidence = dispatcher.store.get_poll_watermark(proj.project_id, key) or {}
    for wt in dispatcher.store.list_active_worktrees(proj.project_id, issue_id):
        path = str(wt["worktree_path"])
        branch = str(wt["branch_name"])
        if branch != f"rolehub/issue-{issue_id}":
            ok = False
            continue
        def registered(p: str) -> bool:
            return dispatcher.store.is_worktree_registered(proj.project_id, p)

        observed = managed_worktree_head(proj.local_path, path, proj.worktree_root, branch, registered)
        # A fresh confirmed cancellation may re-verify a still-present worktree after reconciliation.
        head = observed if Path(path).exists() else evidence.get(path)
        if not head:
            ok = False
            continue
        evidence[path] = head
        dispatcher.store.set_poll_watermark(proj.project_id, key, evidence)
        if discard:
            identity, _ = inspect_git_repo_identity(proj.local_path, allow_tilde=True)
            if not identity or identity.get("origin_slug") != proj.repo:
                ok = False
                continue
            remote_head = await asyncio.to_thread(remote_issue_branch_head, proj.local_path, branch, head)
            if remote_head is None:
                ok = False
                continue
            if remote_head:
                await dispatcher.github.aclose_registered_branch_prs(proj.repo, branch, remote_head)
                if not await asyncio.to_thread(
                    discard_remote_issue_branch, proj.local_path, branch, head, remote_head,
                ):
                    ok = False
                    continue
        cleaned, _ = await asyncio.to_thread(
            remove_managed_worktree, proj.local_path, wt["worktree_path"], proj.worktree_root,
            branch_name=branch, discard=discard, released_head=head if head in released_heads else "",
            expected_head=head,
            registered_check=registered,
        )
        if cleaned:
            dispatcher.store.mark_worktree_cleaned(proj.project_id, path)
            evidence.pop(path, None)
            dispatcher.store.set_poll_watermark(proj.project_id, key, evidence)
        else:
            ok = False
    return ok


async def handle_issue_control(
    dispatcher: Any, proj: Any, msg_id: int, callback_id: str, from_id: int, action: str, payload: dict[str, Any]
) -> dict[str, Any]:
    issue_id = int(payload["issue_id"])
    ident = (proj.project_id, issue_id)
    active = getattr(dispatcher, "_active_issue_controls", None)
    if active is None:
        active = dispatcher._active_issue_controls = set()
    if ident in active:
        await dispatcher._answer_cb_safe(callback_id, "当前工单操作处理中", show_alert=True)
        return error_envelope(ErrorCode.ERR_LOCK_BUSY, "issue control in progress").to_dict()
    recover_interrupted_control(dispatcher, proj, issue_id)
    active.add(ident)
    try:
        return await _handle_issue_control(dispatcher, proj, msg_id, callback_id, from_id, action, payload)
    finally:
        active.discard(ident)


async def _handle_issue_control(
    dispatcher: Any, proj: Any, msg_id: int, callback_id: str, from_id: int, action: str, payload: dict[str, Any]
) -> dict[str, Any]:
    num = int(payload["issue_id"])
    thread_id = payload.get("thread_id")
    current = control_state(dispatcher, proj, num)
    state = current["state"]
    closed = dispatcher.store.get_issue_close_reason(proj.project_id, num)
    if not proj.release_flow or closed:
        if proj.release_flow and closed:
            sync_controls(dispatcher, proj, num, msg_id, [], closed_label(closed))
        await dispatcher._answer_cb_safe(callback_id, "工单已关闭或操作不可用", show_alert=True)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "issue control unavailable").to_dict()
    if action in {"issue_retry", "issue_error_details"} and not closed:
        from role_hub.orchestrator import task_recovery
        return await task_recovery.handle_recovery(dispatcher, proj, msg_id, callback_id, action, payload)
    if (action in {"issue_cancel_request", "issue_cancel_renew"}
            and state in {"active", "paused", "cleanup_failed"} and not closed):
        if payload.get("issue_id") <= 0:
            return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "invalid issue").to_dict()
        aid = dispatcher.store.create_callback_action(
            proj.tg_chat_id, proj.project_id, "issue_cancel_confirm", {**payload, "requested_by": from_id}, ttl_sec=300,
        )
        renewed = action == "issue_cancel_renew"
        label = "🔄 已刷新 · 确认取消" if renewed else "⚠️ 确认取消（5分钟）"
        sync_controls(dispatcher, proj, num, msg_id, [
            {"text": label, "callback_data": f"act:{aid}"},
            *control_buttons(dispatcher, proj, num, thread_id),
        ])
        await dispatcher._answer_cb_safe(
            callback_id, "原确认已过期，已刷新。请在 5 分钟内再次确认。" if renewed
            else "取消将回收需求专属工作树，请在 5 分钟内确认。过期可点击确认按钮重新获取。",
        )
        return ok_envelope({"action": action}).to_dict()
    if action == "issue_pause" and state == "active" and not closed:
        task_ids = [str(t["task_id"]) for t in dispatcher.store.list_active_issue_tasks(proj.project_id, num)]
        set_control_state(dispatcher, proj, num, {"state": "pausing", "resume_tasks": task_ids})
        await dispatcher._answer_cb_safe(callback_id, "正在停止本工单的受管任务")
        stopped = await stop_issue_tasks(dispatcher, proj, num)
        set_control_state(dispatcher, proj, num, {"state": "paused", "resume_tasks": task_ids})
        sync_controls(dispatcher, proj, num, msg_id, control_buttons(dispatcher, proj, num, thread_id),
                      "⏸ 已暂停" if stopped else "⚠️ 暂停待核验")
        return ok_envelope({"action": action, "stopped": stopped}).to_dict()
    if action == "issue_resume" and state == "paused" and not closed:
        if dispatcher.store.has_active_issue_tasks(proj.project_id, num):
            sync_controls(dispatcher, proj, num, msg_id,
                          control_buttons(dispatcher, proj, num, thread_id), "⏸ 暂停待核验")
            await dispatcher._answer_cb_safe(callback_id, "仍有任务正在停止，请稍后恢复", show_alert=True)
            return error_envelope(ErrorCode.ERR_LOCK_BUSY, "task still stopping").to_dict()
        set_control_state(dispatcher, proj, num, {"state": "active"})
        for tid in current.get("resume_tasks", []):
            old = dispatcher.store.get_task(tid)
            if not old or old["status"] != "CANCELLED":
                continue
            role = str(old["to_role"])
            note = str(old["payload"].get("text") or old["payload"].get("message") or f"继续 #{num}")
            mode = "accept-edits" if old["payload"].get("execution_mode") == "accept-edits" else "plan"
            new_id = dispatcher.store.create_task(
                project_id=proj.project_id, issue_id=num, from_role="owner", to_role=role,
                mode="tg_resume", payload={**old["payload"], "text": note, "execution_mode": mode},
            )
            task = asyncio.create_task(dispatcher.execute_task(
                proj, new_id, role, num, note, mode=mode,
                reply_thread_id=thread_id,
            ))
            dispatcher._background_tasks.add(task)
            task.add_done_callback(dispatcher._background_tasks.discard)
        sync_controls(
            dispatcher, proj, num, msg_id, control_buttons(dispatcher, proj, num, thread_id, start=True), "▶️ 已恢复",
        )
        await dispatcher._answer_cb_safe(callback_id, "已恢复工单派发")
        return ok_envelope({"action": action}).to_dict()
    if (action == "issue_cancel_confirm" and state in {"active", "paused", "cleanup_failed"}
            and payload.get("requested_by") == from_id):
        set_control_state(dispatcher, proj, num, {"state": "cancelling"})
        await dispatcher._answer_cb_safe(callback_id, "正在停止任务并回收工作树")
        stopped = await stop_issue_tasks(dispatcher, proj, num)
        try:
            cleaned = stopped and await cleanup_issue_worktrees(dispatcher, proj, num, discard=True)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            cleaned = False
        if not cleaned:
            set_control_state(dispatcher, proj, num, {"state": "cleanup_failed"})
            sync_controls(dispatcher, proj, num, msg_id,
                          control_buttons(dispatcher, proj, num, thread_id), "⚠️ 清理待重试")
            return error_envelope(ErrorCode.ERR_LOCK_BUSY, "issue cleanup incomplete").to_dict()
        from role_hub.orchestrator.cancellation import cancel_intake_or_issue
        result = await cancel_intake_or_issue(dispatcher, proj, num, from_id, thread_id, controls_verified=True)
        set_control_state(dispatcher, proj, num, {"state": "cancelled"})
        sync_controls(dispatcher, proj, num, msg_id, [], "已取消")
        return result
    await dispatcher._answer_cb_safe(callback_id, "工单状态已变化，请使用当前按钮", show_alert=True)
    return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "issue control state changed").to_dict()


def reject_release_update(
    self: Any, proj: Any, parsed: dict[str, Any], idem_key: str, req_hash: str,
    thread_id: int | None, code: ErrorCode, reason: str, notice: str,
) -> dict[str, Any]:
    claim = self.store.enqueue_task_and_advance_tg_cursor(
        bot_id=self.bot_id, update_id=parsed["update_id"], idem_key=idem_key, request_hash=req_hash, task_spec=None,
    )
    if claim["action"] == "CONFLICT":
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "idempotency conflict").to_dict()
    if claim["action"] == "FAILED_TERMINAL":
        return claim.get("response") or error_envelope(
            ErrorCode.ERR_CONTRACT_INVALID, "previous request failed terminally",
        ).to_dict()
    if claim["action"] != "PROCEED":
        return claim.get("response") or ok_envelope({"action": claim["action"]}).to_dict()
    response = error_envelope(code, reason).to_dict()
    self.store.complete_idempotency_key(idem_key, IdemState.FAILED_TERMINAL, response=response)
    self._enqueue_tg_alert(proj, notice, thread_id=thread_id)
    return response
