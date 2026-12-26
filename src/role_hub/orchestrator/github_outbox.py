"""Deliver GitHub outbox writes that do not require deployment signoffs."""

from __future__ import annotations

from typing import Any


async def deliver(dispatcher: Any, action: str, payload: dict[str, Any], issue_id: int) -> None:
    if action == "create_issue":
        await dispatcher.github.acreate_issue(
            payload["repo"], payload["title"], payload["body"], payload.get("labels", ()),
        )
    elif action == "review_comment":
        proj = dispatcher.projects.get(str(payload.get("project_id")))
        if not proj or not proj.requires_arch_review or payload.get("repo") != proj.repo:
            raise RuntimeError("review comment project identity not verified")
        await dispatcher.github.acomment_pr_review_once(proj.repo, issue_id, payload["body"])
    elif action == "comment":
        await dispatcher.github.acomment_issue(payload["repo"], issue_id, payload["body"])
