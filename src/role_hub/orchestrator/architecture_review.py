"""Bind architect review evidence to the live PR base and head before exposing approval actions."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from role_hub.adapters.architecture_review import review_pr
from role_hub.core.notifications import NotificationTarget
from role_hub.core.parsers import is_valid_sha40
from role_hub.orchestrator import architecture_remediation


def approval_review_passed(dispatcher: Any, proj: Any, raw: dict[str, Any]) -> bool:
    if not proj.release_flow:
        return True
    evidence = dispatcher.store.get_poll_watermark(proj.project_id, f"pr_arch_review:{raw.get('number')}") or {}
    return (raw.get("isCrossRepository") is False and evidence.get("state") == "passed"
            and evidence.get("base") == raw.get("baseRefOid")
            and evidence.get("head") == raw.get("headRefOid") and evidence.get("branch") == raw.get("baseRefName"))


async def _review(dispatcher: Any, proj: Any, raw: dict[str, Any], key: str) -> None:
    number = int(raw["number"])
    base = str(raw.get("baseRefOid") or "")
    head = str(raw.get("headRefOid") or "")
    branch = str(raw.get("baseRefName") or "")
    try:
        async with dispatcher._architecture_review_lock:
            result = await asyncio.to_thread(review_pr, proj.local_path, proj.repo, base, head)
        previous = dispatcher.store.get_poll_watermark(proj.project_id, key) or {}
        same_target = previous.get("base") == base and previous.get("head") == head
        attempts = int(previous.get("attempts", 0)) if same_target else 0
        evidence = {**result, "base": base, "head": head, "branch": branch,
                    "attempts": attempts + 1, "reviewed_at": int(time.time())}
        dispatcher.store.set_poll_watermark(proj.project_id, key, evidence)
        if result["state"] == "passed":
            dispatcher.store.set_poll_watermark(proj.project_id, f"pr_arch_remediation:{number}", {})
            text = f"✅ PR #{number} 架构师 / AGY 审查通过（{result['reviewed']} 个文件），等待门禁处理。"
        elif result["state"] == "blocked":
            sent = await architecture_remediation.schedule_remediation(dispatcher, proj, raw, evidence)
            if not sent:
                issue = architecture_remediation.managed_issue(dispatcher, proj, raw)
                dispatcher._enqueue_tg_alert(
                    proj, f"⚠️ PR #{number} 架构师 / AGY 发现 {result['blocking']} 项阻断，等待整改。",
                    target=NotificationTarget.ANNOUNCE,
                    reply_markup=architecture_remediation.review_buttons(dispatcher, proj, raw, issue),
                )
            return
        else:
            text = f"⚠️ PR #{number} 架构师 / AGY 审查未完成，暂不提供审批按钮。"
        dispatcher._enqueue_tg_alert(proj, text, disable_notification=True, target=NotificationTarget.ANNOUNCE)
    finally:
        dispatcher._architecture_review_inflight.discard((proj.project_id, number))


def request_review(dispatcher: Any, proj: Any, raw: dict[str, Any]) -> None:
    number = int(raw["number"])
    base = str(raw.get("baseRefOid") or "")
    head = str(raw.get("headRefOid") or "")
    branch = str(raw.get("baseRefName") or "")
    if raw.get("isCrossRepository") is not False or not is_valid_sha40(base) or not is_valid_sha40(head):
        return
    key = f"pr_arch_review:{number}"
    prior = dispatcher.store.get_poll_watermark(proj.project_id, key) or {}
    if prior.get("base") == base and prior.get("head") == head and prior.get("branch") == branch:
        if prior.get("state") in {"passed", "blocked"}:
            return
        if (prior.get("state") == "failed" and (int(prior.get("attempts", 0)) >= 2
                or time.time() - int(prior.get("reviewed_at", 0)) < 300)):
            return
    ident = (proj.project_id, number)
    if ident in dispatcher._architecture_review_inflight:
        return
    dispatcher._architecture_review_inflight.add(ident)
    task = asyncio.create_task(_review(dispatcher, proj, dict(raw), key))
    dispatcher._background_tasks.add(task)
    task.add_done_callback(dispatcher._background_tasks.discard)
