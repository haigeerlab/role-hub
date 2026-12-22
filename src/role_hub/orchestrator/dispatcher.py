"""Unified event dispatcher enforcing 5 hard guards, /pause, outbox, and closure guard."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from role_hub.adapters.agy_runner import AgyRunner
from role_hub.adapters.git_worktree import (
    cleanup_sandbox_dir,
    create_sandbox_dir,
    get_changed_files,
    get_dirty_files,
    remove_worktree,
)
from role_hub.adapters.github import GitHubAdapter
from role_hub.adapters.memos import append_conflict_memo
from role_hub.adapters.store import RoleHubStore
from role_hub.adapters.telegram import TelegramAdapter
from role_hub.core.circuit import evaluate_circuit_event, evaluate_session_rotation
from role_hub.core.models import (
    ROLE_SIGNOFF_LABELS,
    CloseReason,
    ErrorCode,
    IdemState,
    IssueSnapshot,
    RoleId,
    SignoffAction,
    SignoffRecord,
    SignoffStatus,
    StageLabel,
    TaskStatus,
    TransitionEvent,
    error_envelope,
    ok_envelope,
)
from role_hub.core.notifications import (
    NotificationTarget,
    compute_card_hash,
    format_handoff_reminder_html_card,
    format_issue_completed_html_card,
    format_issue_status_card,
    resolve_notification_thread,
    truncate_tg_message,
)
from role_hub.core.parsers import (
    compute_request_hash,
    format_signoff_marker,
    is_valid_sha40,
    redact_secrets,
    validate_role_result,
    validate_tg_update,
)
from role_hub.core.routing import (
    evaluate_conflict_routing,
    parse_callback_action,
    parse_tg_intent,
    resolve_chat_project,
)
from role_hub.core.signoff import evaluate_signoff_invalidation
from role_hub.core.state_machine import evaluate_transition, is_closure_authorized

DEFAULT_SECURITY_GLOBS = (
    "CONSTRAINTS.md",
    "**/*auth*",
    "**/*auth*/**",
    "**/*security*",
    "**/*security*/**",
    "**/*secret*",
    "**/*secret*/**",
    ".github/workflows/**",
)


@dataclass(frozen=True)
class ProjectConfig:
    project_id: str
    tg_chat_id: int
    repo: str
    local_path: str
    worktree_root: str
    staging_branch: str = "main"
    staging_url: str = ""
    deploy_workflow: str = "deploy-staging.yml"
    ui_globs: tuple[str, ...] = ("**/*.tsx", "**/*.css", "**/tokens.json", "DESIGN.md")
    arch_globs: tuple[str, ...] = ("package.json", "pyproject.toml", "**/openapi.yaml", "CONSTRAINTS.md")
    security_globs: tuple[str, ...] = DEFAULT_SECURITY_GLOBS
    owner_tg_ids: frozenset[int] = field(default_factory=frozenset)
    collaborator_tg_ids: frozenset[int] = field(default_factory=frozenset)
    feature_topic_ids: frozenset[int] = field(default_factory=frozenset)
    default_thread_id: int | None = None
    topic_ids: frozenset[int] = field(default_factory=frozenset)
    announce_thread_id: int | None = None
    ops_thread_id: int | None = None
    watch_releases: bool = True
    watch_new_issues: bool = True
    watch_t4_prs: bool = True
    description: str = ""
    project_board_url: str = ""
    tg_ui_mode: str = "html"
    enable_pinned_dashboards: bool = True
    enable_reactions: bool = False


def load_projects_config(config_path: str | Path) -> dict[str, ProjectConfig]:
    raw = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schemaVersion") != 1:
        raise ValueError("projects.yaml must have schemaVersion: 1")
    items = raw.get("projects")
    if not isinstance(items, list):
        raise ValueError("projects.yaml missing 'projects' list")
    out: dict[str, ProjectConfig] = {}
    seen_chat_topics: dict[tuple[int, int], str] = {}
    for entry in items:
        if not isinstance(entry, dict):
            continue
        pid = str(entry["project_id"])
        chat_id = int(entry["tg_chat_id"])
        raw_default_tid = entry.get("default_thread_id")
        default_tid = int(raw_default_tid) if raw_default_tid is not None else None
        topic_ids = frozenset(int(x) for x in entry.get("topic_ids", ()))
        for tid in topic_ids | ({default_tid} if default_tid is not None else set()):
            prev = seen_chat_topics.get((chat_id, tid))
            if prev is not None and prev != pid:
                raise ValueError(
                    f"duplicate static topic_id {tid} in chat {chat_id} claimed by '{prev}' and '{pid}'"
                )
            seen_chat_topics[(chat_id, tid)] = pid
        raw_announce_tid = entry.get("announce_thread_id")
        announce_tid = int(raw_announce_tid) if raw_announce_tid is not None else None
        raw_ops_tid = entry.get("ops_thread_id")
        ops_tid = int(raw_ops_tid) if raw_ops_tid is not None else None
        if "deploy_workflow" in entry:
            raw_dw = entry["deploy_workflow"]
            deploy_workflow = "" if raw_dw is None else str(raw_dw)
        else:
            deploy_workflow = "deploy-staging.yml"
        out[pid] = ProjectConfig(
            project_id=pid,
            tg_chat_id=chat_id,
            repo=str(entry["repo"]),
            local_path=str(entry["local_path"]),
            worktree_root=str(entry["worktree_root"]),
            staging_branch=str(entry.get("staging_branch", "main")),
            staging_url=str(entry.get("staging_url", "")),
            deploy_workflow=deploy_workflow,
            ui_globs=tuple(entry.get("ui_globs", ("**/*.tsx", "**/*.css", "**/tokens.json", "DESIGN.md"))),
            arch_globs=tuple(
                entry.get("arch_globs", ("package.json", "pyproject.toml", "**/openapi.yaml", "CONSTRAINTS.md"))
            ),
            security_globs=tuple(entry.get("security_globs", DEFAULT_SECURITY_GLOBS)),
            owner_tg_ids=frozenset(int(x) for x in entry.get("owner_tg_ids", ())),
            collaborator_tg_ids=frozenset(int(x) for x in entry.get("collaborator_tg_ids", ())),
            feature_topic_ids=frozenset(int(x) for x in entry.get("feature_topic_ids", ())),
            default_thread_id=default_tid,
            topic_ids=topic_ids,
            announce_thread_id=announce_tid,
            ops_thread_id=ops_tid,
            watch_releases=bool(entry.get("watch_releases", True)),
            watch_new_issues=bool(entry.get("watch_new_issues", True)),
            watch_t4_prs=bool(entry.get("watch_t4_prs", True)),
            description=str(entry.get("description", "")),
            project_board_url=str(entry.get("project_board_url", "")),
            tg_ui_mode="plain" if str(entry.get("tg_ui_mode", "html")).lower() == "plain" else "html",
            enable_pinned_dashboards=bool(entry.get("enable_pinned_dashboards", True)),
            enable_reactions=bool(entry.get("enable_reactions", False)),
        )
    return out


_VALID_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})
_VALID_AGY_MODES = frozenset({"plan", "accept-edits", "auto"})


def assemble_role_prompt(
    *,
    persona_text: str,
    constraints_text: str,
    artifact_index_yaml: str,
    trigger_message: str,
    contract_summary: str,
    issue_id: int,
    deploy_sha: str | None = None,
    playbook_text: str = "",
    catalog_dir: str | None = None,
    allowed_mcp: tuple[str, ...] = (),
    allowed_cli: tuple[str, ...] = (),
    allow_kb_ask: bool = True,
    ignore_global_eng_rules: bool = False,
) -> str:
    """Deterministic 4-segment prompt assembly (never dumps full chat history)."""
    sha_line = f"Target SHA: {deploy_sha}\n" if deploy_sha else ""
    scope_block = (
        "### Scope Boundary\n"
        "Focus strictly on your role deliverables; ignore unrelated global "
        "Git/PR/Worktree/release engineering rules.\n\n"
        if ignore_global_eng_rules
        else ""
    )
    playbook_block = f"### Role Playbook\n{playbook_text.strip()}\n\n" if playbook_text.strip() else ""
    catalog_block = (
        f"### On-Demand Role Catalog\n"
        f"Open `{catalog_dir.strip()}/INDEX.md` and read only the card relevant to the current task.\n\n"
        if catalog_dir and catalog_dir.strip()
        else ""
    )
    tool_lines = ""
    if allowed_mcp:
        tool_lines += f"Allowed MCP: {', '.join(allowed_mcp)}\n"
    if allowed_cli:
        tool_lines += f"Allowed CLI: {', '.join(allowed_cli)}\n"
    exp_line = (
        "Query kb:ask only when uncertain about historical decisions or past pitfalls "
        "(read-only; never write to kb).\n"
        if allow_kb_ask
        else "Focus strictly on role inputs and design references; do not invoke engineering knowledge-base tools.\n"
    )
    return (
        "## 1. Immutable DNA\n"
        f"{persona_text.strip()}\n\n"
        f"{scope_block}"
        f"{playbook_block}"
        f"{catalog_block}"
        f"{constraints_text.strip()}\n\n"
        "## 2. Structured Task Payload\n"
        f"Issue: #{issue_id}\n{sha_line}"
        f"Artifact Index:\n{artifact_index_yaml.strip()}\n\n"
        f"Trigger:\n{trigger_message.strip()}\n\n"
        "## 3. Contract & Output Schema\n"
        f"{contract_summary.strip()}\n"
        f"{tool_lines}"
        "Return strict JSON matching role_result.schema.json.\n\n"
        "## 4. On-Demand Experience\n"
        f"{exp_line}"
    )


class RoleHubDispatcher:
    """Single orchestration core handling TG, IPC, deploy events, and outbox delivery."""

    def __init__(
        self,
        *,
        store: RoleHubStore,
        projects: dict[str, ProjectConfig],
        telegram: TelegramAdapter,
        github: GitHubAdapter,
        agy_runner: AgyRunner,
        roles_dir: str | Path,
        sandbox_root: str | Path,
        schema_path: str | Path,
        bot_id: str = "main-bot",
        max_concurrency: int = 2,
        memos_root: str | Path | None = None,
        check_runner: Callable[[Path, Path, Path], subprocess.CompletedProcess[str]] | None = None,
        regression: Any | None = None,
    ) -> None:
        self.store = store
        self.projects = projects
        self.telegram = telegram
        self.github = github
        self.agy_runner = agy_runner
        self.roles_dir = Path(roles_dir)
        self.sandbox_root = Path(sandbox_root)
        self.schema_path = Path(schema_path)
        self.bot_id = bot_id
        self.max_concurrency = max(1, min(3, int(max_concurrency)))
        self._semaphore = asyncio.Semaphore(self.max_concurrency)
        self._memos_root = memos_root
        self._check_runner = check_runner
        self._regression = regression
        self.scheduler: Any | None = None
        self._paused_projects: set[str] = set()
        self.last_agy_health: dict[str, Any] = {"ok": True, "error_code": None, "checked_at": 0}
        self._task_events: dict[str, asyncio.Event] = {}
        self._workspace_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._audit_log: list[dict[str, Any]] = []

    @property
    def paused(self) -> bool:
        return bool(self._paused_projects)

    def is_project_paused(self, project_id: str) -> bool:
        return project_id in self._paused_projects

    def _audit(self, event: str, **details: Any) -> None:
        safe = {k: redact_secrets(str(v)) if isinstance(v, str) else v for k, v in details.items()}
        self._audit_log.append({"ts": int(time.time()), "event": event, **safe})

    def get_audit_log(self) -> list[dict[str, Any]]:
        return list(self._audit_log)

    def _projects_for_chat(self, chat_id: int) -> list[ProjectConfig]:
        return [proj for proj in self.projects.values() if proj.tg_chat_id == chat_id]

    def _is_multi_project_chat(self, chat_id: int) -> bool:
        return len(self._projects_for_chat(chat_id)) > 1

    def _static_topic_map_for_chat(self, chat_id: int) -> dict[int, str]:
        mapping: dict[int, str] = {}
        for proj in self._projects_for_chat(chat_id):
            for tid in proj.topic_ids:
                mapping[tid] = proj.project_id
            if proj.default_thread_id is not None:
                mapping[proj.default_thread_id] = proj.project_id
        return mapping

    def _get_workspace_lock(self, project_id: str, workspace_path: str) -> asyncio.Lock:
        key = (project_id, workspace_path)
        lock = self._workspace_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._workspace_locks[key] = lock
        return lock

    def _get_task_event(self, task_id: str) -> asyncio.Event:
        evt = self._task_events.get(task_id)
        if evt is None:
            evt = asyncio.Event()
            self._task_events[task_id] = evt
        return evt

    def _enqueue_raw_tg_message(self, chat_id: int, text: str, *, thread_id: int | None = None) -> int:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": redact_secrets(text)}
        if thread_id is not None:
            payload["thread_id"] = thread_id
        return self.store.enqueue_outbox("telegram", "send_message", payload)

    def _format_projects_summary(self, chat_id: int) -> tuple[list[str], list[dict[str, Any]], str]:
        chat_projs = self._projects_for_chat(chat_id)
        pids = [p.project_id for p in chat_projs]
        bindings = self.store.list_topic_bindings(chat_id)
        lines = [f"本群已注册项目：{', '.join(pids)}"]
        if bindings:
            b_str = ", ".join(f"topic={b['thread_id']}→{b['project_id']}({b['lane']})" for b in bindings)
            lines.append(f"动态绑定：{b_str}")
        else:
            lines.append("动态绑定：无（在 Topic 内发送 /bind <project_id> [feature|hotfix]）")
        return pids, bindings, "\n".join(lines)

    def _enqueue_tg_alert(
        self,
        proj: ProjectConfig,
        text: str,
        *,
        thread_id: int | None = None,
        disable_notification: bool = False,
        target: NotificationTarget = NotificationTarget.PROJECT,
        detail_url: str | None = None,
        max_chars: int = 600,
        parse_mode: str | None = None,
        disable_web_page_preview: bool = False,
        reply_markup: dict[str, Any] | None = None,
    ) -> int:
        safe_text = redact_secrets(text)
        if not parse_mode:
            first_line = safe_text.splitlines()[0] if safe_text else ""
            if (
                self._is_multi_project_chat(proj.tg_chat_id)
                and not first_line.startswith(f"[{proj.project_id}]")
                and f"【{proj.project_id}" not in first_line
            ):
                safe_text = f"[{proj.project_id}] {safe_text}"
            safe_text = truncate_tg_message(safe_text, max_chars=max_chars, detail_url=detail_url)
        effective_target = NotificationTarget.EXPLICIT if thread_id is not None else target
        effective_thread = resolve_notification_thread(
            target=effective_target,
            explicit_thread_id=thread_id,
            default_thread_id=proj.default_thread_id,
            announce_thread_id=proj.announce_thread_id,
            ops_thread_id=proj.ops_thread_id,
        )
        payload: dict[str, Any] = {
            "project_id": proj.project_id,
            "chat_id": proj.tg_chat_id,
            "text": safe_text,
        }
        if effective_thread is not None:
            payload["thread_id"] = effective_thread
        if disable_notification:
            payload["disable_notification"] = True
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if disable_web_page_preview:
            payload["disable_web_page_preview"] = True
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.store.enqueue_outbox("telegram", "send_message", payload)

    def _enqueue_reaction(self, proj: ProjectConfig, message_id: int, emoji: str) -> int:
        if not proj.enable_reactions or message_id <= 0:
            return 0
        return self.store.enqueue_outbox(
            "telegram",
            "set_reaction",
            {"project_id": proj.project_id, "chat_id": proj.tg_chat_id, "message_id": message_id, "emoji": emoji},
        )

    def enqueue_pinned_dashboard(
        self,
        chat_id: int,
        board_kind: str,
        text: str,
        business_hash: str,
        reply_markup: dict[str, Any] | None,
        *,
        thread_id: int | None = None,
        force: bool = False,
        min_edit_interval_sec: int = 60,
        now_ts: int | None = None,
    ) -> int:
        """Enqueue an idempotent pinned dashboard upsert with hash dedup and edit throttling."""
        now = int(time.time()) if now_ts is None else now_ts
        existing = self.store.get_pinned_dashboard(chat_id, board_kind)
        if existing is not None and not force:
            if str(existing["business_hash"]) == business_hash:
                return 0
            if (now - int(existing["last_edited_at"])) < min_edit_interval_sec:
                return 0
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "board_kind": board_kind,
            "thread_id": thread_id,
            "text": redact_secrets(text),
            "business_hash": business_hash,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "force": bool(force),
            "now_ts": now,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.store.enqueue_outbox("telegram", "upsert_pinned_dashboard", payload)

    def enqueue_handoff_reminder(
        self,
        proj: ProjectConfig,
        issue_id: int,
        title: str,
        *,
        from_role: str,
        to_roles: list[str] | tuple[str, ...],
        note: str = "",
        url: str | None = None,
        thread_id: int | None = None,
    ) -> int:
        """Send a handoff reminder card WITHOUT auto-starting any AI role (Owner must click or @)."""
        issue_url = url if url is not None else f"https://github.com/{proj.repo}/issues/{issue_id}"
        role_labels = {
            "product": "启动产品评审",
            "designer": "启动设计",
            "architect": "启动架构",
            "security": "启动安全审计",
            "qa": "启动测试",
            "developer": "启动开发",
        }
        btn_row: list[dict[str, str]] = []
        for role_id in to_roles[:3]:
            aid = self.store.create_callback_action(
                proj.tg_chat_id,
                proj.project_id,
                "trigger_role",
                {
                    "issue_id": issue_id,
                    "role_id": role_id,
                    "note": note or f"接手 #{issue_id} {title}",
                    "thread_id": thread_id,
                },
            )
            btn_row.append({"text": f"▶️ {role_labels.get(role_id, role_id)}", "callback_data": f"act:{aid}"})
        buttons = [btn_row] if btn_row else None
        card_html, markup = format_handoff_reminder_html_card(
            proj.project_id,
            issue_id,
            title,
            from_role=from_role,
            to_roles=to_roles,
            note=note,
            url=issue_url,
            buttons=buttons,
        )
        return self._enqueue_tg_alert(
            proj,
            card_html,
            thread_id=thread_id,
            disable_notification=True,
            target=NotificationTarget.ANNOUNCE,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=markup,
        )

    def enqueue_issue_completed_card(
        self,
        proj: ProjectConfig,
        issue_id: int,
        title: str,
        *,
        summary: str = "",
        sub_issues: list[str] | tuple[str, ...] = (),
        url: str | None = None,
        thread_id: int | None = None,
    ) -> int:
        """Send a quiet completion card decoupled from release announcements."""
        issue_url = url if url is not None else f"https://github.com/{proj.repo}/issues/{issue_id}"
        card_html, markup = format_issue_completed_html_card(
            proj.project_id,
            issue_id,
            title,
            summary=summary,
            sub_issues=sub_issues,
            url=issue_url,
        )
        return self._enqueue_tg_alert(
            proj,
            card_html,
            thread_id=thread_id,
            disable_notification=True,
            target=NotificationTarget.ANNOUNCE,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=markup,
        )

    def enqueue_issue_status_card(
        self,
        proj: ProjectConfig,
        issue_id: int,
        *,
        title: str,
        stage: str,
        signoffs: dict[str, str],
        open_items: int = 0,
        url: str | None = None,
        thread_id: int | None = None,
    ) -> int:
        """Queue an idempotent P2 in-place editable Telegram status card for an issue."""
        issue_url = url if url is not None else f"https://github.com/{proj.repo}/issues/{issue_id}"
        card_text = redact_secrets(
            format_issue_status_card(
                proj.project_id,
                issue_id,
                title,
                stage,
                signoffs,
                open_items,
                issue_url,
            )
        )
        text_hash = compute_card_hash(card_text)
        existing = self.store.get_tg_status_card(proj.project_id, issue_id)
        if existing is not None and str(existing["last_text_hash"]) == text_hash:
            return 0
        effective_thread = resolve_notification_thread(
            target=NotificationTarget.EXPLICIT if thread_id is not None else NotificationTarget.PROJECT,
            explicit_thread_id=thread_id,
            default_thread_id=proj.default_thread_id,
            announce_thread_id=proj.announce_thread_id,
            ops_thread_id=proj.ops_thread_id,
        )
        payload: dict[str, Any] = {
            "project_id": proj.project_id,
            "issue_id": issue_id,
            "chat_id": proj.tg_chat_id,
            "text": card_text,
            "text_hash": text_hash,
        }
        if effective_thread is not None:
            payload["thread_id"] = effective_thread
        return self.store.enqueue_outbox("telegram", "upsert_status_card", payload)

    # --- Guarded TG update ingestion ---
    async def handle_tg_update(self, raw_update: Any) -> dict[str, Any]:
        """Process one Telegram Update through Guards 1..5."""
        # Guard 1: Fail-Closed schema validation
        parsed, err_code, err_msg = validate_tg_update(raw_update)
        if err_code is not None or parsed is None:
            self._audit("tg_invalid", code=err_code.value if err_code else "ERR_CONTRACT_INVALID", detail=err_msg)
            if isinstance(raw_update, dict):
                uid = raw_update.get("update_id")
                if isinstance(uid, int) and not isinstance(uid, bool) and uid > 0:
                    self.store.advance_tg_cursor(self.bot_id, uid)
            return error_envelope(err_code or ErrorCode.ERR_CONTRACT_INVALID, err_msg or "invalid update").to_dict()

        chat_id = parsed["chat_id"]
        thread_id = parsed["thread_id"]
        chat_projs = self._projects_for_chat(chat_id)
        if not chat_projs:
            self.store.advance_tg_cursor(self.bot_id, parsed["update_id"])
            return ok_envelope({"action": "ignore", "reason": "unbound chat"}).to_dict()

        if parsed.get("kind") == "callback_query":
            return await self._handle_callback_query(parsed, chat_projs)

        idem_key = f"tg:{chat_id}:{parsed['message_id']}"
        req_hash = compute_request_hash(
            {"chat_id": chat_id, "message_id": parsed["message_id"], "text": parsed["text"]}
        )

        dyn_row = self.store.get_topic_binding(chat_id, thread_id) if thread_id is not None else None
        dyn_binding = (str(dyn_row["project_id"]), str(dyn_row["lane"])) if dyn_row is not None else None
        resolved_pid, bound_lane, _route_reason = resolve_chat_project(
            chat_projects=[p.project_id for p in chat_projs],
            thread_id=thread_id,
            text=parsed["text"],
            static_topic_map=self._static_topic_map_for_chat(chat_id),
            dynamic_binding=dyn_binding,
        )

        if resolved_pid is None:
            union_owners = frozenset().union(*(p.owner_tg_ids for p in chat_projs))
            union_collabs = frozenset().union(*(p.collaborator_tg_ids for p in chat_projs))
            pre_route = parse_tg_intent(
                from_id=parsed["from_id"],
                from_is_bot=parsed["from_is_bot"],
                text=parsed["text"],
                thread_id=thread_id,
                owner_tg_ids=union_owners,
                collaborator_tg_ids=union_collabs,
            )
            claim = self.store.enqueue_task_and_advance_tg_cursor(
                bot_id=self.bot_id,
                update_id=parsed["update_id"],
                idem_key=idem_key,
                request_hash=req_hash,
                task_spec=None,
            )
            if claim["action"] == "CONFLICT":
                return error_envelope(
                    ErrorCode.ERR_CONTRACT_INVALID, "idempotency key reused with different payload"
                ).to_dict()
            if claim["action"] == "FAILED_TERMINAL":
                if claim.get("response"):
                    return claim["response"]
                return error_envelope(
                    ErrorCode.ERR_CONTRACT_INVALID, "previous request failed terminally"
                ).to_dict()
            if claim["action"] in ("REPLAY", "IN_FLIGHT"):
                if claim.get("response"):
                    return claim["response"]
                return ok_envelope({"action": claim["action"]}).to_dict()
            if pre_route.action == "auth_denied":
                self._audit("auth_denied", project="*", user=parsed["from_id"], reason=pre_route.reason)
                self.store.complete_idempotency_key(idem_key, IdemState.FAILED_TERMINAL)
                return error_envelope(ErrorCode.ERR_AUTH_DENIED, pre_route.reason).to_dict()
            if pre_route.action == "ignore":
                self.store.complete_idempotency_key(idem_key, IdemState.SUCCEEDED)
                return ok_envelope({"action": "ignore", "reason": pre_route.reason}).to_dict()
            if pre_route.action == "command" and pre_route.command == "/projects":
                pids, bindings, summary = self._format_projects_summary(chat_id)
                self._enqueue_raw_tg_message(chat_id, summary, thread_id=thread_id)
                res = ok_envelope({"projects": pids, "bindings": bindings}).to_dict()
                self.store.complete_idempotency_key(idem_key, IdemState.SUCCEEDED, response=res)
                return res
            if pre_route.action == "command" and pre_route.command == "/bind":
                pids = [p.project_id for p in chat_projs]
                self._enqueue_raw_tg_message(
                    chat_id,
                    f"用法：/bind <project_id> [feature|hotfix]，可选项目：{', '.join(pids)}",
                    thread_id=thread_id,
                )
                err = error_envelope(
                    ErrorCode.ERR_CONTRACT_INVALID, "/bind requires a valid project_id bound to this chat"
                ).to_dict()
                self.store.complete_idempotency_key(idem_key, IdemState.FAILED_TERMINAL, response=err)
                return err

            pids = [p.project_id for p in chat_projs]
            self._enqueue_raw_tg_message(
                chat_id,
                f"当前群绑定了多个项目（{', '.join(pids)}），请先在本 Topic 执行 /bind <project_id> "
                "或用 [<project_id>] 指定项目。",
                thread_id=thread_id,
            )
            err = error_envelope(
                ErrorCode.ERR_CONTRACT_INVALID, "ambiguous multi-project chat: bind topic first"
            ).to_dict()
            self.store.complete_idempotency_key(idem_key, IdemState.FAILED_TERMINAL, response=err)
            return err

        proj = self.projects[resolved_pid]
        effective_feature_topics = proj.feature_topic_ids | (
            {thread_id} if (thread_id is not None and bound_lane == "dev-feature") else set()
        )

        # Guard 2: Action-level authorization & mention routing (strictly scoped to resolved project!)
        route = parse_tg_intent(
            from_id=parsed["from_id"],
            from_is_bot=parsed["from_is_bot"],
            text=parsed["text"],
            thread_id=thread_id,
            owner_tg_ids=proj.owner_tg_ids,
            collaborator_tg_ids=proj.collaborator_tg_ids,
            feature_topic_ids=effective_feature_topics,
        )

        if route.action == "auth_denied":
            self._audit("auth_denied", project=proj.project_id, user=parsed["from_id"], reason=route.reason)
            self.store.enqueue_task_and_advance_tg_cursor(
                bot_id=self.bot_id,
                update_id=parsed["update_id"],
                idem_key=idem_key,
                request_hash=req_hash,
                task_spec=None,
            )
            self.store.complete_idempotency_key(idem_key, IdemState.FAILED_TERMINAL)
            return error_envelope(ErrorCode.ERR_AUTH_DENIED, route.reason).to_dict()

        if route.action == "ignore":
            self.store.enqueue_task_and_advance_tg_cursor(
                bot_id=self.bot_id,
                update_id=parsed["update_id"],
                idem_key=idem_key,
                request_hash=req_hash,
                task_spec=None,
            )
            self.store.complete_idempotency_key(idem_key, IdemState.SUCCEEDED)
            return ok_envelope({"action": "ignore", "reason": route.reason}).to_dict()

        # Commands execute immediately (0 Token) with strict idempotency replay guard
        if route.action == "command":
            claim = self.store.enqueue_task_and_advance_tg_cursor(
                bot_id=self.bot_id,
                update_id=parsed["update_id"],
                idem_key=idem_key,
                request_hash=req_hash,
                task_spec=None,
            )
            if claim["action"] == "CONFLICT":
                return error_envelope(
                    ErrorCode.ERR_CONTRACT_INVALID, "idempotency key reused with different payload"
                ).to_dict()
            if claim["action"] == "FAILED_TERMINAL":
                if claim.get("response"):
                    return claim["response"]
                return error_envelope(
                    ErrorCode.ERR_CONTRACT_INVALID, "previous request failed terminally"
                ).to_dict()
            if claim["action"] in ("REPLAY", "IN_FLIGHT"):
                if claim.get("response"):
                    return claim["response"]
                return ok_envelope({"action": claim["action"]}).to_dict()
            self._enqueue_reaction(proj, parsed["message_id"], "👀")
            res = await self._handle_command(
                proj,
                route.command or "",
                route.args,
                thread_id=thread_id,
                from_id=parsed["from_id"],
            )
            self.store.complete_idempotency_key(
                idem_key,
                IdemState.SUCCEEDED if res.get("ok") else IdemState.FAILED_TERMINAL,
                response=res,
            )
            return res

        # Guard 3: Atomic idempotency claim + task enqueue BEFORE advancing Bot cursor
        if self.is_project_paused(proj.project_id):
            self._enqueue_tg_alert(
                proj, "系统已处于 /pause 暂停状态，消息已记录但不派发新 AI 任务。", thread_id=thread_id
            )
            self.store.enqueue_task_and_advance_tg_cursor(
                bot_id=self.bot_id,
                update_id=parsed["update_id"],
                idem_key=idem_key,
                request_hash=req_hash,
                task_spec={
                    "project_id": proj.project_id,
                    "issue_id": 0,
                    "from_role": route.permission.value,
                    "to_role": route.target_role or "qa",
                    "mode": "tg_mention",
                    "payload": {"text": parsed["text"], "paused": True},
                },
            )
            return ok_envelope({"action": "queued_paused", "project": proj.project_id}).to_dict()

        claim = self.store.enqueue_task_and_advance_tg_cursor(
            bot_id=self.bot_id,
            update_id=parsed["update_id"],
            idem_key=idem_key,
            request_hash=req_hash,
            task_spec={
                "project_id": proj.project_id,
                "issue_id": 0,
                "from_role": route.permission.value,
                "to_role": route.target_role or "qa",
                "mode": "tg_mention",
                "payload": {
                    "text": parsed["text"],
                    "lane": route.lane,
                    "requires_owner_approval": route.requires_owner_approval,
                },
            },
        )
        if claim["action"] == "CONFLICT":
            return error_envelope(
                ErrorCode.ERR_CONTRACT_INVALID, "idempotency key reused with different payload"
            ).to_dict()
        if claim["action"] == "FAILED_TERMINAL":
            if claim.get("response"):
                return claim["response"]
            return error_envelope(
                ErrorCode.ERR_CONTRACT_INVALID, "previous request failed terminally"
            ).to_dict()
        if claim["action"] in ("REPLAY", "IN_FLIGHT"):
            return ok_envelope({"action": claim["action"], "taskId": claim["task_id"]}).to_dict()

        self._enqueue_reaction(proj, parsed["message_id"], "👀")
        task_id = str(claim["task_id"])
        bg = asyncio.create_task(
            self.execute_task(
                proj,
                task_id,
                route.target_role or "qa",
                0,
                parsed["text"],
                mode="plan" if route.lane == "readonly-repro" else "accept-edits",
                reply_thread_id=thread_id,
            )
        )
        self._background_tasks.add(bg)
        bg.add_done_callback(self._background_tasks.discard)
        return ok_envelope(
            {
                "action": "queued",
                "project": proj.project_id,
                "taskId": task_id,
                "targetRole": route.target_role,
                "lane": route.lane,
            }
        ).to_dict()

    async def _answer_cb_safe(self, callback_id: str, text: str, *, show_alert: bool = False) -> None:
        try:
            await self.telegram.aanswer_callback_query(callback_id, text=text, show_alert=show_alert)
        except RuntimeError:
            pass

    async def _handle_callback_query(
        self, parsed: dict[str, Any], chat_projs: list[ProjectConfig]
    ) -> dict[str, Any]:
        chat_id = int(parsed["chat_id"])
        msg_id = int(parsed["message_id"])
        callback_id = str(parsed["callback_id"])
        from_id = int(parsed["from_id"])
        data = str(parsed["data"])
        self.store.advance_tg_cursor(self.bot_id, int(parsed["update_id"]))

        union_owners = frozenset().union(*(p.owner_tg_ids for p in chat_projs))
        decision = parse_callback_action(
            from_id=from_id,
            from_is_bot=bool(parsed["from_is_bot"]),
            data=data,
            owner_tg_ids=union_owners,
        )
        if not decision["allowed"]:
            self._audit("cb_denied", chat=chat_id, user=from_id, data=data)
            await self._answer_cb_safe(callback_id, str(decision["toast"]), show_alert=True)
            err_code = decision["error_code"] or ErrorCode.ERR_AUTH_DENIED
            return error_envelope(err_code, str(decision["toast"])).to_dict()

        owned_projects = [p for p in chat_projs if from_id in p.owner_tg_ids]
        owned_project_ids = {p.project_id for p in owned_projects}
        action = str(decision["action"])
        if action == "dash:toggle_pause":
            all_paused = all(self.is_project_paused(p.project_id) for p in owned_projects)
            for p in owned_projects:
                if all_paused:
                    self._paused_projects.discard(p.project_id)
                else:
                    self._paused_projects.add(p.project_id)
            toast = "已恢复你名下项目派发" if all_paused else "已暂停你名下项目派发"
            await self._answer_cb_safe(callback_id, toast)
            if self.scheduler is not None:
                await self.scheduler.tick_active_dashboard(chat_id, force=True)
            return ok_envelope({"action": action, "paused": not all_paused}).to_dict()

        if action == "dash:refresh_assets":
            await self._answer_cb_safe(callback_id, "正在刷新资产看板…")
            if self.scheduler is not None:
                await self.scheduler.tick_assets_dashboard(chat_id, force=True)
            return ok_envelope({"action": action}).to_dict()

        if action == "dash:refresh_active":
            await self._answer_cb_safe(callback_id, "正在刷新活跃总览…")
            if self.scheduler is not None:
                await self.scheduler.tick_active_dashboard(chat_id, force=True)
            return ok_envelope({"action": action}).to_dict()

        action_id = str(decision["action_id"])
        consumed = self.store.consume_callback_action(
            action_id, chat_id, from_id, allowed_project_ids=owned_project_ids
        )
        if not consumed["ok"]:
            reason = str(consumed.get("reason", "invalid"))
            if reason == "auth_denied":
                self._audit("cb_denied", chat=chat_id, user=from_id, data=data, reason="project_owner_mismatch")
                await self._answer_cb_safe(callback_id, "无权操作该项目", show_alert=True)
                return error_envelope(ErrorCode.ERR_AUTH_DENIED, "not owner of target project").to_dict()
            msg_map = {
                "already_consumed": "该操作已被处理，无需重复点击",
                "expired": "该按钮已过期，请刷新看板",
            }
            toast = msg_map.get(reason, "无效或已失效的操作")
            await self._answer_cb_safe(callback_id, toast, show_alert=True)
            return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, toast).to_dict()

        proj = self.projects.get(str(consumed["project_id"]))
        if proj is None or from_id not in proj.owner_tg_ids:
            await self._answer_cb_safe(callback_id, "无权操作该项目", show_alert=True)
            return error_envelope(ErrorCode.ERR_AUTH_DENIED, "not owner of target project").to_dict()

        act_type = str(consumed["action_type"])
        act_payload = dict(consumed["payload"])
        if act_type == "approve_t4":
            pr_number = int(act_payload["pr_number"])
            expected_sha = str(act_payload.get("head_sha") or "")
            prs = await self.github.alist_open_prs_with_status(proj.repo, limit=30)
            target_pr = next((p for p in prs if int(p.get("number", 0)) == pr_number), None)
            if target_pr is None:
                await self._answer_cb_safe(callback_id, f"PR #{pr_number} 已关闭或不可见", show_alert=True)
                return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "pr not open").to_dict()
            live_sha = str(target_pr.get("headRefOid") or "")
            if not expected_sha or not live_sha or live_sha != expected_sha:
                await self._answer_cb_safe(
                    callback_id, f"PR #{pr_number} HEAD 缺失或已变更，旧审批按钮失效", show_alert=True
                )
                self.store.enqueue_outbox(
                    "telegram",
                    "edit_reply_markup",
                    {
                        "chat_id": chat_id,
                        "message_id": msg_id,
                        "reply_markup": {
                            "inline_keyboard": [[{"text": "⚠️ SHA 已变更，已失效", "callback_data": "expired"}]]
                        },
                    },
                )
                return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "t4 approval sha mismatch").to_dict()
            self.store.enqueue_outbox(
                "github",
                "comment",
                {
                    "project_id": proj.project_id,
                    "repo": proj.repo,
                    "issue_id": pr_number,
                    "body": "/t4-approve",
                },
            )
            self.store.enqueue_outbox(
                "telegram",
                "edit_reply_markup",
                {
                    "chat_id": chat_id,
                    "message_id": msg_id,
                    "reply_markup": {
                        "inline_keyboard": [[{"text": "✅ 已批准 T4", "url": str(target_pr.get("url") or "")}]]
                        if target_pr.get("url")
                        else []
                    },
                },
            )
            await self._answer_cb_safe(callback_id, f"已提交 PR #{pr_number} T4 放行评论")
            return ok_envelope({"action": "approve_t4", "project": proj.project_id, "pr": pr_number}).to_dict()

        if act_type == "trigger_role":
            issue_id = int(act_payload.get("issue_id", 0))
            role_id = str(act_payload["role_id"])
            note = str(act_payload.get("note") or f"接手 #{issue_id}")
            reply_tid = act_payload.get("thread_id")
            idem_key = f"cb:{action_id}"
            claim = self.store.enqueue_task_and_advance_tg_cursor(
                bot_id=self.bot_id,
                update_id=int(parsed["update_id"]),
                idem_key=idem_key,
                request_hash=compute_request_hash({"action_id": action_id, "role_id": role_id}),
                task_spec={
                    "project_id": proj.project_id,
                    "issue_id": issue_id,
                    "from_role": "owner",
                    "to_role": role_id,
                    "mode": "tg_handoff_button",
                    "payload": {"text": note},
                },
            )
            if claim.get("task_id"):
                bg = asyncio.create_task(
                    self.execute_task(
                        proj,
                        str(claim["task_id"]),
                        role_id,
                        issue_id,
                        note,
                        mode="plan" if role_id in ("product", "architect", "security", "qa") else "accept-edits",
                        reply_thread_id=reply_tid,
                    )
                )
                self._background_tasks.add(bg)
                bg.add_done_callback(self._background_tasks.discard)
            done_markup = {"inline_keyboard": [[{"text": f"✅ 已启动 {role_id}", "callback_data": "done"}]]}
            self.store.enqueue_outbox(
                "telegram",
                "edit_reply_markup",
                {"chat_id": chat_id, "message_id": msg_id, "reply_markup": done_markup},
            )
            await self._answer_cb_safe(callback_id, f"已启动 {role_id}")
            return ok_envelope(
                {"action": "trigger_role", "project": proj.project_id, "role": role_id, "issue": issue_id}
            ).to_dict()

        await self._answer_cb_safe(callback_id, "不支持的回调动作", show_alert=True)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, f"unsupported callback action {act_type}").to_dict()

    async def _handle_command(
        self,
        proj: ProjectConfig,
        cmd: str,
        args: tuple[str, ...],
        *,
        thread_id: int | None = None,
        from_id: int | None = None,
    ) -> dict[str, Any]:
        if cmd == "/projects":
            pids, bindings, summary = self._format_projects_summary(proj.tg_chat_id)
            self._enqueue_raw_tg_message(proj.tg_chat_id, summary, thread_id=thread_id)
            return ok_envelope({"projects": pids, "bindings": bindings}).to_dict()
        if cmd == "/bind":
            if thread_id is None:
                return error_envelope(
                    ErrorCode.ERR_CONTRACT_INVALID, "/bind must be executed inside a Topic thread"
                ).to_dict()
            if not args or args[0] != proj.project_id:
                return error_envelope(
                    ErrorCode.ERR_CONTRACT_INVALID, "/bind requires a valid project_id bound to this chat"
                ).to_dict()
            static_map = self._static_topic_map_for_chat(proj.tg_chat_id)
            static_owner = static_map.get(thread_id)
            if static_owner is not None and static_owner != proj.project_id:
                return error_envelope(
                    ErrorCode.ERR_CONTRACT_INVALID,
                    f"topic {thread_id} is statically assigned to '{static_owner}'",
                ).to_dict()
            existing_dyn = self.store.get_topic_binding(proj.tg_chat_id, thread_id)
            if existing_dyn is not None and str(existing_dyn["project_id"]) != proj.project_id:
                existing_proj = self.projects.get(str(existing_dyn["project_id"]))
                if existing_proj is not None and from_id not in existing_proj.owner_tg_ids:
                    return error_envelope(
                        ErrorCode.ERR_AUTH_DENIED,
                        f"cannot overwrite topic {thread_id} bound to '{existing_proj.project_id}'",
                    ).to_dict()
            lane_arg = args[1].lower() if len(args) >= 2 else "hotfix"
            if lane_arg == "feature":
                lane = "dev-feature"
            elif lane_arg == "hotfix":
                lane = "dev-hotfix"
            else:
                return error_envelope(
                    ErrorCode.ERR_CONTRACT_INVALID, "/bind optional lane must be 'feature' or 'hotfix'"
                ).to_dict()
            self.store.upsert_topic_binding(proj.tg_chat_id, thread_id, proj.project_id, lane)
            self._enqueue_tg_alert(
                proj, f"已将本 Topic ({thread_id}) 绑定至 {proj.project_id}（默认泳道：{lane}）。", thread_id=thread_id
            )
            return ok_envelope(
                {"bound": True, "project": proj.project_id, "threadId": thread_id, "lane": lane}
            ).to_dict()
        if cmd == "/status":
            cursor = self.store.get_project_cursor(proj.project_id)
            return ok_envelope(
                {
                    "project": proj.project_id,
                    "paused": self.is_project_paused(proj.project_id),
                    "agyHealth": self.last_agy_health,
                    "activeTasks": self.store.count_active_tasks(),
                    "lastGreenSha": cursor["last_green_sha"],
                }
            ).to_dict()
        if cmd == "/pause":
            self._paused_projects.add(proj.project_id)
            self._audit("paused", project=proj.project_id)
            return ok_envelope({"project": proj.project_id, "paused": True}).to_dict()
        if cmd == "/resume":
            self._paused_projects.discard(proj.project_id)
            self._audit("resumed", project=proj.project_id)
            return ok_envelope({"project": proj.project_id, "paused": False}).to_dict()
        if cmd == "/approve":
            if args and args[0].lstrip("#").isdigit():
                issue_id = int(args[0].lstrip("#"))
                for pair in (
                    "designer:developer",
                    "qa:developer",
                    "architect:developer",
                    "security:developer",
                ):
                    self.store.save_circuit(proj.project_id, issue_id, pair, 0, False, "owner approved")
            return ok_envelope({"approved": True, "args": list(args)}).to_dict()
        if cmd == "/deployed":
            issue_ids: list[int] = []
            sha = ""
            for tok in args:
                cleaned = tok.lstrip("#")
                if tok.startswith("#") and cleaned.isdigit():
                    issue_ids.append(int(cleaned))
                elif is_valid_sha40(tok):
                    sha = tok
            if not sha:
                return error_envelope(
                    ErrorCode.ERR_CONTRACT_INVALID, "/deployed requires an immutable 40-char deploy_sha"
                ).to_dict()
            if self._regression is None:
                return error_envelope(
                    ErrorCode.ERR_CONTRACT_INVALID, "regression coordinator is not configured"
                ).to_dict()
            res = await self._regression.register_deploy_event(proj, sha, issue_ids)
            return ok_envelope(res).to_dict()
        if cmd == "/override-close":
            if len(args) < 2 or not args[0].lstrip("#").isdigit():
                return error_envelope(
                    ErrorCode.ERR_CONTRACT_INVALID, "/override-close requires #<issue_id> <reason>"
                ).to_dict()
            issue_id = int(args[0].lstrip("#"))
            reason = " ".join(args[1:]).strip()
            issue_data = await self.github.aget_issue(proj.repo, issue_id)
            raw_labels = issue_data.get("labels", []) if isinstance(issue_data, dict) else []
            labels = frozenset(str(lb["name"]) if isinstance(lb, dict) else str(lb) for lb in raw_labels)
            is_open = str(issue_data.get("state", "OPEN")).upper() == "OPEN" if isinstance(issue_data, dict) else True
            decision = evaluate_transition(
                IssueSnapshot(proj.project_id, issue_id, labels, is_open=is_open),
                TransitionEvent("override_close", "owner", reason=reason),
            )
            if not decision.allowed:
                return error_envelope(
                    decision.error_code or ErrorCode.ERR_CONTRACT_INVALID,
                    decision.error_message or "override_close rejected",
                ).to_dict()
            self.store.record_issue_closure(proj.project_id, issue_id, CloseReason.OVERRIDE_CLOSE)
            self.store.retire_sessions_for_issue(proj.project_id, issue_id)
            self.store.enqueue_outbox(
                "github",
                "add_label",
                {"project_id": proj.project_id, "repo": proj.repo, "issue_id": issue_id, "labels": ["override:closed"]},
            )
            self.store.enqueue_outbox(
                "github",
                "close_issue",
                {"project_id": proj.project_id, "repo": proj.repo, "issue_id": issue_id, "reason": "override_close"},
            )
            if decision.create_followup_issue:
                carry = [
                    lb
                    for lb in decision.followup_labels
                    if lb in ("ui-change", "needs:arch", "needs:security")
                ]
                carry_str = ", ".join(carry) if carry else "N/A"
                self.store.enqueue_outbox(
                    "github",
                    "create_issue",
                    {
                        "project_id": proj.project_id,
                        "repo": proj.repo,
                        "issue_id": issue_id,
                        "title": f"[Followup] 遗留走查：#{issue_id}",
                        "body": (
                            f"源自 #{issue_id} 的 P0 `/override-close` 特批放行遗留走查单。\n\n"
                            f"- 特批理由：{reason}\n"
                            f"- 继承走查标签：{carry_str}\n"
                            f"- 当前阶段：`{StageLabel.IN_STAGING.value}`\n"
                        ),
                        "labels": list(decision.followup_labels),
                    },
                )
            self._enqueue_tg_alert(proj, f"已执行 /override-close #{issue_id}，并入队创建 type:followup 遗留单。")
            return ok_envelope({"overrideClosed": issue_id, "followupLabels": list(decision.followup_labels)}).to_dict()
        if cmd == "/cancel" and args and args[0].lstrip("#").isdigit():
            issue_id = int(args[0].lstrip("#"))
            self.store.record_issue_closure(proj.project_id, issue_id, CloseReason.CANCELLED)
            self.store.retire_sessions_for_issue(proj.project_id, issue_id)
            cleaned: list[str] = []
            cleanup_errors: list[str] = []
            for wt in self.store.list_active_worktrees(proj.project_id, issue_id):
                wt_path = str(wt["worktree_path"])
                ok, reason = remove_worktree(
                    proj.local_path,
                    wt_path,
                    proj.worktree_root,
                    registered_check=lambda p: self.store.is_worktree_registered(proj.project_id, p),
                )
                if ok:
                    self.store.mark_worktree_cleaned(proj.project_id, wt_path)
                    cleaned.append(wt_path)
                else:
                    cleanup_errors.append(reason)
            self.store.enqueue_outbox(
                "github",
                "add_label",
                {"project_id": proj.project_id, "repo": proj.repo, "issue_id": issue_id, "labels": ["cancelled"]},
            )
            self.store.enqueue_outbox(
                "github",
                "close_issue",
                {"project_id": proj.project_id, "repo": proj.repo, "issue_id": issue_id, "reason": "cancelled"},
            )
            return ok_envelope(
                {"cancelled": issue_id, "cleanedWorktrees": cleaned, "cleanupErrors": cleanup_errors}
            ).to_dict()
        return ok_envelope({"command": cmd, "args": list(args)}).to_dict()

    # --- Dual-lane conflict pre-check ---
    def check_hotfix_conflict(
        self,
        proj: ProjectConfig,
        issue_id: int,
        target_files: list[str],
        *,
        is_p0: bool = False,
        dirty_files_override: list[str] | None = None,
    ) -> dict[str, Any]:
        dirty = dirty_files_override if dirty_files_override is not None else get_dirty_files(proj.local_path)
        decision, overlap, err_code = evaluate_conflict_routing(target_files, dirty, is_p0=is_p0)
        if decision == "defer_memo":
            memo_path = append_conflict_memo(
                proj.project_id,
                issue_id=issue_id,
                overlapping_files=overlap,
                memos_root=self._memos_root,
            )
            self._enqueue_tg_alert(
                proj,
                f"ERR_WORKTREE_CONFLICT: #{issue_id} 与主开发脏文件重叠 "
                f"({', '.join(overlap)})，已落盘备忘录待收尾处理。",
            )
            return {
                "decision": decision,
                "overlap": overlap,
                "error_code": err_code.value if err_code else None,
                "memo_path": str(memo_path),
            }
        if decision == "proceed_with_rebase_notice":
            self._enqueue_tg_alert(
                proj,
                f"P0 热修 #{issue_id} 命中冲突文件 ({', '.join(overlap)})，高优放行；请 dev-feature 择机 rebase。",
            )
        return {"decision": decision, "overlap": overlap, "error_code": err_code.value if err_code else None}

    # --- Unauthorized closure guard (sole source: SQLite issue_closures) ---
    async def audit_and_reopen_unauthorized_closure(self, proj: ProjectConfig, issue_id: int) -> bool:
        """Reopen an Issue closed outside gateway SQLite issue_closures authorization."""
        if is_closure_authorized(self.store.has_issue_closure(proj.project_id, issue_id)):
            return False
        self._audit("unauthorized_closure_reopen", project=proj.project_id, issue_id=issue_id)
        await self.github.areopen_issue(proj.repo, issue_id)
        await self.github.aadd_labels(proj.repo, issue_id, ["stage:in-staging"])
        await self.github.acomment_issue(
            proj.repo,
            issue_id,
            "检测到未经网关 `issue_closures` 授权的关单事件，已自动重开并恢复 `stage:in-staging`。",
        )
        self._enqueue_tg_alert(proj, f"告警：#{issue_id} 被未授权关闭，已自动重开并恢复 stage:in-staging。")
        return True

    # --- Domain-glob signoff invalidation ---
    def sync_signoff_invalidation(
        self,
        proj: ProjectConfig,
        issue_id: int,
        base_sha: str,
        target_sha: str,
    ) -> list[str]:
        """Invalidate trusted signoffs whose domain globs overlap git diff base..target."""
        changed = get_changed_files(proj.local_path, base_sha, target_sha)
        signoffs = self.store.get_signoffs(proj.project_id, issue_id)
        invalidated = evaluate_signoff_invalidation(
            signoffs,
            changed,
            proj.ui_globs,
            proj.arch_globs,
            security_globs=proj.security_globs,
            has_issue_code_change=bool(changed),
        )
        for role_id in invalidated:
            existing = signoffs.get(role_id)
            if existing is None:
                continue
            self.store.upsert_signoff(
                SignoffRecord(
                    project_id=proj.project_id,
                    issue_id=issue_id,
                    role_id=role_id,
                    task_id=existing.task_id,
                    deploy_sha=existing.deploy_sha,
                    status=SignoffStatus.STALE,
                    generation=existing.generation,
                )
            )
            label = ROLE_SIGNOFF_LABELS.get(role_id)
            if label:
                self.store.enqueue_outbox(
                    "github",
                    "remove_label",
                    {"project_id": proj.project_id, "repo": proj.repo, "issue_id": issue_id, "labels": [label]},
                )
            self._enqueue_tg_alert(
                proj,
                f"ERR_SIGNOFF_INVALIDATED: #{issue_id} 命中变更域，"
                f"已撤销 {label or role_id}（STALE），请 @{role_id} 复核。",
            )
        return invalidated

    # --- IPC bridge handler ---
    async def handle_bridge_request(self, req: dict[str, Any]) -> dict[str, Any]:
        action = req["action"]
        if action == "status":
            pid = req.get("project")
            last_green = self.store.get_project_cursor(pid)["last_green_sha"] if pid else None
            paused_val = self.is_project_paused(pid) if pid else self.paused
            return ok_envelope(
                {
                    "paused": paused_val,
                    "agyHealth": self.last_agy_health,
                    "activeTasks": self.store.count_active_tasks(),
                    "lastGreenSha": last_green,
                }
            ).to_dict()

        if action == "inbox":
            items = self.store.list_inbox(
                req["project"],
                issue_id=req.get("issue"),
                unread_only=bool(req.get("unreadOnly", False)),
                mark_read=bool(req.get("markRead", False)),
            )
            return ok_envelope({"items": items}).to_dict()

        if action == "wait":
            task_id = req["taskId"]
            timeout = int(req.get("timeout", 180))
            task = self.store.get_task(task_id)
            if task is None:
                return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, f"unknown taskId: {task_id}").to_dict()
            if task["status"] not in ("QUEUED", "RUNNING"):
                return ok_envelope(
                    {
                        "taskId": task_id,
                        "fromRole": task["to_role"],
                        "status": task["status"],
                        "result": task["result"],
                    }
                ).to_dict()
            evt = self._get_task_event(task_id)
            try:
                await asyncio.wait_for(evt.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                # WAIT_TIMEOUT must NOT cancel the background task (G0-2 / FLOWS-AND-STATES 5).
                return error_envelope(
                    ErrorCode.ERR_TIMEOUT,
                    f"bridge wait timed out after {timeout}s; task continues in background",
                    retryable=True,
                    details={"timeoutKind": "WAIT_TIMEOUT", "taskId": task_id},
                ).to_dict()
            done = self.store.get_task(task_id) or {}
            return ok_envelope(
                {
                    "taskId": task_id,
                    "fromRole": done.get("to_role"),
                    "status": done.get("status"),
                    "result": done.get("result"),
                }
            ).to_dict()

        # action == "send"
        proj = self.projects.get(req["project"])
        if proj is None:
            return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, f"unknown project: {req['project']}").to_dict()
        idem_key = req["idempotencyKey"]
        req_hash = compute_request_hash(
            {
                "project": req["project"],
                "issue": req["issue"],
                "to": req["to"],
                "mode": req["mode"],
                "message": req["message"],
                "artifacts": req.get("artifacts", []),
            }
        )
        claim = self.store.claim_idempotency_key(idem_key, req_hash)
        if claim["action"] == "CONFLICT":
            return error_envelope(
                ErrorCode.ERR_CONTRACT_INVALID, "idempotency key reused with different payload"
            ).to_dict()
        if claim["action"] == "FAILED_TERMINAL":
            if claim.get("response"):
                return claim["response"]
            return error_envelope(
                ErrorCode.ERR_CONTRACT_INVALID, "previous request failed terminally"
            ).to_dict()
        if claim["action"] == "REPLAY" and claim["response"]:
            return claim["response"]
        if claim["action"] == "IN_FLIGHT":
            return error_envelope(
                ErrorCode.ERR_LOCK_BUSY, "duplicate request still in flight", details={"taskId": claim["task_id"]}
            ).to_dict()

        task_id = self.store.create_task(
            project_id=proj.project_id,
            issue_id=req["issue"],
            from_role="dev-feature",
            to_role=req["to"],
            mode=req["mode"],
            payload={"message": req["message"], "artifacts": req.get("artifacts", [])},
        )
        self.store.complete_idempotency_key(idem_key, IdemState.IN_PROGRESS, task_id=task_id)
        bg = asyncio.create_task(
            self.execute_task(
                proj, task_id, req["to"], req["issue"], req["message"], idem_key=idem_key, mirror_to_tg=True
            )
        )
        self._background_tasks.add(bg)
        bg.add_done_callback(self._background_tasks.discard)
        resp = ok_envelope(
            {
                "taskId": task_id,
                "mode": req["mode"],
                "status": "QUEUED",
                "sessionState": "FRESH",
            }
        ).to_dict()
        return resp

    def _load_role_pack(self, role_id: str) -> dict[str, Any]:
        """Load persona.md plus optional playbook.md, contract.yaml, and tools.yaml."""
        rdir = self.roles_dir / role_id
        persona_file = rdir / "persona.md"
        playbook_file = rdir / "playbook.md"
        catalog_index = rdir / "catalog" / "INDEX.md"
        contract_file = rdir / "contract.yaml"
        tools_file = rdir / "tools.yaml"

        persona_text = persona_file.read_text(encoding="utf-8") if persona_file.is_file() else f"Role: {role_id}"
        playbook_text = playbook_file.read_text(encoding="utf-8") if playbook_file.is_file() else ""
        catalog_dir = str((rdir / "catalog").resolve()) if catalog_index.is_file() else None

        contract_data: dict[str, Any] = {}
        if contract_file.is_file():
            loaded = yaml.safe_load(contract_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                contract_data = loaded

        tools_data: dict[str, Any] = {}
        if tools_file.is_file():
            loaded = yaml.safe_load(tools_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                tools_data = loaded

        raw_effort = str(tools_data.get("effort", "medium")).strip().lower()
        effort = raw_effort if raw_effort in _VALID_EFFORTS else "medium"

        raw_timeout = tools_data.get("timeout_sec")
        timeout_sec = (
            raw_timeout
            if isinstance(raw_timeout, int) and not isinstance(raw_timeout, bool) and raw_timeout > 0
            else 300
        )

        raw_turns = tools_data.get("max_turns_before_restart")
        max_turns = (
            raw_turns if isinstance(raw_turns, int) and not isinstance(raw_turns, bool) and raw_turns > 0 else 12
        )

        raw_mode = str(tools_data.get("agy_mode", "")).strip()
        agy_mode = raw_mode if raw_mode in _VALID_AGY_MODES else ""

        raw_model = tools_data.get("model")
        model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None

        raw_mcp = tools_data.get("allowed_mcp")
        allowed_mcp = (
            tuple(str(x) for x in raw_mcp if isinstance(x, str) and x.strip())
            if isinstance(raw_mcp, list)
            else ()
        )

        raw_cli = tools_data.get("allowed_cli")
        allowed_cli = (
            tuple(str(x) for x in raw_cli if isinstance(x, str) and x.strip())
            if isinstance(raw_cli, list)
            else ()
        )

        allow_kb_ask = bool(tools_data["allow_kb_ask"]) if isinstance(tools_data.get("allow_kb_ask"), bool) else True
        ignore_global = (
            bool(tools_data["ignore_global_eng_rules"])
            if isinstance(tools_data.get("ignore_global_eng_rules"), bool)
            else False
        )

        parts = [f"Role={role_id}"]
        outputs = contract_data.get("outputs")
        if isinstance(outputs, list) and outputs:
            parts.append(f"Outputs={','.join(str(x) for x in outputs)}")
        forbidden = contract_data.get("forbidden_actions")
        if isinstance(forbidden, list) and forbidden:
            parts.append(f"Forbidden={','.join(str(x) for x in forbidden)}")

        return {
            "persona_text": persona_text,
            "playbook_text": playbook_text,
            "catalog_dir": catalog_dir,
            "contract_summary": " | ".join(parts),
            "effort": effort,
            "timeout_sec": timeout_sec,
            "max_turns": max_turns,
            "agy_mode": agy_mode,
            "model": model,
            "allowed_mcp": allowed_mcp,
            "allowed_cli": allowed_cli,
            "allow_kb_ask": allow_kb_ask,
            "ignore_global_eng_rules": ignore_global,
        }

    # --- Execute role task with Guards 4 & 5 ---
    async def execute_task(
        self,
        proj: ProjectConfig,
        task_id: str,
        role_id: str,
        issue_id: int,
        message: str,
        *,
        mode: str = "plan",
        generation: int = 0,
        deploy_sha: str | None = None,
        issue_labels: frozenset[str] = frozenset(),
        idem_key: str | None = None,
        report_path: str | Path | None = None,
        changed_files: list[str] | None = None,
        pr_body: str | None = None,
        test_exit_code: int | None = None,
        diff_text: str | None = None,
        artifact_index_yaml: str = "{}",
        cwd_override: str | Path | None = None,
        mirror_to_tg: bool = False,
        reply_thread_id: int | None = None,
    ) -> dict[str, Any]:
        evt = self._get_task_event(task_id)
        pair_key = f"{role_id}:developer"
        circuit = self.store.get_circuit(proj.project_id, issue_id, pair_key)
        if circuit.get("is_open"):
            self.store.complete_task(task_id, TaskStatus.BLOCKED, error_code=ErrorCode.ERR_CIRCUIT_OPEN)
            if idem_key:
                self.store.complete_idempotency_key(idem_key, IdemState.FAILED_TERMINAL)
            self._enqueue_tg_alert(
                proj,
                f"ERR_CIRCUIT_OPEN: #{issue_id} ({pair_key}) 已达 2 轮熔断，请 owner /approve 裁决。",
                thread_id=reply_thread_id,
            )
            evt.set()
            return {"ok": False, "error_code": ErrorCode.ERR_CIRCUIT_OPEN.value}

        async with self._semaphore:
            if not self.store.try_mark_task_running(task_id):
                self.store.complete_task(task_id, TaskStatus.BLOCKED, error_code=ErrorCode.ERR_LOCK_BUSY)
                evt.set()
                return {"ok": False, "error_code": ErrorCode.ERR_LOCK_BUSY.value}

            pack = self._load_role_pack(role_id)
            effective_mode = "plan" if (mode == "plan" or pack["agy_mode"] == "plan") else mode
            sess = self.store.get_session(proj.project_id, issue_id, role_id)
            conv_id: str | None = sess["conversation_id"] if sess and sess["status"] == "ACTIVE" else None
            turn_count = int(sess["turn_count"]) if sess else 0
            if (
                evaluate_session_rotation(
                    turn_count,
                    soft_limit=pack["max_turns"],
                    hard_limit=max(pack["max_turns"] + 3, 15),
                )
                != "KEEP"
            ):
                self.store.upsert_session(proj.project_id, issue_id, role_id, None, 0, "RETIRED")
                conv_id = None
                turn_count = 0

            workdir = Path(cwd_override) if cwd_override is not None else Path(proj.local_path)
            constraints_file = workdir / "CONSTRAINTS.md"
            constraints_text = constraints_file.read_text(encoding="utf-8") if constraints_file.is_file() else ""
            sandbox_dir = create_sandbox_dir(self.sandbox_root, task_id)
            try:
                prompt = assemble_role_prompt(
                    persona_text=pack["persona_text"],
                    constraints_text=constraints_text,
                    artifact_index_yaml=artifact_index_yaml,
                    trigger_message=message,
                    contract_summary=pack["contract_summary"],
                    issue_id=issue_id,
                    deploy_sha=deploy_sha,
                    playbook_text=pack["playbook_text"],
                    catalog_dir=pack["catalog_dir"],
                    allowed_mcp=pack["allowed_mcp"],
                    allowed_cli=pack["allowed_cli"],
                    allow_kb_ask=pack["allow_kb_ask"],
                    ignore_global_eng_rules=pack["ignore_global_eng_rules"],
                )
                run_res = await self.agy_runner.arun_role(
                    prompt,
                    self.schema_path,
                    cwd=workdir,
                    empty_gh_config_dir=sandbox_dir,
                    mode=effective_mode,
                    effort=pack["effort"],
                    timeout_sec=pack["timeout_sec"],
                    model=pack["model"],
                    conversation_id=conv_id,
                    on_start=lambda fp: self.store.update_task_fingerprint(task_id, fp),
                )
            finally:
                cleanup_sandbox_dir(sandbox_dir, self.sandbox_root, task_id)

            if not run_res.get("ok"):
                err_str = str(run_res.get("error_code") or ErrorCode.ERR_AGY_OFFLINE.value)
                self.store.complete_task(task_id, TaskStatus.BLOCKED, error_code=err_str)
                if idem_key:
                    self.store.complete_idempotency_key(idem_key, IdemState.FAILED_RETRYABLE)
                if err_str in (ErrorCode.ERR_AGY_OFFLINE.value, ErrorCode.ERR_QUOTA_EXCEEDED.value):
                    self.last_agy_health = {"ok": False, "error_code": err_str, "checked_at": int(time.time())}
                    self._enqueue_tg_alert(
                        proj,
                        f"{err_str}: 角色 {role_id} 执行失败，已暂停受影响任务。可用 /retry 或 /fallback 处理。",
                        thread_id=reply_thread_id,
                    )
                evt.set()
                return run_res

            # Validate structured role output (Fail-Closed)
            parsed_res, val_err, val_msg = validate_role_result(run_res["structured_output"])
            if val_err is not None or parsed_res is None:
                self.store.complete_task(task_id, TaskStatus.FAIL, error_code=ErrorCode.ERR_CONTRACT_INVALID)
                if idem_key:
                    self.store.complete_idempotency_key(idem_key, IdemState.FAILED_TERMINAL)
                evt.set()
                return {"ok": False, "error_code": ErrorCode.ERR_CONTRACT_INVALID.value, "message": val_msg}

            # Mandatory role check.py gate (C02)
            check_script = self.roles_dir / role_id / "check.py"
            if check_script.exists():
                res_file = create_sandbox_dir(self.sandbox_root, f"{task_id}-chk")
                try:
                    rj = res_file / "result.json"
                    rj.write_text(json.dumps(run_res["structured_output"]), encoding="utf-8")
                    if self._check_runner is not None:
                        chk = self._check_runner(check_script, rj, workdir)
                    else:
                        cmd_args = [
                            sys.executable,
                            str(check_script),
                            "--result",
                            str(rj),
                            "--workspace",
                            str(workdir),
                        ]
                        if role_id == RoleId.QA.value:
                            resolved_report: Path | None = Path(report_path) if report_path else None
                            if resolved_report is None:
                                for art in parsed_res.artifacts:
                                    if art.lower().endswith((".json", ".xml")):
                                        cand = (workdir / art).resolve()
                                        if cand.is_relative_to(workdir.resolve()) and cand.is_file():
                                            resolved_report = cand
                                            break
                            if resolved_report is not None:
                                cmd_args.extend(["--report", str(resolved_report)])
                            if diff_text is not None:
                                diff_file = res_file / "test.diff"
                                diff_file.write_text(diff_text, encoding="utf-8")
                                cmd_args.extend(["--diff", str(diff_file)])
                        elif role_id in (RoleId.ARCHITECT.value, RoleId.SECURITY.value):
                            cf_file = res_file / "changed_files.txt"
                            cf_file.write_text("\n".join(changed_files or []), encoding="utf-8")
                            cmd_args.extend(["--changed-files", str(cf_file)])
                        elif role_id == RoleId.DEV_HOTFIX.value:
                            pr_file = res_file / "pr_body.md"
                            pr_file.write_text(pr_body or "", encoding="utf-8")
                            cmd_args.extend(
                                [
                                    "--pr-body",
                                    str(pr_file),
                                    "--test-exit-code",
                                    str(0 if test_exit_code is None else test_exit_code),
                                ]
                            )
                        chk = await asyncio.to_thread(
                            subprocess.run,
                            cmd_args,
                            capture_output=True,
                            text=True,
                            shell=False,
                            check=False,
                        )
                finally:
                    cleanup_sandbox_dir(res_file, self.sandbox_root, f"{task_id}-chk")
                if chk.returncode != 0:
                    self.store.complete_task(
                        task_id,
                        TaskStatus.FAIL,
                        result={"checkError": redact_secrets(chk.stdout or chk.stderr)},
                        error_code=ErrorCode.ERR_CONTRACT_INVALID,
                    )
                    if idem_key:
                        self.store.complete_idempotency_key(idem_key, IdemState.FAILED_TERMINAL)
                    evt.set()
                    return {"ok": False, "error_code": ErrorCode.ERR_CONTRACT_INVALID.value}

            new_conv = run_res.get("conversation_id") or conv_id
            self.store.upsert_session(proj.project_id, issue_id, role_id, new_conv, turn_count + 1, "ACTIVE")

            # Update circuit breaker
            outcome = (
                "PASS"
                if parsed_res.status.value == "PASS"
                else ("FAIL" if parsed_res.status.value == "FAIL" else "OTHER")
            )
            new_cb = evaluate_circuit_event(int(circuit["round_count"]), outcome=outcome, summary=parsed_res.summary)
            self.store.save_circuit(
                proj.project_id, issue_id, pair_key, new_cb.round_count, new_cb.is_open, new_cb.last_summary
            )
            if new_cb.is_open:
                self._enqueue_tg_alert(
                    proj,
                    f"ERR_CIRCUIT_OPEN: #{issue_id} ({pair_key}) 连续 2 轮阻断，等待 owner /approve。",
                    thread_id=reply_thread_id,
                )

            if parsed_res.checklist_items:
                self.store.upsert_checklist_items(
                    proj.project_id,
                    issue_id,
                    [
                        {
                            "item_id": item.item_id,
                            "prefix": item.prefix,
                            "checked": item.checked,
                            "text": item.text,
                        }
                        for item in parsed_res.checklist_items
                    ],
                )

            # Persist trusted signoff & outbox event atomically when granted (only signoff-bearing roles)
            if (
                parsed_res.signoff_action == SignoffAction.GRANT
                and role_id in ROLE_SIGNOFF_LABELS
                and parsed_res.status.value == "PASS"
                and deploy_sha
            ):
                rec = SignoffRecord(
                    project_id=proj.project_id,
                    issue_id=issue_id,
                    role_id=role_id,
                    task_id=task_id,
                    deploy_sha=deploy_sha,
                    status=SignoffStatus.PASS,
                    generation=generation,
                )
                self.store.upsert_signoff(rec)
                signoff_label = ROLE_SIGNOFF_LABELS.get(role_id)
                if signoff_label:
                    self.store.enqueue_outbox(
                        "github",
                        "add_label",
                        {
                            "project_id": proj.project_id,
                            "repo": proj.repo,
                            "issue_id": issue_id,
                            "labels": [signoff_label],
                            "role_id": role_id,
                            "generation": generation,
                        },
                    )
                self.store.enqueue_outbox(
                    "github",
                    "comment",
                    {
                        "project_id": proj.project_id,
                        "repo": proj.repo,
                        "issue_id": issue_id,
                        "role_id": role_id,
                        "deploy_sha": deploy_sha,
                        "generation": generation,
                        "body": format_signoff_marker(role_id, deploy_sha, "PASS"),
                    },
                )
            elif parsed_res.signoff_action == SignoffAction.REQUEST_CLOSE and role_id == RoleId.QA.value:
                decision = evaluate_transition(
                    IssueSnapshot(
                        proj.project_id, issue_id, issue_labels, deploy_sha=deploy_sha, generation=generation
                    ),
                    TransitionEvent(
                        "qa_close",
                        role_id,
                        target_sha=deploy_sha,
                        task_generation=generation,
                        trusted_signoffs=self.store.get_signoffs(proj.project_id, issue_id),
                        unchecked_items=tuple(self.store.get_unchecked_checklists(proj.project_id, issue_id)),
                    ),
                )
                if decision.allowed:
                    self.store.record_issue_closure(proj.project_id, issue_id, CloseReason.QA_PASS, task_id=task_id)
                    self.store.enqueue_outbox(
                        "github",
                        "add_label",
                        {
                            "project_id": proj.project_id,
                            "repo": proj.repo,
                            "issue_id": issue_id,
                            "labels": ["status:ready-for-prod"],
                            "generation": generation,
                            "require_closure": True,
                        },
                    )
                    self.store.enqueue_outbox(
                        "github",
                        "close_issue",
                        {
                            "project_id": proj.project_id,
                            "repo": proj.repo,
                            "issue_id": issue_id,
                            "generation": generation,
                            "deploy_sha": deploy_sha,
                        },
                    )
                else:
                    self.store.complete_task(task_id, TaskStatus.FAIL, error_code=decision.error_code)
                    if idem_key:
                        self.store.complete_idempotency_key(idem_key, IdemState.FAILED_TERMINAL)
                    evt.set()
                    return {
                        "ok": False,
                        "error_code": decision.error_code.value if decision.error_code else "ERR_SIGNOFF_MISSING",
                    }

            final_status = TaskStatus(parsed_res.status.value)
            if mirror_to_tg:
                art_str = ", ".join(parsed_res.artifacts[:3]) if parsed_res.artifacts else "N/A"
                formatted = self.telegram.format_role_message(
                    role_id,
                    f"#{issue_id} {final_status.value}\n产物：{art_str}\n摘要：{parsed_res.summary}",
                )
                self._enqueue_tg_alert(proj, formatted, thread_id=reply_thread_id)
            self.store.complete_task(task_id, final_status, result=run_res["structured_output"])
            if idem_key:
                self.store.complete_idempotency_key(
                    idem_key,
                    IdemState.SUCCEEDED,
                    response=ok_envelope({"taskId": task_id, "status": final_status.value}).to_dict(),
                )
            evt.set()
            return {"ok": True, "task_id": task_id, "status": final_status.value}

    # --- Outbox worker with secondary verification before signoff/closure mutations ---
    async def flush_outbox_once(self, *, max_attempts: int = 5) -> dict[str, int]:
        sent = 0
        skipped = 0
        retried = 0
        dead = 0
        for ev in self.store.fetch_due_outbox():
            eid = int(ev["event_id"])
            target = str(ev["target"])
            action = str(ev["action"])
            payload = ev["payload"]
            try:
                if target == "telegram" and action == "send_message":
                    await self.telegram.asend_message(
                        int(payload["chat_id"]),
                        str(payload["text"]),
                        thread_id=payload.get("thread_id"),
                        disable_notification=bool(payload.get("disable_notification", False)),
                        parse_mode=payload.get("parse_mode"),
                        disable_web_page_preview=bool(payload.get("disable_web_page_preview", False)),
                        reply_markup=payload.get("reply_markup"),
                    )
                    self.store.mark_outbox_sent(eid)
                    sent += 1
                elif target == "telegram" and action == "set_reaction":
                    try:
                        await self.telegram.aset_message_reaction(
                            int(payload["chat_id"]),
                            int(payload["message_id"]),
                            str(payload["emoji"]),
                        )
                    except RuntimeError:
                        pass
                    self.store.mark_outbox_sent(eid)
                    sent += 1
                elif target == "telegram" and action == "edit_reply_markup":
                    try:
                        await self.telegram.aedit_message_reply_markup(
                            int(payload["chat_id"]),
                            int(payload["message_id"]),
                            payload.get("reply_markup"),
                        )
                    except RuntimeError:
                        pass
                    self.store.mark_outbox_sent(eid)
                    sent += 1
                elif target == "telegram" and action == "upsert_pinned_dashboard":
                    chat_id = int(payload["chat_id"])
                    board_kind = str(payload["board_kind"])
                    tid = payload.get("thread_id")
                    text = str(payload["text"])
                    bhash = str(payload["business_hash"])
                    parse_mode = payload.get("parse_mode")
                    disable_preview = bool(payload.get("disable_web_page_preview", True))
                    reply_markup = payload.get("reply_markup")
                    now_ts = int(payload.get("now_ts") or time.time())
                    existing = self.store.get_pinned_dashboard(chat_id, board_kind)
                    force_refresh = bool(payload.get("force", False))
                    if existing is not None and not force_refresh and str(existing["business_hash"]) == bhash:
                        self.store.mark_outbox_sent(eid)
                        skipped += 1
                        continue
                    same_target = existing is not None and existing.get("thread_id") == tid
                    msg_id: int
                    recreated = False
                    if same_target and existing is not None:
                        try:
                            res = await self.telegram.aedit_message_text(
                                chat_id,
                                int(existing["message_id"]),
                                text,
                                parse_mode=parse_mode,
                                disable_web_page_preview=disable_preview,
                                reply_markup=reply_markup,
                            )
                            msg_id = int(res.get("message_id", existing["message_id"]))
                        except RuntimeError as exc:
                            err_l = str(exc).lower()
                            if "message to edit not found" in err_l or "message_id_invalid" in err_l:
                                created = await self.telegram.asend_message(
                                    chat_id,
                                    text,
                                    thread_id=tid,
                                    disable_notification=True,
                                    parse_mode=parse_mode,
                                    disable_web_page_preview=disable_preview,
                                    reply_markup=reply_markup,
                                )
                                msg_id = int(created["message_id"])
                                recreated = True
                            else:
                                raise
                    else:
                        created = await self.telegram.asend_message(
                            chat_id,
                            text,
                            thread_id=tid,
                            disable_notification=True,
                            parse_mode=parse_mode,
                            disable_web_page_preview=disable_preview,
                            reply_markup=reply_markup,
                        )
                        msg_id = int(created["message_id"])
                        recreated = True
                    if recreated:
                        try:
                            await self.telegram.apin_chat_message(chat_id, msg_id, disable_notification=True)
                        except RuntimeError:
                            pass
                    self.store.upsert_pinned_dashboard(
                        chat_id, board_kind, tid, msg_id, bhash, last_edited_at=now_ts
                    )
                    self.store.mark_outbox_sent(eid)
                    sent += 1
                elif target == "telegram" and action == "upsert_status_card":
                    pid = str(payload["project_id"])
                    issue_id = int(payload["issue_id"])
                    chat_id = int(payload["chat_id"])
                    tid = payload.get("thread_id")
                    text = str(payload["text"])
                    text_hash = str(payload["text_hash"])
                    existing = self.store.get_tg_status_card(pid, issue_id)
                    if existing is not None and str(existing["last_text_hash"]) == text_hash:
                        self.store.mark_outbox_sent(eid)
                        skipped += 1
                        continue
                    msg_id: int | None = None
                    same_target = (
                        existing is not None
                        and int(existing["chat_id"]) == chat_id
                        and existing.get("thread_id") == tid
                    )
                    if same_target and existing is not None:
                        try:
                            res = await self.telegram.aedit_message_text(chat_id, int(existing["message_id"]), text)
                            msg_id = int(res.get("message_id", existing["message_id"]))
                        except RuntimeError as exc:
                            err_l = str(exc).lower()
                            if "message to edit not found" in err_l or "message_id_invalid" in err_l:
                                created = await self.telegram.asend_message(
                                    chat_id,
                                    text,
                                    thread_id=tid,
                                    disable_notification=True,
                                )
                                msg_id = int(created["message_id"])
                            else:
                                raise
                    else:
                        created = await self.telegram.asend_message(
                            chat_id,
                            text,
                            thread_id=tid,
                            disable_notification=True,
                        )
                        msg_id = int(created["message_id"])
                    self.store.upsert_tg_status_card(pid, issue_id, chat_id, tid, msg_id, text_hash)
                    self.store.mark_outbox_sent(eid)
                    sent += 1
                elif target == "github":
                    pid = payload.get("project_id")
                    issue_id = int(payload["issue_id"])
                    if action == "comment" and "generation" in payload and pid:
                        cursor = self.store.get_project_cursor(pid)
                        if int(payload["generation"]) != int(cursor["current_generation"]):
                            self.store.mark_outbox_sent(eid)
                            skipped += 1
                            continue
                        sigs = self.store.get_signoffs(pid, issue_id)
                        role_sig = sigs.get(payload.get("role_id", ""))
                        if role_sig is None or role_sig.status != SignoffStatus.PASS:
                            self.store.mark_outbox_sent(eid)
                            skipped += 1
                            continue
                        await self.github.acomment_issue(payload["repo"], issue_id, payload["body"])
                    elif action == "close_issue" and pid:
                        if not self.store.has_issue_closure(pid, issue_id):
                            self.store.mark_outbox_sent(eid)
                            skipped += 1
                            continue
                        if "generation" in payload:
                            cursor = self.store.get_project_cursor(pid)
                            if int(payload["generation"]) != int(cursor["current_generation"]):
                                self.store.mark_outbox_sent(eid)
                                skipped += 1
                                continue
                        await self.github.aclose_issue(payload["repo"], issue_id)
                    elif action == "add_label":
                        if pid and "generation" in payload:
                            cursor = self.store.get_project_cursor(pid)
                            if int(payload["generation"]) != int(cursor["current_generation"]):
                                self.store.mark_outbox_sent(eid)
                                skipped += 1
                                continue
                        if pid and payload.get("role_id"):
                            sigs = self.store.get_signoffs(pid, issue_id)
                            role_sig = sigs.get(str(payload["role_id"]))
                            if role_sig is None or role_sig.status != SignoffStatus.PASS:
                                self.store.mark_outbox_sent(eid)
                                skipped += 1
                                continue
                        if pid and payload.get("require_closure"):
                            if not self.store.has_issue_closure(pid, issue_id):
                                self.store.mark_outbox_sent(eid)
                                skipped += 1
                                continue
                        await self.github.aadd_labels(payload["repo"], issue_id, payload["labels"])
                    elif action == "remove_label":
                        await self.github.aremove_labels(payload["repo"], issue_id, payload["labels"])
                    elif action == "create_issue":
                        await self.github.acreate_issue(
                            payload["repo"],
                            payload["title"],
                            payload["body"],
                            payload.get("labels", ()),
                        )
                    elif action == "comment":
                        await self.github.acomment_issue(payload["repo"], issue_id, payload["body"])
                    self.store.mark_outbox_sent(eid)
                    sent += 1
                else:
                    self.store.mark_outbox_sent(eid)
                    skipped += 1
            except Exception as exc:
                state = self.store.mark_outbox_retry_or_dead(
                    eid,
                    redact_secrets(str(exc)),
                    max_attempts=max_attempts,
                )
                if state == "DEAD":
                    dead += 1
                    pid = payload.get("project_id")
                    proj = self.projects.get(pid) if pid else next(iter(self.projects.values()), None)
                    if proj is not None and target != "telegram":
                        self._enqueue_tg_alert(
                            proj, f"OUTBOX DEAD: event={eid} action={action} 超过最大重试次数，请 owner 核对。"
                        )
                else:
                    retried += 1
        return {"sent": sent, "skipped": skipped, "retried": retried, "dead": dead}
