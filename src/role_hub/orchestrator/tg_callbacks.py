"""Telegram Phase 1 callback, pinned dashboard outbox, and handoff helpers."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from role_hub.core.models import ROLE_DISPLAY_NAMES, ErrorCode, error_envelope, ok_envelope
from role_hub.core.notifications import (
    NotificationTarget,
    compute_card_hash,
    format_handoff_reminder_html_card,
    format_issue_completed_html_card,
    format_issue_status_card,
    resolve_notification_thread,
)
from role_hub.core.parsers import compute_request_hash, redact_secrets
from role_hub.core.routing import parse_callback_action
from role_hub.orchestrator import architecture_remediation, issue_control, release_authorization
from role_hub.orchestrator.pr_approval_actions import (
    handle_pr_approval_execute,
    handle_pr_merge_cancel,
    handle_pr_merge_request,
)

_HANDOFF_BUTTON_LABELS: dict[str, str] = {
    "product": "启动产品评审",
    "designer": "启动设计",
    "architect": "启动架构",
    "security": "启动安全审计",
    "qa": "启动测试",
    "developer": "启动开发",
    "dev-hotfix": "热修开发",
    "dev-feature": "启动开发",
}


def enqueue_pinned_dashboard(
    dispatcher: Any,
    chat_id: int,
    board_kind: str,
    text: str,
    business_hash: str,
    reply_markup: dict[str, Any] | None,
    *,
    thread_id: int | None = None,
    force: bool = False,
    min_edit_interval_sec: int = 60,
    now_ts: int | None = None,
) -> int:
    """Enqueue an idempotent pinned dashboard upsert with hash dedup and edit throttling."""
    now = int(time.time()) if now_ts is None else now_ts
    existing = dispatcher.store.get_pinned_dashboard(chat_id, board_kind)
    if existing is not None and not force:
        if str(existing["business_hash"]) == business_hash:
            return 0
        if (now - int(existing["last_edited_at"])) < min_edit_interval_sec:
            return 0
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "board_kind": board_kind,
        "thread_id": thread_id,
        "text": redact_secrets(text),
        "business_hash": business_hash,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "force": bool(force),
        "now_ts": now,
    }
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    return dispatcher.store.enqueue_outbox("telegram", "upsert_pinned_dashboard", payload)


def enqueue_handoff_reminder(
    dispatcher: Any,
    proj: Any,
    issue_id: int,
    title: str,
    *,
    from_role: str,
    to_roles: list[str] | tuple[str, ...],
    note: str = "",
    url: str | None = None,
    thread_id: int | None = None,
) -> int:
    """Send a handoff reminder card WITHOUT auto-starting any AI role (Owner must click or @)."""
    issue_url = url if url is not None else f"https://github.com/{proj.repo}/issues/{issue_id}"
    btn_row: list[dict[str, str]] = []
    for role_id in to_roles[:3]:
        aid = dispatcher.store.create_callback_action(
            proj.tg_chat_id,
            proj.project_id,
            "trigger_role",
            {
                "issue_id": issue_id,
                "role_id": role_id,
                "note": note or f"接手 #{issue_id} {title}",
                "thread_id": thread_id,
            },
        )
        btn_row.append(
            {"text": f"▶️ {_HANDOFF_BUTTON_LABELS.get(role_id, role_id)}", "callback_data": f"act:{aid}"}
        )
    buttons = [btn_row] if btn_row else None
    card_html, markup = format_handoff_reminder_html_card(
        proj.project_id,
        issue_id,
        title,
        from_role=from_role,
        to_roles=to_roles,
        note=note,
        url=issue_url,
        buttons=buttons,
    )
    return dispatcher._enqueue_tg_alert(
        proj,
        card_html,
        thread_id=thread_id,
        disable_notification=True,
        target=NotificationTarget.ANNOUNCE,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=markup,
    )


def enqueue_issue_completed_card(
    dispatcher: Any,
    proj: Any,
    issue_id: int,
    title: str,
    *,
    summary: str = "",
    sub_issues: list[str] | tuple[str, ...] = (),
    url: str | None = None,
    thread_id: int | None = None,
) -> int:
    """Send a quiet completion card decoupled from release announcements."""
    issue_url = url if url is not None else f"https://github.com/{proj.repo}/issues/{issue_id}"
    card_html, markup = format_issue_completed_html_card(
        proj.project_id,
        issue_id,
        title,
        summary=summary,
        sub_issues=sub_issues,
        url=issue_url,
    )
    return dispatcher._enqueue_tg_alert(
        proj,
        card_html,
        thread_id=thread_id,
        disable_notification=True,
        target=NotificationTarget.ANNOUNCE,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=markup,
    )


async def handle_callback_query(
    dispatcher: Any, parsed: dict[str, Any], chat_projs: list[Any]
) -> dict[str, Any]:
    chat_id = int(parsed["chat_id"])
    msg_id = int(parsed["message_id"])
    callback_id = str(parsed["callback_id"])
    from_id = int(parsed["from_id"])
    data = str(parsed["data"])
    dispatcher.store.advance_tg_cursor(dispatcher.bot_id, int(parsed["update_id"]))

    union_owners = frozenset().union(*(p.owner_tg_ids for p in chat_projs))
    decision = parse_callback_action(
        from_id=from_id,
        from_is_bot=bool(parsed["from_is_bot"]),
        data=data,
        owner_tg_ids=union_owners,
    )
    if not decision["allowed"]:
        dispatcher._audit("cb_denied", chat=chat_id, user=from_id, data=data)
        await dispatcher._answer_cb_safe(callback_id, str(decision["toast"]), show_alert=True)
        err_code = decision["error_code"] or ErrorCode.ERR_AUTH_DENIED
        return error_envelope(err_code, str(decision["toast"])).to_dict()

    owned_projects = [p for p in chat_projs if from_id in p.owner_tg_ids]
    owned_project_ids = {p.project_id for p in owned_projects}
    action = str(decision["action"])
    if action == "dash:toggle_pause":
        all_paused = all(dispatcher.is_project_paused(p.project_id) for p in owned_projects)
        for p in owned_projects:
            if all_paused:
                dispatcher._paused_projects.discard(p.project_id)
            else:
                dispatcher._paused_projects.add(p.project_id)
        toast = "已恢复你名下项目派发" if all_paused else "已暂停你名下项目派发"
        await dispatcher._answer_cb_safe(callback_id, toast)
        if dispatcher.scheduler is not None:
            await dispatcher.scheduler.tick_active_dashboard(chat_id, force=True)
        return ok_envelope({"action": action, "paused": not all_paused}).to_dict()

    if action == "dash:refresh_assets":
        await dispatcher._answer_cb_safe(callback_id, "正在刷新资产看板…")
        if dispatcher.scheduler is not None:
            await dispatcher.scheduler.tick_assets_dashboard(chat_id, force=True)
        return ok_envelope({"action": action}).to_dict()

    if action == "dash:refresh_active":
        await dispatcher._answer_cb_safe(callback_id, "正在刷新活跃总览…")
        if dispatcher.scheduler is not None:
            await dispatcher.scheduler.tick_active_dashboard(chat_id, force=True)
        return ok_envelope({"action": action}).to_dict()

    action_id = str(decision["action_id"])
    consumed = dispatcher.store.consume_callback_action(
        action_id, chat_id, from_id, allowed_project_ids=owned_project_ids
    )
    if not consumed["ok"]:
        reason = str(consumed.get("reason", "invalid"))
        if reason == "auth_denied":
            dispatcher._audit("cb_denied", chat=chat_id, user=from_id, data=data, reason="project_owner_mismatch")
            await dispatcher._answer_cb_safe(callback_id, "无权操作该项目", show_alert=True)
            return error_envelope(ErrorCode.ERR_AUTH_DENIED, "not owner of target project").to_dict()
        if reason == "requester_mismatch":
            dispatcher._audit("cb_denied", chat=chat_id, user=from_id, data=data, reason="requester_mismatch")
            await dispatcher._answer_cb_safe(callback_id, "仅限原发起管理员确认", show_alert=True)
            return error_envelope(ErrorCode.ERR_AUTH_DENIED, "only original requester may confirm").to_dict()
        if reason == "expired" and consumed.get("renew_cancel"):
            proj = dispatcher.projects.get(str(consumed["project_id"]))
            if proj is not None and from_id in proj.owner_tg_ids:
                return await issue_control.handle_issue_control(
                    dispatcher, proj, msg_id, callback_id, from_id, "issue_cancel_renew", dict(consumed["payload"]),
                )
        msg_map = {
            "already_consumed": "该操作已被处理，无需重复点击",
            "expired": "该按钮已过期，请刷新看板",
        }
        toast = msg_map.get(reason, "无效或已失效的操作")
        await dispatcher._answer_cb_safe(callback_id, toast, show_alert=True)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, toast).to_dict()

    proj = dispatcher.projects.get(str(consumed["project_id"]))
    if proj is None or from_id not in proj.owner_tg_ids:
        await dispatcher._answer_cb_safe(callback_id, "无权操作该项目", show_alert=True)
        return error_envelope(ErrorCode.ERR_AUTH_DENIED, "not owner of target project").to_dict()

    act_type = str(consumed["action_type"])
    act_payload = dict(consumed["payload"])
    if act_type == "review_details":
        return await architecture_remediation.show_details(dispatcher, proj, act_payload, from_id, callback_id)
    if act_type == "release_authorize":
        return await release_authorization.authorize(dispatcher, proj, act_payload, from_id, msg_id, callback_id)
    if act_type == "pr_merge_request":
        return await handle_pr_merge_request(dispatcher, proj, chat_id, msg_id, callback_id, from_id, act_payload)
    if act_type == "pr_merge_cancel":
        return await handle_pr_merge_cancel(dispatcher, proj, chat_id, msg_id, callback_id, act_payload)
    if act_type in ("pr_approve_t4", "pr_merge_confirm", "pr_merge_execute"):
        return await handle_pr_approval_execute(
            dispatcher, proj, chat_id, msg_id, callback_id, act_type, act_payload, from_id=from_id
        )
    if act_type in {"issue_pause", "issue_resume", "issue_cancel_request", "issue_cancel_confirm",
                    "issue_retry", "issue_error_details"}:
        return await issue_control.handle_issue_control(
            dispatcher, proj, msg_id, callback_id, from_id, act_type, act_payload,
        )
    if act_type == "trigger_role":
        return await _handle_trigger_role(
            dispatcher, proj, parsed, chat_id, msg_id, callback_id, action_id, act_payload
        )
    if act_type in ("stop_task", "intake_confirm", "intake_cancel", "intake_edit", "intake_choose"):
        return await dispatcher.intake.handle_intake_callback(
            act_type, proj, parsed, chat_id, msg_id, callback_id, act_payload
        )

    await dispatcher._answer_cb_safe(callback_id, "不支持的回调动作", show_alert=True)
    return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, f"unsupported callback action {act_type}").to_dict()


async def _handle_trigger_role(
    dispatcher: Any,
    proj: Any,
    parsed: dict[str, Any],
    chat_id: int,
    msg_id: int,
    callback_id: str,
    action_id: str,
    act_payload: dict[str, Any],
) -> dict[str, Any]:
    issue_id = int(act_payload.get("issue_id", 0))
    if (dispatcher.store.has_issue_closure(proj.project_id, issue_id)
            or issue_control.blocked(dispatcher, proj, issue_id)):
        await dispatcher._answer_cb_safe(callback_id, "工单已关闭，无需启动角色。", show_alert=True)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "issue already closed").to_dict()
    role_id = str(act_payload["role_id"])
    if not proj.enables_role(role_id):
        await dispatcher._answer_cb_safe(callback_id, "当前项目已停用该角色", show_alert=True)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "role disabled for project").to_dict()
    if proj.release_flow and role_id in {"developer", "dev-feature", "dev-hotfix"}:
        role_id = "dev-hotfix"
    note = str(act_payload.get("note") or f"接手 #{issue_id}")
    reply_tid = act_payload.get("thread_id")
    idem_key = f"cb:{action_id}"
    claim = dispatcher.store.enqueue_task_and_advance_tg_cursor(
        bot_id=dispatcher.bot_id,
        update_id=int(parsed["update_id"]),
        idem_key=idem_key,
        request_hash=compute_request_hash({"action_id": action_id, "role_id": role_id}),
        task_spec={
            "project_id": proj.project_id,
            "issue_id": issue_id,
            "from_role": "owner",
            "to_role": role_id,
            "mode": "tg_handoff_button",
            "payload": {
                "text": note,
                "execution_mode": "plan" if role_id in ("product", "architect", "security", "qa") else "accept-edits",
            },
        },
    )
    if claim.get("task_id"):
        bg = asyncio.create_task(
            dispatcher.execute_task(
                proj,
                str(claim["task_id"]),
                role_id,
                issue_id,
                note,
                mode="plan" if role_id in ("product", "architect", "security", "qa") else "accept-edits",
                reply_thread_id=reply_tid,
            )
        )
        dispatcher._background_tasks.add(bg)
        bg.add_done_callback(dispatcher._background_tasks.discard)
    label = "✅ 已启动 " + ROLE_DISPLAY_NAMES.get(role_id, role_id)
    if proj.release_flow:
        issue_control.sync_controls(dispatcher, proj, issue_id, msg_id,
                                    issue_control.control_buttons(dispatcher, proj, issue_id, reply_tid), label)
    else:
        dispatcher.store.enqueue_outbox(
            "telegram", "edit_reply_markup",
            {"chat_id": chat_id, "message_id": msg_id, "reply_markup": issue_control.control_markup([], label)},
        )
    await dispatcher._answer_cb_safe(callback_id, label)
    return ok_envelope(
        {"action": "trigger_role", "project": proj.project_id, "role": role_id, "issue": issue_id}
    ).to_dict()


async def flush_upsert_pinned_dashboard(dispatcher: Any, eid: int, payload: dict[str, Any]) -> bool:
    """Process one upsert_pinned_dashboard outbox event; returns True if sent, False if skipped."""
    chat_id = int(payload["chat_id"])
    board_kind = str(payload["board_kind"])
    tid = payload.get("thread_id")
    text = str(payload["text"])
    bhash = str(payload["business_hash"])
    parse_mode = payload.get("parse_mode")
    disable_preview = bool(payload.get("disable_web_page_preview", True))
    reply_markup = payload.get("reply_markup")
    now_ts = int(payload.get("now_ts") or time.time())
    existing = dispatcher.store.get_pinned_dashboard(chat_id, board_kind)
    force_refresh = bool(payload.get("force", False))
    if existing is not None and not force_refresh and str(existing["business_hash"]) == bhash:
        dispatcher.store.mark_outbox_sent(eid)
        return False
    same_target = existing is not None and existing.get("thread_id") == tid
    msg_id: int
    recreated = False
    if same_target and existing is not None:
        try:
            res = await dispatcher.telegram.aedit_message_text(
                chat_id,
                int(existing["message_id"]),
                text,
                parse_mode=parse_mode,
                disable_web_page_preview=disable_preview,
                reply_markup=reply_markup,
            )
            msg_id = int(res.get("message_id", existing["message_id"]))
        except RuntimeError as exc:
            err_l = str(exc).lower()
            if "message to edit not found" in err_l or "message_id_invalid" in err_l:
                created = await dispatcher.telegram.asend_message(
                    chat_id,
                    text,
                    thread_id=tid,
                    disable_notification=True,
                    parse_mode=parse_mode,
                    disable_web_page_preview=disable_preview,
                    reply_markup=reply_markup,
                )
                msg_id = int(created["message_id"])
                recreated = True
            else:
                raise
    else:
        created = await dispatcher.telegram.asend_message(
            chat_id,
            text,
            thread_id=tid,
            disable_notification=True,
            parse_mode=parse_mode,
            disable_web_page_preview=disable_preview,
            reply_markup=reply_markup,
        )
        msg_id = int(created["message_id"])
        recreated = True
    if recreated:
        try:
            await dispatcher.telegram.apin_chat_message(chat_id, msg_id, disable_notification=True)
        except RuntimeError:
            pass
    dispatcher.store.upsert_pinned_dashboard(chat_id, board_kind, tid, msg_id, bhash, last_edited_at=now_ts)
    dispatcher.store.mark_outbox_sent(eid)
    return True


async def flush_upsert_status_card(dispatcher: Any, eid: int, payload: dict[str, Any]) -> bool:
    """Process one upsert_status_card outbox event; returns True if sent, False if skipped."""
    pid = str(payload["project_id"])
    issue_id = int(payload["issue_id"])
    chat_id = int(payload["chat_id"])
    tid = payload.get("thread_id")
    text = str(payload["text"])
    text_hash = str(payload["text_hash"])
    existing = dispatcher.store.get_tg_status_card(pid, issue_id)
    if existing is not None and str(existing["last_text_hash"]) == text_hash:
        dispatcher.store.mark_outbox_sent(eid)
        return False
    same_target = (
        existing is not None and int(existing["chat_id"]) == chat_id and existing.get("thread_id") == tid
    )
    if same_target and existing is not None:
        try:
            res = await dispatcher.telegram.aedit_message_text(chat_id, int(existing["message_id"]), text)
            msg_id = int(res.get("message_id", existing["message_id"]))
        except RuntimeError as exc:
            err_l = str(exc).lower()
            if "message to edit not found" in err_l or "message_id_invalid" in err_l:
                created = await dispatcher.telegram.asend_message(
                    chat_id, text, thread_id=tid, disable_notification=True
                )
                msg_id = int(created["message_id"])
            else:
                raise
    else:
        created = await dispatcher.telegram.asend_message(
            chat_id, text, thread_id=tid, disable_notification=True
        )
        msg_id = int(created["message_id"])
    dispatcher.store.upsert_tg_status_card(pid, issue_id, chat_id, tid, msg_id, text_hash)
    dispatcher.store.mark_outbox_sent(eid)
    return True


def enqueue_issue_status_card(
    dispatcher: Any,
    proj: Any,
    issue_id: int,
    *,
    title: str,
    stage: str,
    signoffs: dict[str, str],
    open_items: int = 0,
    url: str | None = None,
    thread_id: int | None = None,
) -> int:
    """Queue an idempotent P2 in-place editable Telegram status card for an issue."""
    issue_url = url if url is not None else f"https://github.com/{proj.repo}/issues/{issue_id}"
    card_text = redact_secrets(
        format_issue_status_card(proj.project_id, issue_id, title, stage, signoffs, open_items, issue_url)
    )
    text_hash = compute_card_hash(card_text)
    existing = dispatcher.store.get_tg_status_card(proj.project_id, issue_id)
    if existing is not None and str(existing["last_text_hash"]) == text_hash:
        return 0
    effective_thread = resolve_notification_thread(
        target=NotificationTarget.EXPLICIT if thread_id is not None else NotificationTarget.PROJECT,
        explicit_thread_id=thread_id,
        default_thread_id=proj.default_thread_id,
        announce_thread_id=proj.announce_thread_id,
        ops_thread_id=proj.ops_thread_id,
    )
    payload: dict[str, Any] = {
        "project_id": proj.project_id,
        "issue_id": issue_id,
        "chat_id": proj.tg_chat_id,
        "text": card_text,
        "text_hash": text_hash,
    }
    if effective_thread is not None:
        payload["thread_id"] = effective_thread
    return dispatcher.store.enqueue_outbox("telegram", "upsert_status_card", payload)
