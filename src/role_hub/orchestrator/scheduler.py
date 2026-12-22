"""Zero-token periodic background coroutines (health, deploy, release, issue, T4, patrol)."""

from __future__ import annotations

import datetime
import time
from typing import Any

from role_hub.core.notifications import (
    NotificationTarget,
    derive_next_handoff_roles,
    extract_issue_numbers_from_text,
    format_active_dashboard_card,
    format_assets_dashboard_card,
    format_new_issue_card,
    format_new_issue_html_card,
    format_new_issues_batch_card,
    format_release_card,
    format_release_html_card,
    format_t4_pending_card,
    format_t4_pending_html_card,
    is_t4_pending_check,
    resolve_notification_thread,
    should_emit_health_alert,
)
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
        issues = await self._dispatcher.github.alist_issues(proj.repo, state="open", limit=30)
        wm = self._dispatcher.store.get_poll_watermark(proj.project_id, "issue")
        if wm is None:
            max_id = max((int(i["number"]) for i in issues), default=0)
            self._dispatcher.store.set_poll_watermark(proj.project_id, "issue", {"max_issue_id": max_id})
            return []

        prev_max = int(wm.get("max_issue_id", 0))
        fresh = sorted((i for i in issues if int(i["number"]) > prev_max), key=lambda x: int(x["number"]))
        if not fresh:
            return []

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
        else:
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

        new_max = max(prev_max, max(int(i["number"]) for i in fresh))
        self._dispatcher.store.set_poll_watermark(proj.project_id, "issue", {"max_issue_id": new_max})
        return [int(i["number"]) for i in fresh]

    async def tick_t4_pr_poll(self, proj: ProjectConfig) -> list[int]:
        """Poll open PRs for pending T4-guard checks and emit urgent P0 alerts deduped by (pr, sha)."""
        if not proj.watch_t4_prs:
            return []
        prs = await self._dispatcher.github.alist_open_prs_with_status(proj.repo, limit=20)
        wm = self._dispatcher.store.get_poll_watermark(proj.project_id, "t4_pr") or {"notified": []}
        prev_notified = {str(k) for k in wm.get("notified", [])}
        open_keys: set[str] = set()
        alerted: list[int] = []
        for pr in prs:
            pr_num = int(pr["number"])
            sha = str(pr.get("headRefOid") or "")
            key = f"{pr_num}:{sha}"
            open_keys.add(key)
            rollup = pr.get("statusCheckRollup") or []
            if not isinstance(rollup, list):
                continue
            if any(isinstance(item, dict) and is_t4_pending_check(item) for item in rollup):
                if key not in prev_notified:
                    url = str(pr.get("url") or f"https://github.com/{proj.repo}/pull/{pr_num}")
                    if proj.tg_ui_mode == "html":
                        aid = ""
                        if sha:
                            aid = self._dispatcher.store.create_callback_action(
                                proj.tg_chat_id,
                                proj.project_id,
                                "approve_t4",
                                {"pr_number": pr_num, "head_sha": sha},
                            )
                        card, markup = format_t4_pending_html_card(
                            proj.project_id,
                            pr_num,
                            str(pr.get("title") or ""),
                            url,
                            head_sha=sha,
                            approve_action_id=aid,
                        )
                        self._dispatcher._enqueue_tg_alert(
                            proj,
                            card,
                            disable_notification=False,
                            target=NotificationTarget.ANNOUNCE,
                            detail_url=url,
                            parse_mode="HTML",
                            disable_web_page_preview=True,
                            reply_markup=markup,
                        )
                    else:
                        card = format_t4_pending_card(
                            proj.project_id,
                            pr_num,
                            str(pr.get("title") or ""),
                            url,
                            head_sha=sha,
                        )
                        self._dispatcher._enqueue_tg_alert(
                            proj,
                            card,
                            disable_notification=False,
                            target=NotificationTarget.ANNOUNCE,
                            detail_url=url,
                        )
                    alerted.append(pr_num)

        new_keys = {f"{p['number']}:{p.get('headRefOid') or ''}" for p in prs if int(p["number"]) in alerted}
        keep_notified = sorted(open_keys & (prev_notified | new_keys))
        if set(keep_notified) != prev_notified:
            self._dispatcher.store.set_poll_watermark(proj.project_id, "t4_pr", {"notified": keep_notified})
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

    def _announce_thread_for_chat(self, group: list[ProjectConfig]) -> int | None:
        target = next((p for p in group if p.announce_thread_id is not None), group[0])
        return resolve_notification_thread(
            target=NotificationTarget.ANNOUNCE,
            explicit_thread_id=None,
            default_thread_id=target.default_thread_id,
            announce_thread_id=target.announce_thread_id,
            ops_thread_id=target.ops_thread_id,
        )

    async def tick_assets_dashboard(
        self,
        chat_id: int,
        *,
        force: bool = False,
        now_ts: int | None = None,
    ) -> int:
        """Refresh pinned dashboard card #1 (repos, versions, and latest 10 commits)."""
        group = [p for p in self._dispatcher.projects.values() if p.tg_chat_id == chat_id]
        if not group or not any(p.enable_pinned_dashboards for p in group):
            return 0
        repos_data: list[dict[str, Any]] = []
        commits_agg: list[dict[str, Any]] = []
        project_url = next((p.project_board_url for p in group if p.project_board_url), "")
        for proj in group:
            version = ""
            healthy = True
            try:
                rels = await self._dispatcher.github.alist_releases(proj.repo, limit=3)
                pub = next((r for r in rels if not r.get("isDraft") and r.get("tagName")), None)
                if pub is not None:
                    version = str(pub["tagName"])
            except Exception:
                healthy = False
            try:
                commits = await self._dispatcher.github.alist_recent_commits(
                    proj.repo, branch=proj.staging_branch, limit=5
                )
                for c in commits:
                    commits_agg.append({"project_id": proj.project_id, **c})
                if not version and commits:
                    version = f"sha:{commits[0]['sha'][:7]}"
            except Exception:
                healthy = False
            repos_data.append(
                {
                    "project_id": proj.project_id,
                    "version": version,
                    "healthy": healthy,
                    "description": proj.description,
                }
            )
        commits_agg.sort(key=lambda x: str(x.get("date") or ""), reverse=True)
        html_text, bhash, markup = format_assets_dashboard_card(
            repos_data, commits_agg[:10], project_url=project_url
        )
        return self._dispatcher.enqueue_pinned_dashboard(
            chat_id,
            "assets",
            html_text,
            bhash,
            markup,
            thread_id=self._announce_thread_for_chat(group),
            force=force,
            now_ts=now_ts,
        )

    async def tick_active_dashboard(
        self,
        chat_id: int,
        *,
        force: bool = False,
        now_ts: int | None = None,
    ) -> int:
        """Refresh pinned dashboard card #2 (T4/circuit pending + active issues & handoff roles)."""
        group = [p for p in self._dispatcher.projects.values() if p.tg_chat_id == chat_id]
        if not group or not any(p.enable_pinned_dashboards for p in group):
            return 0
        ts = int(time.time()) if now_ts is None else now_ts
        hhmm = datetime.datetime.fromtimestamp(ts).strftime("%H:%M")
        t4_alerts: list[dict[str, Any]] = []
        active_issues: list[dict[str, Any]] = []
        stale_repos: list[str] = []
        group_ids = {p.project_id for p in group}
        for proj in group:
            try:
                prs = await self._dispatcher.github.alist_open_prs_with_status(proj.repo, limit=20)
                for pr in prs:
                    rollup = pr.get("statusCheckRollup") or []
                    if isinstance(rollup, list) and any(
                        isinstance(item, dict) and is_t4_pending_check(item) for item in rollup
                    ):
                        t4_alerts.append(
                            {
                                "project_id": proj.project_id,
                                "pr_number": int(pr["number"]),
                                "title": str(pr.get("title") or ""),
                            }
                        )
            except Exception:
                stale_repos.append(proj.project_id)
            try:
                issues = await self._dispatcher.github.alist_issues(proj.repo, state="open", limit=30)
                for iss in issues:
                    num = int(iss["number"])
                    labels = [
                        str(lbl["name"]) if isinstance(lbl, dict) else str(lbl) for lbl in iss.get("labels", [])
                    ]
                    active_issues.append(
                        {
                            "ref": f"{proj.project_id}#{num}",
                            "title": str(iss.get("title") or ""),
                            "handoff_roles": derive_next_handoff_roles(labels),
                            "parent_ref": "",
                            "sub_summary": "",
                            "is_cross_repo": False,
                        }
                    )
            except Exception:
                if proj.project_id not in stale_repos:
                    stale_repos.append(proj.project_id)
        cb_alerts = [c for c in self._dispatcher.store.list_open_circuit_breakers() if c["project_id"] in group_ids]
        agy_ok = bool(self._dispatcher.last_agy_health.get("ok", True))
        active_workers = self._dispatcher.store.count_running_tasks()
        paused = all(self._dispatcher.is_project_paused(p.project_id) for p in group)
        stale_note = f"上次同步过期：{', '.join(stale_repos)}" if stale_repos else ""
        html_text, bhash, markup = format_active_dashboard_card(
            t4_alerts,
            cb_alerts,
            active_issues,
            agy_ok=agy_ok,
            repo_count=len(group),
            active_workers=active_workers,
            max_workers=self._dispatcher.max_concurrency,
            paused=paused,
            updated_hhmm=hhmm,
            stale_note=stale_note,
        )
        return self._dispatcher.enqueue_pinned_dashboard(
            chat_id,
            "active",
            html_text,
            bhash,
            markup,
            thread_id=self._announce_thread_for_chat(group),
            force=force,
            now_ts=now_ts,
        )
