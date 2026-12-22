"""Gateway-owned delivery of a committed, authorized managed issue worktree."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from role_hub.adapters.git_worktree import push_managed_development_head
from role_hub.orchestrator.issue_control import blocked


async def deliver_pr(dispatcher: Any, proj: Any, issue_id: int, workdir: Path, head: str) -> dict[str, Any]:
    def authorized() -> bool:
        return (issue_id > 0 and proj.release_flow and not blocked(dispatcher, proj, issue_id)
                and bool(dispatcher.store.get_issue_creation_notice(proj.project_id, issue_id)))

    if not authorized():
        raise RuntimeError("development delivery requires an active RoleHub-created issue")
    issue = await dispatcher.github.aget_issue(proj.repo, issue_id)
    if issue.get("number") != issue_id or issue.get("state") != "OPEN" or not authorized():
        raise RuntimeError("development delivery issue is no longer open")
    branch = f"rolehub/issue-{issue_id}"
    pushed = await asyncio.to_thread(
        push_managed_development_head, proj.local_path, workdir, proj.worktree_root, proj.repo,
        proj.staging_branch, branch, head,
        lambda p: dispatcher.store.is_worktree_registered(proj.project_id, p),
    )
    if pushed != head or not authorized():
        raise RuntimeError("development delivery branch changed or issue no longer active")
    return await dispatcher.github.aensure_managed_pr(proj.repo, proj.staging_branch, branch, head, issue_id)
