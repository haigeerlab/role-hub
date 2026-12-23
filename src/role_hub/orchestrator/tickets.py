"""Orchestration helpers for desktop ticket creation and cross-repo lookup."""

from __future__ import annotations

from typing import Any

from role_hub.adapters.git_worktree import ainspect_git_repo_identity, resolve_configured_local_path
from role_hub.adapters.github import parse_issue_number_from_url
from role_hub.core.models import (
    ErrorCode,
    IdemState,
    StageLabel,
    error_envelope,
    ok_envelope,
)
from role_hub.core.notifications import NotificationTarget, resolve_notification_thread
from role_hub.core.parsers import compute_request_hash, is_valid_project_id, redact_secrets
from role_hub.core.tickets import (
    filter_ticket_summaries,
    format_desktop_ticket_body,
    format_desktop_ticket_created_html,
    resolve_ticket_project,
    validate_desktop_ticket_input,
)


async def handle_bridge_ticket_create(dispatcher: Any, req: dict[str, Any]) -> dict[str, Any]:
    """Idempotently create a standardized GitHub Issue after enforcing repo_path ownership."""
    ticket, err = validate_desktop_ticket_input(req)
    if err is not None or ticket is None:
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, err or "invalid ticket payload").to_dict()

    requested_project: str | None = ticket["project"]
    if requested_project is not None and not is_valid_project_id(requested_project):
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "invalid project identifier").to_dict()

    identity, inspect_err = await ainspect_git_repo_identity(ticket["repo_path"], allow_tilde=False)
    if inspect_err is not None or identity is None:
        return error_envelope(
            ErrorCode.ERR_CONTRACT_INVALID, redact_secrets(inspect_err or "invalid repo_path")
        ).to_dict()

    configured_projects = [
        {
            "project_id": pid,
            "repo": str(p.repo),
            "local_path": resolve_configured_local_path(p.local_path),
        }
        for pid, p in dispatcher.projects.items()
    ]
    resolved_pid, resolve_err = resolve_ticket_project(
        main_repo_root=str(identity["main_repo_root"] or ""),
        origin_slug=identity["origin_slug"],
        configured_projects=configured_projects,
        requested_project=requested_project,
    )
    if resolve_err is not None or resolved_pid is None:
        return error_envelope(
            ErrorCode.ERR_CONTRACT_INVALID, redact_secrets(resolve_err or "repo_path ownership mismatch")
        ).to_dict()

    proj = dispatcher.projects.get(resolved_pid)
    if proj is None:
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, f"unknown project: {resolved_pid}").to_dict()

    labels: list[str] = [f"type:{ticket['type']}", StageLabel.PREP.value]
    if not proj.release_flow:
        labels.append("needs:qa")
    for extra in ticket["extra_labels"]:
        if extra not in labels and not (proj.release_flow and extra in {"needs:qa", "ui-change"}):
            labels.append(extra)

    board_name = str(getattr(proj, "project_board_name", "") or "").strip()
    target = (
        NotificationTarget.PROJECT if proj.default_thread_id is not None else NotificationTarget.ANNOUNCE
    )
    tg_thread_id = resolve_notification_thread(
        target=target,
        explicit_thread_id=None,
        default_thread_id=proj.default_thread_id,
        announce_thread_id=proj.announce_thread_id,
        ops_thread_id=proj.ops_thread_id,
    )

    if ticket["dry_run"]:
        return ok_envelope(
            {
                "dryRun": True,
                "project": proj.project_id,
                "repo": proj.repo,
                "title": ticket["title"],
                "labels": labels,
                "projectBoardName": board_name,
                "tgThreadId": tg_thread_id,
            }
        ).to_dict()

    idem_key = ticket["idempotency_key"]
    req_hash = compute_request_hash(
        {
            "action": "ticket_create",
            "project": proj.project_id,
            "repo": proj.repo,
            "title": ticket["title"],
            "type": ticket["type"],
            "summary": ticket["summary"],
            "in_scope": ticket["in_scope"],
            "out_of_scope": ticket["out_of_scope"],
            "acceptance": ticket["acceptance"],
            "related_refs": ticket["related_refs"],
            "extra_labels": ticket["extra_labels"],
        }
    )
    claim = dispatcher.store.claim_idempotency_key(idem_key, req_hash)
    if claim["action"] == "CONFLICT":
        return error_envelope(
            ErrorCode.ERR_CONTRACT_INVALID, "idempotency key reused with different payload"
        ).to_dict()
    if claim["action"] == "FAILED_TERMINAL":
        if claim.get("response"):
            return claim["response"]
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "previous ticket request failed terminally").to_dict()
    if claim["action"] == "REPLAY" and claim.get("response"):
        return claim["response"]
    if claim["action"] == "IN_FLIGHT":
        return error_envelope(ErrorCode.ERR_LOCK_BUSY, "duplicate ticket request still in flight").to_dict()

    ensure_fn = getattr(dispatcher.github, "aensure_labels", None)
    if callable(ensure_fn):
        try:
            await ensure_fn(proj.repo)
        except Exception:
            # Non-fatal: issue creation will surface any genuinely missing label error.
            pass

    body = format_desktop_ticket_body(ticket)
    try:
        issue_url = await dispatcher.github.acreate_issue(proj.repo, ticket["title"], body, labels)
    except Exception as exc:
        safe_err = redact_secrets(str(exc))[:300]
        dispatcher.store.complete_idempotency_key(idem_key, IdemState.FAILED_RETRYABLE)
        return error_envelope(
            ErrorCode.ERR_CONTRACT_INVALID, f"failed to create issue: {safe_err}", retryable=True
        ).to_dict()

    issue_num = parse_issue_number_from_url(issue_url) or 0
    project_sync = "SKIPPED"
    if board_name and issue_num > 0:
        edit_fn = getattr(dispatcher.github, "aedit_issue_relations", None)
        if callable(edit_fn):
            try:
                await edit_fn(proj.repo, issue_num, add_project=board_name)
                project_sync = "DONE"
            except Exception:
                project_sync = "SKIPPED"

    tg_notified = False
    try:
        card_html, markup = format_desktop_ticket_created_html(
            proj.project_id,
            issue_num,
            ticket["title"],
            ticket_type=ticket["type"],
            issue_url=issue_url,
            in_scope=ticket["in_scope"],
            out_of_scope=ticket["out_of_scope"],
            project_board_name=board_name,
            project_sync=project_sync,
        )
        if proj.release_flow:
            from role_hub.orchestrator.issue_control import control_buttons, control_markup
            markup = markup or {"inline_keyboard": []}
            markup["inline_keyboard"].extend(control_markup(
                control_buttons(dispatcher, proj, issue_num, tg_thread_id, start=True),
            )["inline_keyboard"])
        dispatcher.store.enqueue_outbox(
            "telegram",
            "send_message",
            {
                "chat_id": proj.tg_chat_id,
                "thread_id": tg_thread_id,
                "text": card_html,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "disable_notification": True,
                "reply_markup": markup,
            },
            notice_refs=((proj.project_id, issue_num),),
        )
        tg_notified = True
    except Exception:
        tg_notified = False

    resp = ok_envelope(
        {
            "project": proj.project_id,
            "repo": proj.repo,
            "issueNumber": issue_num,
            "issueUrl": issue_url,
            "labels": labels,
            "projectSync": project_sync,
            "tgNotified": tg_notified,
        }
    ).to_dict()
    dispatcher.store.complete_idempotency_key(idem_key, IdemState.SUCCEEDED, response=resp)
    return resp


