"""Idempotent cross-repo GitHub Issue creation & Topic lifecycle helpers for Phase 2 intake."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from role_hub.adapters.github import parse_issue_number_from_url
from role_hub.core.intake import (
    build_mother_issue_body,
    build_sub_issue_body,
    format_intake_topic_title,
    format_mother_created_html_card,
    should_open_topic_for_kind,
)
from role_hub.core.models import ALL_TYPE_LABELS, ErrorCode, StageLabel, TypeLabel, error_envelope, ok_envelope
from role_hub.core.notifications import NotificationTarget
from role_hub.core.parsers import redact_secrets

_HANDOFF_BTN: dict[str, str] = {
    "product": "启动产品评审",
    "designer": "启动设计",
    "architect": "启动架构",
    "security": "启动安全审计",
    "qa": "启动测试",
    "developer": "启动开发",
    "dev-hotfix": "热修开发",
    "dev-feature": "启动开发",
}


def resolve_intake_schema_path(role_schema_path: Path) -> Path:
    """Prefer sibling intake_analysis.schema.json when present, otherwise fall back."""
    candidate = role_schema_path.parent / "intake_analysis.schema.json"
    return candidate if candidate.is_file() else role_schema_path


def _mark_partial_retry(d: Any, chat_id: int, msg_id: int, project_id: str, req_key: str) -> None:
    retry_aid = d.store.create_callback_action(chat_id, project_id, "intake_confirm", {"req_key": req_key})
    cancel_aid = d.store.create_callback_action(chat_id, project_id, "intake_cancel", {"req_key": req_key})
    markup = {
        "inline_keyboard": [
            [
                {"text": "🔁 重试续建", "callback_data": f"act:{retry_aid}"},
                {"text": "🗑 取消", "callback_data": f"act:{cancel_aid}"},
            ]
        ]
    }
    d.store.enqueue_outbox(
        "telegram",
        "edit_reply_markup",
        {"chat_id": chat_id, "message_id": msg_id, "reply_markup": markup},
    )


async def confirm_and_create_issues(
    d: Any,
    req_key: str,
    *,
    chat_id: int,
    msg_id: int,
    callback_id: str,
    from_id: int,
) -> dict[str, Any]:
    """Idempotently create mother/sub issues with owner checks, atomic claim, and Topic recovery."""
    draft = d.store.get_intake_draft(req_key)
    if draft is None or not draft.get("plan") or int(draft["chat_id"]) != chat_id:
        await d._answer_cb_safe(callback_id, "草稿不存在或已失效", show_alert=True)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "intake draft not found").to_dict()
    plan = dict(draft["plan"])
    involved_pids = {str(plan["main_project"]), *(str(s["project_id"]) for s in plan.get("sub_tasks", []))}
    for pid in sorted(involved_pids):
        pobj = d.projects.get(pid)
        if pobj is None or from_id not in pobj.owner_tg_ids:
            d._audit("cb_denied", chat=chat_id, user=from_id, reason=f"intake_sub_owner_mismatch:{pid}")
            await d._answer_cb_safe(callback_id, f"无权操作目标仓 {pid}", show_alert=True)
            return error_envelope(ErrorCode.ERR_AUTH_DENIED, f"not owner of project {pid}").to_dict()
    cur_status = str(draft.get("status"))
    if cur_status == "CREATED":
        await d._answer_cb_safe(callback_id, "该需求已完成建单，无需重复操作")
        state = dict(draft.get("created_state") or {})
        return ok_envelope({"action": "already_created", "motherUrl": state.get("mother_url")}).to_dict()
    if cur_status == "CANCELLED":
        await d._answer_cb_safe(callback_id, "该草稿已取消", show_alert=True)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "intake draft cancelled").to_dict()
    if not d.store.claim_intake_draft_for_creation(req_key):
        await d._answer_cb_safe(callback_id, "正在建单或状态已变更，请勿重复点击", show_alert=True)
        return error_envelope(ErrorCode.ERR_LOCK_BUSY, "intake draft already creating").to_dict()

    state = dict(draft.get("created_state") or {})
    state.setdefault("sub_urls", {})
    state.setdefault("sub_numbers", {})
    main_proj = d.projects[plan["main_project"]]
    if main_proj.release_flow:
        plan["first_handoff_roles"] = [r for r in plan.get("first_handoff_roles", []) if main_proj.enables_role(r)]
        if not plan["first_handoff_roles"]:
            plan["first_handoff_roles"] = ["developer"]
    tid = draft.get("thread_id")
    sub_by_key = {s["key"]: s for s in plan.get("sub_tasks", [])}
    sub_refs_for_body: list[tuple[str, str, list[str]]] = []
    sub_lines_card: list[str] = []
    project_sync = str(state.get("project_sync") or "SKIPPED")
    board_name = main_proj.project_board_name.strip()
    target_tid = state.get("topic_thread_id") or tid

    try:
        if not state.get("mother_url"):
            body = build_mother_issue_body(plan)
            labels = [TypeLabel.FEATURE.value, StageLabel.PREP.value]
            if not main_proj.release_flow:
                labels.append("needs:qa")
            m_url = await d.github.acreate_issue(main_proj.repo, plan["title"], body, labels)
            state["mother_url"] = m_url
            state["mother_number"] = parse_issue_number_from_url(m_url) or 0
            d.store.update_intake_draft_state(req_key, status="CREATING", created_state=state)
        mother_url = str(state["mother_url"])
        mother_num = int(state.get("mother_number") or 0)
        mother_ref = f"{main_proj.project_id}#{mother_num}" if mother_num else mother_url

        for skey in plan.get("ordered_sub_keys", []):
            st = sub_by_key[skey]
            sp = d.projects[st["project_id"]]
            dep_urls = [str(state["sub_urls"][dk]) for dk in st.get("blocked_by_keys", []) if dk in state["sub_urls"]]
            dep_refs = [
                f"{sub_by_key[dk]['project_id']}#{state['sub_numbers'][dk]}"
                for dk in st.get("blocked_by_keys", [])
                if dk in state["sub_numbers"]
            ]
            if not state["sub_urls"].get(skey):
                sbody = build_sub_issue_body(plan, st, mother_ref, dep_refs)
                labels = [label for label in st.get("labels", ()) if not label.startswith("stage:")]
                if not any(label in ALL_TYPE_LABELS for label in labels):
                    labels.insert(0, TypeLabel.FEATURE.value)
                if sp.release_flow:
                    labels = [label for label in labels if label not in {"needs:qa", "ui-change"}]
                elif "needs:qa" not in labels:
                    labels.append("needs:qa")
                labels.append(StageLabel.PREP.value)
                s_url = await d.github.acreate_issue(
                    sp.repo, st["title"], sbody, labels, parent=mother_url, blocked_by=dep_urls
                )
                state["sub_urls"][skey] = s_url
                state["sub_numbers"][skey] = parse_issue_number_from_url(s_url) or 0
                d.store.update_intake_draft_state(req_key, status="CREATING", created_state=state)
            sref = (
                f"{sp.project_id}#{state['sub_numbers'][skey]}"
                if state["sub_numbers"].get(skey)
                else state["sub_urls"][skey]
            )
            sub_refs_for_body.append((sref, st["title"], dep_refs))
            dep_txt = f"（blocked-by {', '.join(dep_refs)}）" if dep_refs else ""
            sub_lines_card.append(f"{sref} {st['title']}{dep_txt}")

        if sub_refs_for_body and mother_num:
            try:
                await d.github.aedit_issue_relations(
                    main_proj.repo, mother_num, body=build_mother_issue_body(plan, sub_refs_for_body)
                )
            except RuntimeError:
                pass

        if board_name and mother_num and project_sync != "DONE":
            try:
                await d.github.aedit_issue_relations(main_proj.repo, mother_num, add_project=board_name)
                for skey, snum in state["sub_numbers"].items():
                    if snum:
                        sp = d.projects[sub_by_key[skey]["project_id"]]
                        await d.github.aedit_issue_relations(sp.repo, int(snum), add_project=board_name)
                project_sync = "DONE"
            except RuntimeError:
                project_sync = "SKIPPED"
        state["project_sync"] = project_sync

        if (
            should_open_topic_for_kind(plan["kind"])
            and main_proj.enable_auto_topics
            and not state.get("topic_thread_id")
        ):
            topic_title = format_intake_topic_title(
                main_proj.project_id, mother_num, plan["title"], is_cross_repo=(plan["kind"] == "cross_repo")
            )
            topic = await d.telegram.acreate_forum_topic(chat_id, topic_title)
            new_tid = int(topic.get("message_thread_id") or 0)
            if new_tid > 0:
                target_tid = new_tid
                state["topic_thread_id"] = new_tid
                d.store.upsert_issue_topic(
                    main_proj.project_id,
                    mother_num,
                    chat_id,
                    new_tid,
                    topic_title,
                    is_cross_repo=(plan["kind"] == "cross_repo"),
                    rename_count=1,
                    status="OPEN",
                )
                d.store.upsert_topic_binding(chat_id, new_tid, main_proj.project_id, "dev-feature")
    except RuntimeError as exc:
        d.store.update_intake_draft_state(req_key, status="PARTIAL", created_state=state)
        _mark_partial_retry(d, chat_id, msg_id, main_proj.project_id, req_key)
        err = redact_secrets(str(exc))
        await d._answer_cb_safe(callback_id, f"部分步骤失败，可重试续建：{err[:100]}", show_alert=True)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, err).to_dict()

    btn_row = []
    for rid in (plan.get("first_handoff_roles") or [])[:2]:
        aid = d.store.create_callback_action(
            chat_id,
            main_proj.project_id,
            "trigger_role",
            {
                "issue_id": mother_num,
                "role_id": rid,
                "note": f"接手 #{mother_num} {plan['title']}",
                "thread_id": target_tid,
            },
        )
        btn_row.append({"text": f"▶️ {_HANDOFF_BTN.get(rid, rid)}", "callback_data": f"act:{aid}"})
    if main_proj.release_flow:
        from role_hub.orchestrator import issue_control
        btn_row.extend(issue_control.control_buttons(d, main_proj, mother_num, target_tid))
    card_html, markup = format_mother_created_html_card(
        main_proj.project_id,
        mother_num,
        plan["title"],
        mother_url=mother_url,
        sub_lines=sub_lines_card,
        handoff_roles=plan.get("first_handoff_roles") or [],
        project_name=board_name,
        project_sync=project_sync,
        buttons=issue_control.control_markup(btn_row)["inline_keyboard"] if main_proj.release_flow else
                ([btn_row] if btn_row else None),
    )
    d._enqueue_tg_alert(
        main_proj,
        card_html,
        thread_id=target_tid,
        disable_notification=True,
        target=NotificationTarget.ANNOUNCE,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=markup,
        notice_refs=((main_proj.project_id, mother_num),) + tuple(
            (sub_by_key[key]["project_id"], int(number))
            for key, number in state["sub_numbers"].items() if number
        ),
        creation_mother=(main_proj.project_id, mother_num),
    )
    d.store.enqueue_outbox(
        "telegram",
        "edit_reply_markup",
        {
            "chat_id": chat_id,
            "message_id": msg_id,
            "reply_markup": {"inline_keyboard": [[{"text": "✅ 已建单", "callback_data": "done"}]]},
        },
    )
    d.store.update_intake_draft_state(req_key, status="CREATED", created_state=state)
    if d.scheduler is not None:
        await d.scheduler.tick_active_dashboard(chat_id, force=True)
    await d._answer_cb_safe(callback_id, f"已创建 {mother_ref}")
    return ok_envelope(
        {
            "action": "intake_created",
            "motherUrl": mother_url,
            "projectSync": project_sync,
            "topicThreadId": state.get("topic_thread_id"),
        }
    ).to_dict()


async def close_issue_topic_if_any(d: Any, project_id: str, issue_id: int) -> bool:
    """Rename an open issue Topic to ✅ and close it (strictly <= 2 renames lifetime)."""
    row = d.store.get_issue_topic(project_id, issue_id)
    if row is None or str(row["status"]) != "OPEN":
        return False
    chat_id = int(row["chat_id"])
    thread_id = int(row["thread_id"])
    raw_title = str(row["title"])
    parts = raw_title.split(" ", 2)
    short_title = parts[2] if len(parts) >= 3 else raw_title
    closed_title = format_intake_topic_title(
        project_id, issue_id, short_title, is_cross_repo=bool(row["is_cross_repo"]), closed=True
    )
    if int(row["rename_count"]) < 2:
        try:
            await d.telegram.aedit_forum_topic(chat_id, thread_id, closed_title)
            d.store.mark_issue_topic_renamed(project_id, issue_id, closed_title)
        except RuntimeError as exc:
            if "not modified" in str(exc).lower():
                d.store.mark_issue_topic_renamed(project_id, issue_id, closed_title)
            else:
                d._audit("topic_rename_failed", project=project_id, issue=issue_id, detail=redact_secrets(str(exc)))
                return False
    try:
        await d.telegram.aclose_forum_topic(chat_id, thread_id)
    except RuntimeError as exc:
        if "already closed" not in str(exc).lower() and "topic_closed" not in str(exc).lower():
            d._audit("topic_close_failed", project=project_id, issue=issue_id, detail=redact_secrets(str(exc)))
            return False
    d.store.mark_issue_topic_closed(project_id, issue_id)
    return True
