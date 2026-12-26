"""Gateway-owned delivery of a committed, authorized managed issue worktree."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

from role_hub.adapters.git_delivery_context import delivery_context
from role_hub.adapters.git_worktree import push_managed_development_head
from role_hub.core.models import ErrorCode, IdemState, TaskStatus
from role_hub.orchestrator.issue_control import blocked


async def prepare_context(dispatcher: Any, proj: Any, issue_id: int) -> None:
    del issue_id
    key = "development_git_context"
    actual = await asyncio.to_thread(delivery_context, proj.local_path)
    previous = dispatcher.store.get_poll_watermark(proj.project_id, key)
    if previous is None:
        dispatcher.store.set_poll_watermark(proj.project_id, key, {"fingerprint": actual})
    elif previous.get("fingerprint") != actual:
        raise RuntimeError("trusted project Git delivery settings have changed")


async def verify_context(dispatcher: Any, proj: Any) -> None:
    previous = dispatcher.store.get_poll_watermark(proj.project_id, "development_git_context")
    if previous is None or previous.get("fingerprint") != await asyncio.to_thread(delivery_context, proj.local_path):
        raise RuntimeError("trusted project Git delivery settings have changed or were not initialized")


async def deliver_pr(
    dispatcher: Any, proj: Any, issue_id: int, workdir: Path, head: str, stop_event: Any = None,
) -> dict[str, Any]:
    def authorized() -> bool:
        return (issue_id > 0 and proj.release_flow and not blocked(dispatcher, proj, issue_id)
                and not (stop_event is not None and stop_event.is_set())
                and bool(dispatcher.store.get_issue_creation_notice(proj.project_id, issue_id)))

    if not authorized():
        raise RuntimeError("development delivery requires an active RoleHub-created issue")
    issue = await dispatcher.github.aget_issue(proj.repo, issue_id)
    if issue.get("number") != issue_id or issue.get("state") != "OPEN" or not authorized():
        raise RuntimeError("development delivery issue is no longer open")
    await verify_context(dispatcher, proj)
    branch = f"rolehub/issue-{issue_id}"
    worktrees = dispatcher.store.list_active_worktrees(proj.project_id, issue_id)
    registered = {
        str(Path(wt["worktree_path"]).resolve()) for wt in worktrees
        if wt["branch_name"] == branch
    }
    if str(workdir.resolve()) not in registered:
        raise RuntimeError("development worktree is not registered for this issue")
    if not authorized():
        raise RuntimeError("development delivery interrupted")
    pushed = await asyncio.to_thread(
        push_managed_development_head, proj.local_path, workdir, proj.worktree_root, proj.repo,
        proj.staging_branch, branch, head,
        lambda p: p in registered,
    )
    if pushed != head or not authorized():
        raise RuntimeError("development delivery branch changed or issue no longer active")
    return await dispatcher.github.aensure_managed_pr(proj.repo, proj.staging_branch, branch, head, issue_id)


async def finish_delivery(
    dispatcher: Any, proj: Any, task_id: str, issue_id: int, workdir: Path, head: str,
    idem_key: str | None, thread_id: int | None, stop_event: Any,
) -> dict[str, Any] | None:
    try:
        pr = await deliver_pr(dispatcher, proj, issue_id, workdir, head, stop_event)
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
        pr = None
    if pr is not None:
        dispatcher.store.set_poll_watermark(proj.project_id, f"development_pr:{issue_id}", {
            # This gateway delivery path runs exclusively through AgyRunner.
            "pr": pr["number"], "head": head, "base": proj.staging_branch, "author_host": "agy",
        })
    if blocked(dispatcher, proj, issue_id) or (stop_event is not None and stop_event.is_set()):
        dispatcher.store.complete_task(task_id, TaskStatus.CANCELLED)
        if idem_key:
            dispatcher.store.complete_idempotency_key(idem_key, IdemState.FAILED_TERMINAL)
        return {"ok": False, "cancelled": True}
    if pr is None:
        dispatcher.store.complete_task(task_id, TaskStatus.BLOCKED, error_code=ErrorCode.ERR_CONTRACT_INVALID)
        if idem_key:
            dispatcher.store.complete_idempotency_key(idem_key, IdemState.FAILED_RETRYABLE)
        return {"ok": False, "error_code": ErrorCode.ERR_CONTRACT_INVALID.value}
    dispatcher._enqueue_tg_alert(
        proj, f"#{issue_id} 已提交 PR #{pr['number']}，等待 CI 和合并门禁。",
        detail_url=f"https://github.com/{proj.repo}/pull/{pr['number']}", thread_id=thread_id,
        dedupe_key=f"delivery:{proj.project_id}:{issue_id}:{pr['number']}:{head}",
    )
    return None