async def handle_bridge_tickets_list(dispatcher: Any, req: dict[str, Any]) -> dict[str, Any]:
    """Read-only lookup of recent GitHub issues across one or all onboarded projects."""
    pid = req.get("project")
    if pid is not None:
        proj = dispatcher.projects.get(str(pid))
        if proj is None:
            return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, f"unknown project: {pid}").to_dict()
        targets = [proj]
    else:
        targets = list(dispatcher.projects.values())

    state = str(req.get("state") or "all").strip().lower()
    if state not in ("open", "closed", "all"):
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "state must be open, closed, or all").to_dict()

    raw_limit = req.get("limit", 15)
    if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or not (1 <= raw_limit <= 50):
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "limit must be an integer between 1 and 50").to_dict()

    query = str(req.get("query") or "")
    collected: list[dict[str, Any]] = []
    warnings: list[str] = []
    for proj in targets:
        try:
            issues = await dispatcher.github.alist_issues(proj.repo, state=state, limit=raw_limit)
            for item in issues:
                if isinstance(item, dict):
                    collected.append({"project": proj.project_id, "repo": proj.repo, **item})
        except Exception as exc:
            warnings.append(f"{proj.project_id}: {redact_secrets(str(exc))[:160]}")

    collected.sort(key=lambda x: str(x.get("createdAt") or ""), reverse=True)
    items = filter_ticket_summaries(collected, query=query, limit=raw_limit)
    return ok_envelope({"items": items, "count": len(items), "warnings": warnings}).to_dict()


async def dispatch_bridge_ticket_action(dispatcher: Any, req: dict[str, Any]) -> dict[str, Any]:
    """Single-line router for ticket_create and tickets actions from dispatcher."""
    if req.get("action") == "ticket_create":
        return await handle_bridge_ticket_create(dispatcher, req)
    return await handle_bridge_tickets_list(dispatcher, req)
