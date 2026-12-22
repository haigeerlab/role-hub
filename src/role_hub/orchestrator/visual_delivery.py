"""Phase 3 visual review delivery: screenshot group + concise HTML conclusion card (1 event)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from role_hub.core.media_cards import IMAGE_EXTS, filter_image_artifacts, format_visual_review_html_card
from role_hub.core.notifications import NotificationTarget, resolve_notification_thread
from role_hub.core.parsers import redact_secrets


def _build_review_buttons(
    dispatcher: Any,
    proj: Any,
    issue_id: int,
    role_id: str,
    status: str,
    thread_id: int | None,
) -> list[list[dict[str, str]]]:
    row: list[dict[str, str]] = []
    if role_id == "designer" and status.upper() == "PASS":
        qa_aid = dispatcher.store.create_callback_action(
            proj.tg_chat_id,
            proj.project_id,
            "trigger_role",
            {"issue_id": issue_id, "role_id": "qa", "note": f"设计稿已就绪，回归 #{issue_id}", "thread_id": thread_id},
        )
        rework_aid = dispatcher.store.create_callback_action(
            proj.tg_chat_id,
            proj.project_id,
            "trigger_role",
            {"issue_id": issue_id, "role_id": "designer", "note": f"打回微调 #{issue_id}", "thread_id": thread_id},
        )
        row = [
            {"text": "✅ 签收并启动测试", "callback_data": f"act:{qa_aid}"},
            {"text": "🔁 打回微调", "callback_data": f"act:{rework_aid}"},
        ]
    elif role_id == "qa" and status.upper() != "PASS":
        fix_aid = dispatcher.store.create_callback_action(
            proj.tg_chat_id,
            proj.project_id,
            "trigger_role",
            {
                "issue_id": issue_id,
                "role_id": "developer",
                "note": f"回归未过，修复 #{issue_id}",
                "thread_id": thread_id,
            },
        )
        row = [{"text": "🔁 打回修复", "callback_data": f"act:{fix_aid}"}]
    return [row] if row else []


def enqueue_task_mirror(
    dispatcher: Any,
    proj: Any,
    issue_id: int,
    role_id: str,
    *,
    status: str,
    summary: str,
    artifacts: list[str] | tuple[str, ...],
    checklist_items: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    workdir: str | Path | None = None,
    thread_id: int | None = None,
) -> int:
    """Queue 1 outbox event for designer/qa visual reviews; keep plain text fallback otherwise."""
    if role_id in ("designer", "qa") and proj.tg_ui_mode == "html":
        image_paths = filter_image_artifacts(artifacts)
        buttons = _build_review_buttons(dispatcher, proj, issue_id, role_id, status, thread_id)
        issue_url = f"https://github.com/{proj.repo}/issues/{issue_id}" if issue_id > 0 else ""
        card_html, markup = format_visual_review_html_card(
            proj.project_id,
            issue_id,
            role_id,
            status=status,
            summary=summary,
            checklist_items=checklist_items,
            url=issue_url,
            image_count=len(image_paths),
            buttons=buttons,
        )
        effective_tid = resolve_notification_thread(
            target=NotificationTarget.EXPLICIT if thread_id is not None else NotificationTarget.ANNOUNCE,
            explicit_thread_id=thread_id,
            default_thread_id=proj.default_thread_id,
            announce_thread_id=proj.announce_thread_id,
            ops_thread_id=proj.ops_thread_id,
        )
        payload: dict[str, Any] = {
            "project_id": proj.project_id,
            "chat_id": proj.tg_chat_id,
            "thread_id": effective_tid,
            "text": redact_secrets(card_html),
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "disable_notification": True,
            "workdir": str(workdir or proj.local_path),
            "image_paths": image_paths,
        }
        if markup is not None:
            payload["reply_markup"] = markup
        return dispatcher.store.enqueue_outbox("telegram", "deliver_visual_review", payload)

    art_str = ", ".join(artifacts[:3]) if artifacts else "N/A"
    formatted = dispatcher.telegram.format_role_message(
        role_id,
        f"#{issue_id} {status}\n产物：{art_str}\n摘要：{summary}",
    )
    return dispatcher._enqueue_tg_alert(proj, formatted, thread_id=thread_id)


async def flush_deliver_visual_review(dispatcher: Any, eid: int, payload: dict[str, Any]) -> bool:
    """Send optional screenshot media group followed by the HTML conclusion card (graceful degrade)."""
    chat_id = int(payload["chat_id"])
    tid = payload.get("thread_id")
    disable_notif = bool(payload.get("disable_notification", True))
    raw_workdir = str(payload.get("workdir") or "").strip()
    raw_images = payload.get("image_paths") or []
    root: Path | None = None
    existing_images: list[Path] = []
    if raw_workdir and Path(raw_workdir).is_dir():
        root = Path(raw_workdir).resolve()
        for rel in raw_images:
            cand = (root / str(rel)).resolve()
            if cand.is_relative_to(root) and cand.is_file() and cand.suffix.lower() in IMAGE_EXTS:
                existing_images.append(cand)
    if root is not None and len(existing_images) >= 2:
        try:
            await dispatcher.telegram.asend_media_group(
                chat_id,
                existing_images[:10],
                root,
                thread_id=tid,
                disable_notification=disable_notif,
            )
        except RuntimeError as exc:
            dispatcher._audit("visual_media_group_failed", chat=chat_id, detail=redact_secrets(str(exc)))
    elif root is not None and len(existing_images) == 1:
        try:
            await dispatcher.telegram.asend_photo(
                chat_id,
                existing_images[0],
                root,
                thread_id=tid,
                disable_notification=disable_notif,
            )
        except RuntimeError as exc:
            dispatcher._audit("visual_photo_failed", chat=chat_id, detail=redact_secrets(str(exc)))

    await dispatcher.telegram.asend_message(
        chat_id,
        str(payload["text"]),
        thread_id=tid,
        disable_notification=disable_notif,
        parse_mode=payload.get("parse_mode"),
        disable_web_page_preview=bool(payload.get("disable_web_page_preview", True)),
        reply_markup=payload.get("reply_markup"),
    )
    dispatcher.store.mark_outbox_sent(eid)
    return True
