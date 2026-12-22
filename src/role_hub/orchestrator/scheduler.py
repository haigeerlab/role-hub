"""Zero-token periodic background coroutines (health, deploy, release, issue, T4, patrol)."""

from __future__ import annotations

import datetime
import time
from typing import Any

from role_hub.core.notifications import (
    NotificationTarget,
    derive_next_handoff_roles,
    extract_issue_numbers_from_text,
    format_new_issue_card,
    format_new_issue_html_card,
    format_new_issues_batch_card,
    format_pr_approval_card,
    format_pr_approval_html_card,
    format_release_card,
    format_release_html_card,
    resolve_notification_thread,
    should_emit_health_alert,
)
from role_hub.core.parsers import format_t4_approval_command
from role_hub.core.pr_approvals import (
    MERGE_ACTION_METHODS,
    ApprovalActionKind,
    PrSnapshot,
    evaluate_pr_approvals,
    filter_notified_watermark,
    update_ready_since_map,
)
from role_hub.orchestrator import dashboards
from role_hub.orchestrator.dispatcher import ProjectConfig, RoleHubDispatcher
from role_hub.orchestrator.regression import RegressionCoordinator


def format_daily_patrol_card(
    *,
    design_pending: list[int],
    qa_pending: list[int],
    changes_requested: list[int],
    owner_pending: list[int],
    security_pending: list[int] | None = None,
    project_id: str | None = None,
) -> str:
    def _fmt(ids: list[int]) -> str:
        return ", ".join(f"#{i}" for i in ids) if ids else "无"

    header = f"📋【{project_id} · 每日工单巡检（0 Token）】" if project_id else "📋 每日工单巡检（0 Token）"
    return (
        f"{header}\n"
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
        self._dispatcher.scheduler = self

    async def tick_health_probe(
        self,
        *,
        now_ts: int | None = None,
        cooldown_sec: int = 1800,
    ) -> dict[str, Any]:
        """0-token agy health probe with per-chat deduplication and cooldown."""
        ts = int(time.time()) if now_ts is None else now_ts
        health = await self._dispatcher.agy_runner.acheck_health()
        self._dispatcher.last_agy_health = health
        current_ok = bool(health.get("ok"))
        current_code = None if current_ok else str(health.get("error_code") or "ERR_AGY_OFFLINE")

        # Group projects by Telegram chat_id so shared supergroups receive at most one alert.
        chats: dict[int, list[ProjectConfig]] = {}
        for proj in self._dispatcher.projects.values():
            chats.setdefault(proj.tg_chat_id, []).append(proj)

        for chat_id, group in chats.items():
            wm_key = f"__chat__:{chat_id}"
            prev = self._dispatcher.store.get_poll_watermark(wm_key, "health") or {
                "ok": True,
                "error_code": None,
                "last_alert_ts": 0,
            }
            emit, kind = should_emit_health_alert(
                prev_ok=bool(prev.get("ok", True)),
                current_ok=current_ok,
                prev_error_code=prev.get("error_code"),
                current_error_code=current_code,
                last_alert_ts=int(prev.get("last_alert_ts", 0)),
                now_ts=ts,
                cooldown_sec=cooldown_sec,
            )
            last_alert_ts = int(prev.get("last_alert_ts", 0))
            if emit:
                target_proj = next((p for p in group if p.ops_thread_id is not None), group[0])
                eff_thread = resolve_notification_thread(
                    target=NotificationTarget.OPS,
                    explicit_thread_id=None,
                    default_thread_id=target_proj.default_thread_id,
                    announce_thread_id=target_proj.announce_thread_id,
                    ops_thread_id=target_proj.ops_thread_id,
                )
                if kind == "alert":
                    text = f"{current_code}: agy 探活失败，请检查本机进程或执行 /retry、/fallback。"
                    payload: dict[str, Any] = {
                        "project_id": target_proj.project_id,
                        "chat_id": chat_id,
                        "text": text,
                    }
                    last_alert_ts = ts
                else:
                    payload = {
                        "project_id": target_proj.project_id,
                        "chat_id": chat_id,
                        "text": "✅【运维恢复】agy 探活已恢复正常。",
                        "disable_notification": True,
                    }
                if eff_thread is not None:
                    payload["thread_id"] = eff_thread
                self._dispatcher.store.enqueue_outbox("telegram", "send_message", payload)
            self._dispatcher.store.set_poll_watermark(
                wm_key,
                "health",
                {
                    "ok": current_ok,
                    "error_code": current_code,
                    "last_alert_ts": last_alert_ts,
                },
            )
        return health

    async def tick_deploy_poll(self, proj: ProjectConfig) -> dict[str, Any] | None:
        """Poll GitHub Actions deploy workflow for a new immutable headSha."""
        if not proj.deploy_workflow.strip():
            return None
        runs = await self._dispatcher.github.alist_deploy_runs(proj.repo, proj.deploy_workflow, limit=5)
        for run in runs:
            if run.get("status") == "completed" and run.get("conclusion") == "success":
                sha = str(run.get("headSha", ""))
                cursor = self._dispatcher.store.get_project_cursor(proj.project_id)
                if sha and sha != cursor.get("last_deploy_sha"):
                    return await self._regression.register_deploy_event(proj, sha, [])
        return None

    async def tick_release_poll(self, proj: ProjectConfig) -> list[str]:
        """Poll published GitHub releases and emit quiet P1 cards to the announce thread."""
        if not proj.watch_releases:
            return []
        releases = await self._dispatcher.github.alist_releases(proj.repo, limit=5)
        published = [r for r in releases if not r.get("isDraft") and r.get("tagName")]
        wm = self._dispatcher.store.get_poll_watermark(proj.project_id, "release")
        if wm is None:
            seeded = [str(r["tagName"]) for r in published][:50]
            self._dispatcher.store.set_poll_watermark(proj.project_id, "release", {"seen_tags": seeded})
            return []

        seen_list = [str(t) for t in wm.get("seen_tags", [])]
        seen_set = set(seen_list)
        announced: list[str] = []
        for rel in published:
            tag = str(rel["tagName"])
            if tag in seen_set:
                continue
            detail = await self._dispatcher.github.aget_release(proj.repo, tag)
            body = str(detail.get("body") or "")
            issue_nums = extract_issue_numbers_from_text(body)[:5]
            closed_issues: list[tuple[int, str]] = []
            for num in issue_nums:
                title = ""
                try:
                    iss = await self._dispatcher.github.aget_issue(proj.repo, num)
                    title = str(iss.get("title") or "")
                except Exception:
                    title = ""
                closed_issues.append((num, title))
            url = str(detail.get("url") or rel.get("url") or f"https://github.com/{proj.repo}/releases/tag/{tag}")
            if proj.tg_ui_mode == "html":
                card, markup = format_release_html_card(
                    proj.project_id,
                    tag,
                    str(detail.get("name") or rel.get("name") or ""),
                    url,
                    closed_issues,
                    notes_excerpt=body,
                )
                self._dispatcher._enqueue_tg_alert(
                    proj,
                    card,
                    disable_notification=True,
                    target=NotificationTarget.ANNOUNCE,
                    detail_url=url,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    reply_markup=markup,
                )
            else:
                card = format_release_card(
                    proj.project_id,
                    tag,
                    str(detail.get("name") or rel.get("name") or ""),
                    url,
                    closed_issues,
                    notes_excerpt=body,
                )
                self._dispatcher._enqueue_tg_alert(
                    proj,
                    card,
                    disable_notification=True,
                    target=NotificationTarget.ANNOUNCE,
                    detail_url=url,
                )
            announced.append(tag)
            seen_list.insert(0, tag)
            seen_set.add(tag)
            self._dispatcher.store.set_poll_watermark(proj.project_id, "release", {"seen_tags": seen_list[:50]})

        return announced

    async def tick_new_issue_poll(self, proj: ProjectConfig) -> list[int]:
        """Poll newly opened GitHub issues with silent cold-start seed and >3 batch coalescing."""
        if not proj.watch_new_issues:
            return []
        async with self._dispatcher.issue_creation_lock:
            return await self._tick_new_issue_poll_locked(proj)

    async def _tick_new_issue_poll_locked(self, proj: ProjectConfig) -> list[int]:
        issues = await self._dispatcher.github.alist_issues(proj.repo, state="open", limit=30)
        wm = self._dispatcher.store.get_poll_watermark(proj.project_id, "issue")
        if wm is None:
            max_id = max((int(i["number"]) for i in issues), default=0)
            self._dispatcher.store.set_poll_watermark(proj.project_id, "issue", {"max_issue_id": max_id})
            return []

        prev_max = int(wm.get("max_issue_id", 0))
        observed = sorted((i for i in issues if int(i["number"]) > prev_max), key=lambda x: int(x["number"]))
        if not observed:
            return []
        fresh = [
            i for i in observed
            if self._dispatcher.store.get_issue_creation_notice(proj.project_id, int(i["number"])) is None
        ]

        target = NotificationTarget.PROJECT if proj.default_thread_id is not None else NotificationTarget.ANNOUNCE
        if len(fresh) <= 3:
            for iss in fresh:
                num = int(iss["number"])
                title = str(iss.get("title") or "")
                labels = [str(lbl["name"]) if isinstance(lbl, dict) else str(lbl) for lbl in iss.get("labels", [])]
                url = str(iss.get("url") or f"https://github.com/{proj.repo}/issues/{num}")
                raw_author = iss.get("author")
                author = str(raw_author.get("login", "")) if isinstance(raw_author, dict) else str(raw_author or "")
                if proj.tg_ui_mode == "html":
                    card, markup = format_new_issue_html_card(
                        proj.project_id,
                        num,
                        title,
                        labels,
                        url,
                        author=author,
                        handoff_roles=derive_next_handoff_roles(labels),
                    )
                    self._dispatcher._enqueue_tg_alert(
                        proj,
                        card,
                        disable_notification=True,
                        target=target,
                        detail_url=url,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                        reply_markup=markup,
                    )
                else:
                    card = format_new_issue_card(proj.project_id, num, title, labels, url, author=author)
                    self._dispatcher._enqueue_tg_alert(
                        proj,
                        card,
                        disable_notification=True,
                        target=target,
                        detail_url=url,
                    )
        elif fresh:
            repo_url = f"https://github.com/{proj.repo}/issues"
            items = [
                (
                    int(i["number"]),
                    str(i.get("title") or ""),
                    str(i.get("url") or f"https://github.com/{proj.repo}/issues/{int(i['number'])}"),
                )
                for i in fresh
            ]
            card = format_new_issues_batch_card(proj.project_id, items, repo_url)
            self._dispatcher._enqueue_tg_alert(
                proj,
                card,
                disable_notification=True,
                target=target,
                detail_url=repo_url,
            )

        new_max = max(prev_max, max(int(i["number"]) for i in observed))
        self._dispatcher.store.set_poll_watermark(proj.project_id, "issue", {"max_issue_id": new_max})
        return [int(i["number"]) for i in fresh]

    def _build_pr_approval_buttons(
        self,
        proj: ProjectConfig,
        snap: PrSnapshot,
        rule_id: str,
        actions: tuple[ApprovalActionKind, ...],
    ) -> list[dict[str, str]]:
        btn_labels = {
            ApprovalActionKind.APPROVE_T4: "✅ 批准 T4",
            ApprovalActionKind.MERGE_SQUASH: "🚀 Squash 合并",
            ApprovalActionKind.MERGE_COMMIT: "🚀 Merge 合并",
            ApprovalActionKind.MERGE_REBASE: "🚀 Rebase 合并",
        }
        buttons: list[dict[str, str]] = []
        for action in actions:
            if action == ApprovalActionKind.NOTIFY_ONLY:
                continue
            if action == ApprovalActionKind.APPROVE_T4:
                if not format_t4_approval_command(snap.base_ref, snap.head_sha):
                    continue
                act_type = "pr_approve_t4"
            elif action in MERGE_ACTION_METHODS:
                act_type = "pr_merge_request" if proj.pr_approvals.confirm_before_merge else "pr_merge_execute"
            else:
                continue
            aid = self._dispatcher.store.create_callback_action(
                proj.tg_chat_id,
                proj.project_id,
                act_type,
                {
                    "pr_number": snap.number,
                    "rule_id": rule_id,
                    "action": action.value,
                    "base_ref": snap.base_ref,
                    "head_sha": snap.head_sha,
                    "url": snap.url,
                },
            )
            buttons.append({"text": btn_labels[action], "callback_data": f"act:{aid}"})
        return buttons

    async def tick_pr_approval_poll(
        self,
        proj: ProjectConfig,
        *,
        now_ts: int | None = None,
        open_prs: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Poll open PRs against declarative pr_approvals rules with dedup, grace period, and cold-start seed."""
        policy = proj.pr_approvals
        if not policy.enabled:
            return []
        ts = int(time.time()) if now_ts is None else now_ts
        prs = (
            open_prs
            if open_prs is not None
            else await self._dispatcher.github.alist_open_prs_with_status(proj.repo, limit=50)
        )
        wm = self._dispatcher.store.get_poll_watermark(proj.project_id, "pr_approval") or {}
        raw_notified = wm.get("notified") if isinstance(wm.get("notified"), dict) else {}
        prev_ready = wm.get("ready_since") if isinstance(wm.get("ready_since"), dict) else {}
        prev_seeded = (
            {str(r) for r in wm.get("seeded_rules", [])}
            if isinstance(wm.get("seeded_rules"), list)
            else set()
        )

        notified = filter_notified_watermark(raw_notified, now_ts=ts)
        cold_start_rules = (
            {
                r.rule_id
                for r in policy.rules
                if r.enabled and r.rule_id != "t4_guard_pending" and r.rule_id not in prev_seeded
            }
            if policy.cold_start_seed
            else set()
        )
        active_ready: set[str] = set()
        alerted: list[dict[str, Any]] = []

        for raw_pr in prs:
            if not isinstance(raw_pr, dict):
                continue
            snap = PrSnapshot.from_github_dict(raw_pr, repo=proj.repo)
            if snap.number <= 0:
                continue
            eval_res = evaluate_pr_approvals(snap, policy, now_ts=ts, ready_since=prev_ready)
            active_ready.update(eval_res.active_ready_keys)

            if cold_start_rules:
                seed_res = evaluate_pr_approvals(snap, policy, now_ts=ts, ignore_grace_period=True)
                for match in seed_res.matches:
                    if match.rule_id in cold_start_rules:
                        notified[match.dedupe_key] = ts

            for match in eval_res.matches:
                if match.rule_id in cold_start_rules or match.dedupe_key in notified:
                    continue
                if proj.tg_ui_mode == "html":
                    action_buttons = self._build_pr_approval_buttons(proj, snap, match.rule_id, match.actions)
                    card, markup = format_pr_approval_html_card(
                        proj.project_id,
                        snap.number,
                        snap.title,
                        snap.url,
                        reason_title=match.reason_title,
                        reason_detail=match.reason_detail,
                        head_sha=snap.head_sha,
                        base_ref=snap.base_ref,
                        rule_id=match.rule_id,
                        action_buttons=action_buttons,
                    )
                    self._dispatcher._enqueue_tg_alert(
                        proj,
                        card,
                        disable_notification=not match.urgent,
                        target=NotificationTarget.ANNOUNCE,
                        detail_url=snap.url or None,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                        reply_markup=markup,
                    )
                else:
                    card = format_pr_approval_card(
                        proj.project_id,
                        snap.number,
                        snap.title,
                        snap.url,
                        reason_title=match.reason_title,
                        head_sha=snap.head_sha,
                        base_ref=snap.base_ref,
                        rule_id=match.rule_id,
                    )
                    self._dispatcher._enqueue_tg_alert(
                        proj,
                        card,
                        disable_notification=not match.urgent,
                        target=NotificationTarget.ANNOUNCE,
                        detail_url=snap.url or None,
                    )
                notified[match.dedupe_key] = ts
                alerted.append(
                    {
                        "pr_number": snap.number,
                        "rule_id": match.rule_id,
                        "dedupe_key": match.dedupe_key,
                    }
                )

        next_ready = update_ready_since_map(prev_ready, frozenset(active_ready), now_ts=ts)
        next_seeded = sorted(prev_seeded | cold_start_rules)
        if notified != raw_notified or next_ready != prev_ready or set(next_seeded) != prev_seeded:
            self._dispatcher.store.set_poll_watermark(
                proj.project_id,
                "pr_approval",
                {
                    "notified": notified,
                    "ready_since": next_ready,
                    "seeded_rules": next_seeded,
                },
            )
        return alerted

    async def tick_daily_patrol(
        self,
        proj: ProjectConfig,
        *,
        today_str: str | None = None,
        skip_if_empty: bool = True,
    ) -> bool:
        """Emit one 0-token daily patrol card per project per calendar date (quiet when non-empty)."""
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
        if skip_if_empty and not any((design_pending, security_pending, qa_pending, changes_req, owner_pending)):
            self._dispatcher.store.set_last_patrol_date(proj.project_id, today)
            return False
        card = format_daily_patrol_card(
            design_pending=design_pending,
            security_pending=security_pending,
            qa_pending=qa_pending,
            changes_requested=changes_req,
            owner_pending=owner_pending,
            project_id=proj.project_id,
        )
        self._dispatcher._enqueue_tg_alert(
            proj,
            card,
            disable_notification=True,
            target=NotificationTarget.ANNOUNCE,
        )
        self._dispatcher.store.set_last_patrol_date(proj.project_id, today)
        return True

    async def tick_assets_dashboard(
        self, chat_id: int, *, force: bool = False, now_ts: int | None = None
    ) -> int:
        return await dashboards.tick_assets_dashboard(self._dispatcher, chat_id, force=force, now_ts=now_ts)

    async def tick_active_dashboard(
        self,
        chat_id: int,
        *,
        force: bool = False,
        now_ts: int | None = None,
        open_prs_by_project: dict[str, list[dict[str, Any]]] | None = None,
    ) -> int:
        return await dashboards.tick_active_dashboard(
            self._dispatcher,
            chat_id,
            force=force,
            now_ts=now_ts,
            open_prs_by_project=open_prs_by_project,
        )
