"""Telegram message delivery with issue-card state reconciliation."""

from __future__ import annotations

from typing import Any

from role_hub.core.models import CloseReason
from role_hub.orchestrator import issue_control


async def flush_message(dispatcher: Any, eid: int, payload: dict[str, Any]) -> None:
    refs = dispatcher.store.issue_card_refs(payload)
    card_proj = dispatcher.projects.get(refs[0][0]) if len(refs) == 1 else None
    if card_proj and (not card_proj.release_flow or card_proj.tg_chat_id != payload["chat_id"]):
        card_proj = None
    card_issue = refs[0][1] if card_proj else 0
    card_state = issue_control.card_state(dispatcher, card_proj.project_id, card_issue) if card_proj else {}
    fixed = dispatcher.store.issue_card_links(payload) if card_proj else []
    creation = payload.get("creation_mother")
    closing = (card_proj.project_id, card_issue) if card_proj else creation
    reason = dispatcher.store.get_issue_close_reason(str(closing[0]), int(closing[1])) if closing else None
    if reason is not None:
        label = (issue_control.closed_label(reason) if card_proj else
                 "已取消" if reason == CloseReason.CANCELLED.value else "已关闭")
        rows = issue_control.control_markup([], label)["inline_keyboard"]
        payload["reply_markup"] = {"inline_keyboard": rows + fixed}
    elif card_proj and card_state:
        rows = card_state["rows"]
        status_row = rows[0] if rows and rows[0][0].get("callback_data") == "done" else []
        active = issue_control.control_state(dispatcher, card_proj, card_issue)["state"] == "active"
        if status_row and active and payload.get("enqueued_card_revision") == card_state["revision"]:
            # A fresh handoff keeps its original role actions; the callbacks enforce current authorization.
            original = payload["reply_markup"]["inline_keyboard"]
            payload["reply_markup"] = {"inline_keyboard": [status_row, *original]}
        elif status_row:
            # Build fresh controls for this late card without rebroadcasting to all existing cards.
            label = status_row[0]["text"]
            buttons = issue_control.control_buttons(dispatcher, card_proj, card_issue, payload.get("thread_id"),
                                                   start=label == "▶️ 已恢复")
            current = issue_control.control_markup(buttons, label)["inline_keyboard"]
            payload["reply_markup"] = {"inline_keyboard": current + fixed}
        else:
            payload["reply_markup"] = {"inline_keyboard": rows + fixed}
    posted = await dispatcher.telegram.asend_message(
        int(payload["chat_id"]),
        str(payload["text"]),
        thread_id=payload.get("thread_id"),
        disable_notification=bool(payload.get("disable_notification", False)),
        parse_mode=payload.get("parse_mode"),
        disable_web_page_preview=bool(payload.get("disable_web_page_preview", False)),
        reply_markup=payload.get("reply_markup"),
    )
    message_id = posted.get("message_id") if isinstance(posted, dict) else None
    dispatcher.store.mark_outbox_sent(eid, message_id=message_id)
    if card_proj and message_id:
        latest = issue_control.card_state(dispatcher, card_proj.project_id, card_issue)
        if latest and latest != card_state:
            issue_control.queue_card_edit(dispatcher, card_proj, card_issue, message_id, latest, fixed)
