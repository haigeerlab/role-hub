"""Staging deployment debounce (60s), generation preemption, and last_green_sha accounting."""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from role_hub.adapters.store import RoleHubStore
from role_hub.core.models import ResultStatus
from role_hub.core.parsers import compute_request_hash, is_valid_sha40
from role_hub.core.state_machine import should_advance_last_green_sha
from role_hub.orchestrator.dispatcher import ProjectConfig


def format_deploy_card(
    short_sha: str,
    prs: list[int],
    issues: list[int],
    labels: list[str],
    *,
    project_label: str | None = None,
) -> str:
    """Zero-token Telegram deployment broadcast card (CONTRACTS.md 2.3)."""
    pr_str = ", ".join(f"#{p}" for p in prs) if prs else "N/A"
    iss_str = ", ".join(f"#{i}" for i in issues) if issues else "N/A"
    lbl_str = ", ".join(sorted(set(labels))) if labels else "needs:qa"
    mentions = ["@qa"]
    if "needs:security" in labels:
        mentions.insert(0, "@security")
    if "ui-change" in labels:
        mentions.insert(0, "@designer")
    header = (
        f"🚀 [{project_label}] 测试环境已就绪（{short_sha}）"
        if project_label
        else f"🚀 测试环境已就绪（{short_sha}）"
    )
    return (
        f"{header}\n"
        f"本次合入：PR {pr_str} → 关联工单：{iss_str}\n"
        f"命中标签：{lbl_str}\n"
        f"建议走查：{' '.join(mentions)}（回复后开工，未 @ 不消耗 Token）"
    )


class RegressionCoordinator:
    """Coordinates deploy batch idempotency, debounce preemption, and batch verdicts."""

    def __init__(
        self,
        store: RoleHubStore,
        *,
        debounce_sec: float = 60.0,
        on_start_batch: Callable[[ProjectConfig, str, int, list[int]], Any] | None = None,
        on_cancel_generation: Callable[[str, int], None] | None = None,
    ) -> None:
        self._store = store
        self._debounce_sec = debounce_sec
        self._on_start_batch = on_start_batch
        self._on_cancel_generation = on_cancel_generation
        self._pending_timers: dict[str, asyncio.Task[None]] = {}
        self._batch_verdicts: dict[tuple[str, int], dict[int, ResultStatus]] = {}

    async def register_deploy_event(
        self,
        proj: ProjectConfig,
        deploy_sha: str,
        issue_ids: list[int],
        *,
        prs: list[int] | None = None,
        labels: list[str] | None = None,
    ) -> dict[str, Any]:
        """Claim batch-level idempotency (hash covers repo + deploy_sha only) and schedule debounce."""
        if not is_valid_sha40(deploy_sha):
            raise ValueError("deploy_sha must be an immutable 40-char lowercase hex SHA")

        deploy_key = f"deploy:{proj.repo}:{deploy_sha}"
        req_hash = compute_request_hash({"repo": proj.repo, "deploy_sha": deploy_sha})
        self._store.claim_idempotency_key(deploy_key, req_hash)

        existing = self._store.get_deploy_batch(deploy_key)
        if existing is not None:
            gen = int(existing["generation"])
            merged = self._store.upsert_deploy_batch(
                deploy_key=deploy_key,
                project_id=proj.project_id,
                deploy_sha=deploy_sha,
                generation=gen,
                issue_ids=issue_ids,
                status=str(existing["status"]),
            )
            return {"deploy_key": deploy_key, "generation": gen, "issue_ids": merged, "deduped": True}

        gen = self._store.bump_project_generation(proj.project_id, deploy_sha)
        self._store.supersede_older_batches(proj.project_id, gen)
        if self._on_cancel_generation is not None:
            self._on_cancel_generation(proj.project_id, gen - 1)

        # Carry over previous valid PASS verdicts into the new generation.
        inherited = dict(self._batch_verdicts.get((proj.project_id, gen - 1), {}))
        self._batch_verdicts[(proj.project_id, gen)] = {
            iid: status for iid, status in inherited.items() if status == ResultStatus.PASS
        }

        merged = self._store.upsert_deploy_batch(
            deploy_key=deploy_key,
            project_id=proj.project_id,
            deploy_sha=deploy_sha,
            generation=gen,
            issue_ids=issue_ids,
            status="PENDING",
        )

        # Cancel any prior debounce timer for this project (latest SHA wins).
        prev_timer = self._pending_timers.get(proj.project_id)
        if prev_timer is not None and not prev_timer.done():
            prev_timer.cancel()

        card = format_deploy_card(
            deploy_sha[:7],
            prs or [],
            merged,
            labels or ["needs:qa"],
            project_label=proj.project_id if proj.default_thread_id is not None else None,
        )

        async def _fire() -> None:
            await asyncio.sleep(self._debounce_sec)
            cursor = self._store.get_project_cursor(proj.project_id)
            if int(cursor["current_generation"]) != gen:
                return
            outbox_payload: dict[str, Any] = {
                "project_id": proj.project_id,
                "chat_id": proj.tg_chat_id,
                "text": card,
                "disable_notification": True,
            }
            if proj.default_thread_id is not None:
                outbox_payload["thread_id"] = proj.default_thread_id
            self._store.enqueue_outbox("telegram", "send_message", outbox_payload)
            if self._on_start_batch is not None:
                res = self._on_start_batch(proj, deploy_sha, gen, merged)
                if asyncio.iscoroutine(res):
                    await res

        self._pending_timers[proj.project_id] = asyncio.create_task(_fire())
        return {"deploy_key": deploy_key, "generation": gen, "issue_ids": merged, "deduped": False}

    def record_issue_verdict(
        self,
        proj: ProjectConfig,
        deploy_sha: str,
        generation: int,
        issue_id: int,
        verdict: ResultStatus,
    ) -> dict[str, Any]:
        """Record verdict only if generation matches current; advance last_green_sha only when whole batch passes."""
        cursor = self._store.get_project_cursor(proj.project_id)
        if generation != int(cursor["current_generation"]):
            return {"accepted": False, "reason": "stale_generation", "advanced": False}

        deploy_key = f"deploy:{proj.repo}:{deploy_sha}"
        batch = self._store.get_deploy_batch(deploy_key)
        if batch is None:
            return {"accepted": False, "reason": "unknown_batch", "advanced": False}

        verdicts = self._batch_verdicts.setdefault((proj.project_id, generation), {})
        verdicts[issue_id] = verdict

        can_advance = should_advance_last_green_sha(
            batch["issue_ids"],
            verdicts,
            current_generation=int(cursor["current_generation"]),
            batch_generation=generation,
        )
        advanced = False
        if can_advance:
            advanced = self._store.advance_last_green_sha(proj.project_id, deploy_sha, generation)
        return {"accepted": True, "reason": "ok", "advanced": advanced}
