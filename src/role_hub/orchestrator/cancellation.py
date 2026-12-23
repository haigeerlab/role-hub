"""TG owner cancellation and cross-repository intake closure orchestration."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from role_hub.adapters.git_worktree import remove_worktree
from role_hub.core.models import CloseReason, ErrorCode, StageLabel, error_envelope, ok_envelope

if TYPE_CHECKING:
    from role_hub.orchestrator.dispatcher import ProjectConfig, RoleHubDispatcher


def _cancel_one_issue(dispatcher: RoleHubDispatcher, proj: ProjectConfig, issue_id: int) -> tuple[list[str], list[str]]:
    if dispatcher.store.has_issue_closure(proj.project_id, issue_id):
        return [], []
    if not dispatcher.store.enqueue_issue_cancellation(proj.project_id, proj.repo, issue_id):
        return [], []
    cleaned: list[str] = []
    cleanup_errors: list[str] = []
    for wt in dispatcher.store.list_active_worktrees(proj.project_id, issue_id):
        wt_path = str(wt["worktree_path"])
        ok, reason = remove_worktree(
            proj.local_path,
            wt_path,
            proj.worktree_root,
            registered_check=lambda p: dispatcher.store.is_worktree_registered(proj.project_id, p),
        )
        if ok:
            dispatcher.store.mark_worktree_cleaned(proj.project_id, wt_path)
            cleaned.append(wt_path)
        else:
            cleanup_errors.append(reason)
    return cleaned, cleanup_errors


async def cancel_intake_or_issue(
    dispatcher: RoleHubDispatcher, proj: ProjectConfig, issue_id: int, from_id: int | None, thread_id: int | None,
    *, controls_verified: bool = False,
) -> dict[str, Any]:
    close_reason = dispatcher.store.get_issue_close_reason(proj.project_id, issue_id)
    if close_reason is not None and close_reason != CloseReason.CANCELLED.value:
        dispatcher._enqueue_tg_alert(
            proj, f"工单 #{issue_id} 已关闭（{close_reason}），不能取消已关闭的工单。",
            thread_id=thread_id, disable_notification=True,
        )
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "issue already closed for another reason").to_dict()
    if proj.release_flow and not controls_verified:
        if close_reason == CloseReason.CANCELLED.value:
            return ok_envelope({"action": "already_cancelled", "issue": issue_id}).to_dict()
        from role_hub.orchestrator.issue_control import control_buttons, control_markup
        dispatcher._enqueue_tg_alert(
            proj, f"请使用工单 #{issue_id} 的取消按钮确认清理。", thread_id=thread_id,
            reply_markup=control_markup(control_buttons(dispatcher, proj, issue_id, thread_id)),
        )
        return ok_envelope({"action": "confirmation_required", "issue": issue_id}).to_dict()
    draft = dispatcher.store.find_intake_mother(proj.project_id, issue_id)
    cancelled_children: list[str] = []
    retained_children: list[str] = []
    if draft is not None:
        plan = draft["plan"]
        numbers = draft["created_state"].get("sub_numbers", {})
        for sub in plan.get("sub_tasks", []):
            child_id = int(numbers.get(sub["key"]) or 0)
            if child_id <= 0:
                continue
            child = dispatcher.projects.get(sub["project_id"])
            ref = f"{sub['project_id']}#{child_id}"
            if child is None or child.tg_chat_id != proj.tg_chat_id or from_id not in child.owner_tg_ids:
                retained_children.append(f"{ref}（无权限或项目已变更）")
                continue
            if dispatcher.store.has_issue_closure(child.project_id, child_id):
                continue
            try:
                remote = await dispatcher.github.aget_issue(child.repo, child_id)
            except (RuntimeError, ValueError, OSError):
                retained_children.append(f"{ref}（状态暂不可查）")
                continue
            if not isinstance(remote, dict) or str(remote.get("state", "")).upper() != "OPEN":
                retained_children.append(f"{ref}（已关闭或状态未知）")
                continue
            labels = {str(x.get("name") if isinstance(x, dict) else x) for x in remote.get("labels", [])}
            stages = {label for label in labels if label.startswith("stage:")}
            if (
                stages != {StageLabel.PREP.value}
                or dispatcher.store.has_active_issue_tasks(child.project_id, child_id)
                or dispatcher.store.list_active_worktrees(child.project_id, child_id)
                or dispatcher.store.get_signoffs(child.project_id, child_id)
            ):
                retained_children.append(f"{ref}（已开工或无法证明未开工）")
                continue
            _cancel_one_issue(dispatcher, child, child_id)
            cancelled_children.append(ref)
        dispatcher.store.update_intake_draft_state(draft["req_key"], status="CANCELLED")

    # Send the cancellation summary before closing the dedicated Topic.
    summary = f"已受理取消 #{issue_id}。"
    if cancelled_children:
        summary += "\n联动取消：" + "、".join(cancelled_children)
    if retained_children:
        summary += "\n保留子单：" + "、".join(retained_children)
    dispatcher._enqueue_tg_alert(proj, summary, thread_id=thread_id, disable_notification=True)
    notice = dispatcher.store.get_issue_creation_notice(proj.project_id, issue_id)
    if not proj.release_flow and draft is not None and notice and notice.get("message_id"):
        dispatcher.store.enqueue_outbox("telegram", "edit_reply_markup", {
            "chat_id": proj.tg_chat_id,
            "message_id": int(notice["message_id"]),
            "reply_markup": {"inline_keyboard": [[{"text": "已取消", "callback_data": "done"}]]},
        })
    cleaned, cleanup_errors = _cancel_one_issue(dispatcher, proj, issue_id)
    return ok_envelope({
        "cancelled": issue_id, "cleanedWorktrees": cleaned, "cleanupErrors": cleanup_errors,
        "cancelledChildren": cancelled_children, "retainedChildren": retained_children,
    }).to_dict()
