"""Three zero-token periodic background coroutines (health <=60s, deploy poll, daily patrol)."""

from __future__ import annotations

import datetime
from typing import Any

from role_hub.orchestrator.dispatcher import ProjectConfig, RoleHubDispatcher
from role_hub.orchestrator.regression import RegressionCoordinator


def format_daily_patrol_card(
    *,
    design_pending: list[int],
    qa_pending: list[int],
    changes_requested: list[int],
    owner_pending: list[int],
    security_pending: list[int] | None = None,
) -> str:
    def _fmt(ids: list[int]) -> str:
        return ", ".join(f"#{i}" for i in ids) if ids else "无"

    return (
        "📋 每日工单巡检（0 Token）\n"
        f"待设计走查：{_fmt(design_pending)}\n"
        f"待安全审计：{_fmt(security_pending or [])}\n"
        f"待测试回归：{_fmt(qa_pending)}\n"
        f"待修复打回：{_fmt(changes_requested)}\n"
        f"待你拍板 / 熔断：{_fmt(owner_pending)}"
    )


class RoleHubScheduler:
    """Runs single-tick deterministic maintenance checks (easily driven by tests)."""

    def __init__(
        self,
        dispatcher: RoleHubDispatcher,
        regression: RegressionCoordinator,
    ) -> None:
        self._dispatcher = dispatcher
        self._regression = regression

    async def tick_health_probe(self) -> dict[str, Any]:
        """0-token agy health probe; alerts TG on offline/quota issues."""
        health = await self._dispatcher.agy_runner.acheck_health()
        self._dispatcher.last_agy_health = health
        if not health.get("ok"):
            code = health.get("error_code", "ERR_AGY_OFFLINE")
            for proj in self._dispatcher.projects.values():
                payload: dict[str, Any] = {
                    "project_id": proj.project_id,
                    "chat_id": proj.tg_chat_id,
                    "text": f"{code}: agy 探活失败，请检查本机进程或执行 /retry、/fallback。",
                }
                if proj.default_thread_id is not None:
                    payload["thread_id"] = proj.default_thread_id
                self._dispatcher.store.enqueue_outbox("telegram", "send_message", payload)
        return health

    async def tick_deploy_poll(self, proj: ProjectConfig) -> dict[str, Any] | None:
        """Poll GitHub Actions deploy workflow for a new immutable headSha."""
        runs = await self._dispatcher.github.alist_deploy_runs(proj.repo, proj.deploy_workflow, limit=5)
        for run in runs:
            if run.get("status") == "completed" and run.get("conclusion") == "success":
                sha = str(run.get("headSha", ""))
                cursor = self._dispatcher.store.get_project_cursor(proj.project_id)
                if sha and sha != cursor.get("last_deploy_sha"):
                    return await self._regression.register_deploy_event(proj, sha, [])
        return None

    async def tick_daily_patrol(self, proj: ProjectConfig, *, today_str: str | None = None) -> bool:
        """Emit one 0-token daily patrol card per project per calendar date."""
        today = today_str or datetime.date.today().isoformat()
        cursor = self._dispatcher.store.get_project_cursor(proj.project_id)
        if cursor.get("last_patrol_date") == today:
            return False
        issues = await self._dispatcher.github.alist_issues(proj.repo, state="open")
        design_pending: list[int] = []
        security_pending: list[int] = []
        qa_pending: list[int] = []
        changes_req: list[int] = []
        owner_pending: list[int] = []
        for iss in issues:
            num = int(iss["number"])
            labels = {str(lbl["name"]) if isinstance(lbl, dict) else str(lbl) for lbl in iss.get("labels", [])}
            if "stage:changes-requested" in labels:
                changes_req.append(num)
            if "stage:in-staging" in labels:
                if "ui-change" in labels and "signoff:design" not in labels:
                    design_pending.append(num)
                if "needs:security" in labels and "signoff:security" not in labels:
                    security_pending.append(num)
                if "needs:qa" in labels and "signoff:qa" not in labels:
                    qa_pending.append(num)
            if "priority:p0" in labels:
                owner_pending.append(num)
        card = format_daily_patrol_card(
            design_pending=design_pending,
            security_pending=security_pending,
            qa_pending=qa_pending,
            changes_requested=changes_req,
            owner_pending=owner_pending,
        )
        patrol_payload: dict[str, Any] = {
            "project_id": proj.project_id,
            "chat_id": proj.tg_chat_id,
            "text": card,
        }
        if proj.default_thread_id is not None:
            patrol_payload["thread_id"] = proj.default_thread_id
        self._dispatcher.store.enqueue_outbox("telegram", "send_message", patrol_payload)
        self._dispatcher.store.set_last_patrol_date(proj.project_id, today)
        return True
