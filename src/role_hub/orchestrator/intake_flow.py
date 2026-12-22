"""Phase 2 orchestrator: @product debounce, multi-repo --add-dir analysis, resumable issues, Topics."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from role_hub.adapters.agy_runner import inspect_live_process, kill_process_group
from role_hub.adapters.git_worktree import aget_dirty_files, cleanup_sandbox_dir, create_sandbox_dir
from role_hub.core.intake import (
    VOICE_UNSUPPORTED_REPLY,
    format_clarify_question_html_card,
    format_intake_preview_html_card,
    format_intake_progress_html_card,
    is_voice_only_message,
    parse_intake_analysis,
    should_coalesce_message,
    validate_intake_plan,
)
from role_hub.core.media_cards import format_intake_answer_html_card
from role_hub.core.models import ROLE_DISPLAY_NAMES, ErrorCode, error_envelope, ok_envelope
from role_hub.core.parsers import redact_secrets
from role_hub.orchestrator import intake_issues


class IntakeController:
    """Coordinates debounced @product intake, resumable cross-repo creation, and Topic lifecycle."""

    def __init__(
        self,
        dispatcher: Any,
        *,
        debounce_sec: float = 4.0,
        progress_delay_sec: float = 8.0,
        progress_interval_sec: float = 10.0,
        dirty_check_timeout_sec: float = 3.0,
    ) -> None:
        self._d = dispatcher
        self.debounce_sec = max(0.0, float(debounce_sec))
        self.progress_delay_sec = max(0.01, float(progress_delay_sec))
        self.progress_interval_sec = max(0.05, float(progress_interval_sec))
        self.dirty_check_timeout_sec = max(0.1, float(dirty_check_timeout_sec))
        self._pending: dict[tuple[int, int | None, int], dict[str, Any]] = {}
        self._running: dict[str, dict[str, Any]] = {}

    def _collect_owner_projects(self, chat_projs: list[Any], owner_id: int) -> list[Any]:
        return [p for p in chat_projs if owner_id in p.owner_tg_ids]

    def _append_attachments(self, batch: dict[str, Any], parsed: dict[str, Any]) -> None:
        if parsed.get("photo_file_id"):
            batch["attachments"].append({"kind": "photo", "file_id": str(parsed["photo_file_id"])})
        doc = parsed.get("document")
        if isinstance(doc, dict) and doc.get("file_id"):
            batch["attachments"].append({"kind": "document", **doc})

    async def _reply_voice_unsupported(self, chat_id: int, thread_id: int | None) -> None:
        self._d._enqueue_raw_tg_message(chat_id, VOICE_UNSUPPORTED_REPLY, thread_id=thread_id)

    def can_coalesce_incoming(self, parsed: dict[str, Any]) -> bool:
        """Pure check whether parsed update belongs to an active debounce window (no side effects)."""
        if parsed.get("from_is_bot"):
            return False
        key = (int(parsed["chat_id"]), parsed["thread_id"], int(parsed["from_id"]))
        batch = self._pending.get(key)
        if batch is None:
            return False
        elapsed = time.monotonic() - float(batch["last_ts"])
        return should_coalesce_message(
            anchor_user_id=int(batch["owner_id"]),
            anchor_role=str(batch["role_id"]),
            anchor_message_id=int(batch["anchor_message_id"]),
            incoming_user_id=int(parsed["from_id"]),
            incoming_text=str(parsed.get("text") or ""),
            incoming_reply_to_id=parsed.get("reply_to_message_id"),
            elapsed_sec=elapsed,
            window_sec=self.debounce_sec + 1.0,
        )

    async def coalesce_incoming(self, parsed: dict[str, Any]) -> dict[str, Any]:
        """Append an already-idempotency-claimed follow-up into the matching debounce batch."""
        chat_id = int(parsed["chat_id"])
        thread_id = parsed["thread_id"]
        from_id = int(parsed["from_id"])
        key = (chat_id, thread_id, from_id)
        batch = self._pending.get(key)
        if batch is None:
            return ok_envelope({"action": "ignore"}).to_dict()
        if is_voice_only_message(parsed):
            await self._reply_voice_unsupported(chat_id, thread_id)
            return ok_envelope({"action": "voice_unsupported"}).to_dict()
        txt = str(parsed.get("text") or "").strip()
        if txt:
            batch["texts"].append(txt)
        self._append_attachments(batch, parsed)
        batch["last_ts"] = time.monotonic()
        self._schedule_flush(key, batch)
        return ok_envelope({"action": "coalesced", "reqKey": batch["req_key"]}).to_dict()

    async def try_coalesce_incoming(
        self, parsed: dict[str, Any], *, chat_projs: list[Any]
    ) -> dict[str, Any] | None:
        if not self.can_coalesce_incoming(parsed):
            return None
        self._d.store.advance_tg_cursor(self._d.bot_id, int(parsed["update_id"]))
        return await self.coalesce_incoming(parsed)

    def _schedule_flush(self, key: tuple[int, int | None, int], batch: dict[str, Any]) -> None:
        old: asyncio.Task[Any] | None = batch.get("timer")
        if old is not None and not old.done():
            old.cancel()

        async def _wait_and_run() -> None:
            try:
                if self.debounce_sec > 0:
                    await asyncio.sleep(self.debounce_sec)
            except asyncio.CancelledError:
                return
            if self._pending.get(key) is batch:
                self._pending.pop(key, None)
            await self._run_product_analysis(batch)

        task = asyncio.create_task(_wait_and_run())
        batch["timer"] = task
        self._d._background_tasks.add(task)
        task.add_done_callback(self._d._background_tasks.discard)

    async def start_product_intake(
        self,
        parsed: dict[str, Any],
        *,
        chat_projs: list[Any],
        primary_proj: Any,
        thread_id: int | None,
    ) -> dict[str, Any]:
        """Start or debounce a @product intake session (0 Token for voice-only)."""
        chat_id = int(parsed["chat_id"])
        from_id = int(parsed["from_id"])
        self._d.store.advance_tg_cursor(self._d.bot_id, int(parsed["update_id"]))
        if is_voice_only_message(parsed):
            await self._reply_voice_unsupported(chat_id, thread_id)
            return ok_envelope({"action": "voice_unsupported"}).to_dict()

        req_key = f"req_{uuid.uuid4().hex[:10]}"
        batch: dict[str, Any] = {
            "req_key": req_key,
            "chat_id": chat_id,
            "thread_id": thread_id,
            "owner_id": from_id,
            "role_id": "product",
            "anchor_message_id": int(parsed["message_id"]),
            "primary_proj": primary_proj,
            "chat_projs": self._collect_owner_projects(chat_projs, from_id),
            "texts": [str(parsed.get("text") or "").strip()],
            "attachments": [],
            "last_ts": time.monotonic(),
            "timer": None,
        }
        self._append_attachments(batch, parsed)
        self._d._enqueue_reaction(primary_proj, int(parsed["message_id"]), "👀")
        key = (chat_id, thread_id, from_id)
        if self.debounce_sec <= 0:
            bg = asyncio.create_task(self._run_product_analysis(batch))
            self._d._background_tasks.add(bg)
            bg.add_done_callback(self._d._background_tasks.discard)
        else:
            prev = self._pending.get(key)
            if prev is not None and prev.get("timer") is not None and not prev["timer"].done():
                prev["timer"].cancel()
            self._pending[key] = batch
            self._schedule_flush(key, batch)
        return ok_envelope(
            {"action": "intake_queued", "reqKey": req_key, "project": primary_proj.project_id}
        ).to_dict()

    async def _progress_watcher(self, task_ref: str, state: dict[str, Any], proj: Any, tid: int | None) -> None:
        started = time.monotonic()
        try:
            await asyncio.sleep(self.progress_delay_sec)
            stop_aid = self._d.store.create_callback_action(
                proj.tg_chat_id, proj.project_id, "stop_task", {"task_ref": task_ref}
            )
            elapsed = int(time.monotonic() - started)
            text, markup = format_intake_progress_html_card(
                ROLE_DISPLAY_NAMES.get("product", "产品"),
                elapsed,
                {"text": "⏹ 停止", "callback_data": f"act:{stop_aid}"},
            )
            res = await self._d.telegram.asend_message(
                proj.tg_chat_id,
                text,
                thread_id=tid,
                disable_notification=True,
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=markup,
            )
            msg_id = int(res.get("message_id", 0))
            state["progress_msg_id"] = msg_id if msg_id > 0 else None
            while True:
                await asyncio.sleep(self.progress_interval_sec)
                if state["progress_msg_id"] is None:
                    return
                elapsed = int(time.monotonic() - started)
                text, markup = format_intake_progress_html_card(
                    ROLE_DISPLAY_NAMES.get("product", "产品"),
                    elapsed,
                    {"text": "⏹ 停止", "callback_data": f"act:{stop_aid}"},
                )
                try:
                    await self._d.telegram.aedit_message_text(
                        proj.tg_chat_id,
                        state["progress_msg_id"],
                        text,
                        parse_mode="HTML",
                        disable_web_page_preview=True,
                        reply_markup=markup,
                    )
                except RuntimeError:
                    pass
        except asyncio.CancelledError:
            return

    async def _run_product_analysis(self, batch: dict[str, Any]) -> dict[str, Any]:
        req_key = str(batch["req_key"])
        chat_id = int(batch["chat_id"])
        tid = batch["thread_id"]
        owner_id = int(batch["owner_id"])
        anchor_msg_id = int(batch["anchor_message_id"])
        primary_proj = batch["primary_proj"]
        owner_projs: list[Any] = list(batch["chat_projs"]) or [primary_proj]
        allowed_projects = {p.project_id: p.repo for p in owner_projs}
        raw_text = "\n".join(t for t in batch["texts"] if t).strip()
        self._d.store.upsert_intake_draft(
            req_key, chat_id, tid, owner_id, primary_proj.project_id, anchor_msg_id, raw_text, status="ANALYZING"
        )
        task_ref = f"intake:{req_key}"
        cancel_event = threading.Event()
        run_state: dict[str, Any] = {
            "cancel_event": cancel_event,
            "fingerprint": None,
            "progress_msg_id": None,
            "chat_id": chat_id,
            "owner_id": owner_id,
            "project_id": primary_proj.project_id,
        }
        self._running[task_ref] = run_state
        watcher = asyncio.create_task(self._progress_watcher(task_ref, run_state, primary_proj, tid))
        sandbox_dir = create_sandbox_dir(self._d.sandbox_root, req_key)
        try:
            att_lines: list[str] = []
            for att in batch.get("attachments", []):
                try:
                    saved = await self._d.telegram.adownload_file(str(att["file_id"]), sandbox_dir)
                    att_lines.append(f"- {att['kind']}: {saved}")
                except RuntimeError as exc:
                    att_lines.append(f"- {att['kind']} (下载失败): {redact_secrets(str(exc))}")
            prompt_parts = [
                f"用户消息：{raw_text}",
                f"可用项目：{', '.join(f'{pid}({repo})' for pid, repo in allowed_projects.items())}",
                "请做只读分析并严格输出 JSON 之一："
                "纯问答/统计/只读调研（无改动意图）→ mode=answer（填 title 与 answer，不建单）；"
                "有改动意图但缺关键决策 → mode=clarify；改动需求明确 → mode=plan。",
            ]
            if att_lines:
                prompt_parts.append("附件：\n" + "\n".join(att_lines))
            other_dirs = [p.local_path for p in owner_projs if p.project_id != primary_proj.project_id]
            project_name = primary_proj.project_board_name or None
            run_res = await self._d.agy_runner.arun_role(
                "\n\n".join(prompt_parts),
                intake_issues.resolve_intake_schema_path(self._d.schema_path),
                cwd=Path(primary_proj.local_path),
                empty_gh_config_dir=sandbox_dir,
                mode="plan",
                effort="medium",
                timeout_sec=180,
                add_dirs=other_dirs,
                project=project_name,
                cancel_event=cancel_event,
                on_start=lambda fp: run_state.__setitem__("fingerprint", fp),
            )
        finally:
            watcher.cancel()
            try:
                await watcher
            except asyncio.CancelledError:
                pass
            self._running.pop(task_ref, None)
            cleanup_sandbox_dir(sandbox_dir, self._d.sandbox_root, req_key)

        if cancel_event.is_set() or run_res.get("cancelled"):
            self._d._enqueue_reaction(primary_proj, anchor_msg_id, "❌")
            self._d.store.update_intake_draft_state(req_key, status="CANCELLED")
            return ok_envelope({"action": "cancelled", "reqKey": req_key}).to_dict()
        if not run_res.get("ok"):
            self._d._enqueue_reaction(primary_proj, anchor_msg_id, "❌")
            err = redact_secrets(str(run_res.get("message") or run_res.get("error_code") or "analysis failed"))
            self._d._enqueue_tg_alert(primary_proj, f"需求分析失败：{err[:200]}", thread_id=tid)
            return error_envelope(ErrorCode.ERR_AGY_OFFLINE, err).to_dict()

        analysis = parse_intake_analysis(run_res.get("structured_output"), fallback_project=primary_proj.project_id)
        if analysis["mode"] == "answer":
            card_html = format_intake_answer_html_card(analysis["title"], analysis["answer"])
            await self._deliver_intake_card(chat_id, tid, run_state.get("progress_msg_id"), card_html, None)
            self._d.store.update_intake_draft_state(req_key, status="ANSWERED")
            self._d._enqueue_reaction(primary_proj, anchor_msg_id, "✅")
            return ok_envelope({"action": "answer", "reqKey": req_key}).to_dict()
        if analysis["mode"] == "clarify":
            self._d.store.update_intake_draft_state(req_key, status="CLARIFYING")
            row_btns: list[dict[str, str]] = []
            for opt in analysis["options"][:3]:
                aid = self._d.store.create_callback_action(
                    chat_id,
                    primary_proj.project_id,
                    "intake_choose",
                    {"req_key": req_key, "choice": opt["value"], "thread_id": tid},
                )
                row_btns.append({"text": opt["label"], "callback_data": f"act:{aid}"})
            cancel_aid = self._d.store.create_callback_action(
                chat_id, primary_proj.project_id, "intake_cancel", {"req_key": req_key}
            )
            card_html, markup = format_clarify_question_html_card(
                analysis["title"],
                analysis["question"],
                analysis["options"],
                [row_btns, [{"text": "🗑 取消", "callback_data": f"act:{cancel_aid}"}]],
            )
            await self._deliver_intake_card(chat_id, tid, run_state.get("progress_msg_id"), card_html, markup)
            self._d._enqueue_reaction(primary_proj, anchor_msg_id, "✅")
            return ok_envelope({"action": "clarify", "reqKey": req_key}).to_dict()

        plan, plan_err = validate_intake_plan(analysis["plan"], allowed_projects)
        if plan_err is not None or plan is None:
            self._d._enqueue_reaction(primary_proj, anchor_msg_id, "❌")
            self._d._enqueue_tg_alert(primary_proj, f"拆解方案未通过校验：{plan_err}", thread_id=tid)
            return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, str(plan_err)).to_dict()

        dirty_repos = await self._check_dirty_repos(plan, owner_projs)
        main_proj = self._d.projects[plan["main_project"]]
        if main_proj.release_flow:
            plan["first_handoff_roles"] = [r for r in plan["first_handoff_roles"] if main_proj.enables_role(r)]
            if not plan["first_handoff_roles"]:
                plan["first_handoff_roles"] = ["developer"]
        c_aid = self._d.store.create_callback_action(
            chat_id, plan["main_project"], "intake_confirm", {"req_key": req_key}
        )
        e_aid = self._d.store.create_callback_action(
            chat_id, plan["main_project"], "intake_edit", {"req_key": req_key, "thread_id": tid}
        )
        x_aid = self._d.store.create_callback_action(
            chat_id, plan["main_project"], "intake_cancel", {"req_key": req_key}
        )
        buttons = [
            [
                {"text": "✅ 确认建单", "callback_data": f"act:{c_aid}"},
                {"text": "✏️ 补充修改", "callback_data": f"act:{e_aid}"},
                {"text": "🗑 取消", "callback_data": f"act:{x_aid}"},
            ]
        ]
        card_html, markup = format_intake_preview_html_card(plan, dirty_repos, buttons)
        preview_mid = await self._deliver_intake_card(chat_id, tid, run_state.get("progress_msg_id"), card_html, markup)
        self._d.store.update_intake_draft_state(
            req_key, status="PREVIEW", plan=plan, preview_message_id=preview_mid
        )
        self._d._enqueue_reaction(primary_proj, anchor_msg_id, "✅")
        return ok_envelope({"action": "preview", "reqKey": req_key, "plan": plan}).to_dict()

    async def _deliver_intake_card(
        self, chat_id: int, tid: int | None, progress_mid: int | None, html: str, markup: dict[str, Any] | None
    ) -> int | None:
        if progress_mid is not None:
            try:
                edit_mk = markup if markup is not None else {"inline_keyboard": []}
                res = await self._d.telegram.aedit_message_text(
                    chat_id, progress_mid, html, parse_mode="HTML", disable_web_page_preview=True, reply_markup=edit_mk
                )
                return int(res.get("message_id", progress_mid))
            except RuntimeError:
                pass
        created = await self._d.telegram.asend_message(
            chat_id, html, thread_id=tid, disable_notification=True, parse_mode="HTML",
            disable_web_page_preview=True, reply_markup=markup,
        )
        mid = int(created.get("message_id", 0))
        return mid if mid > 0 else None

    async def _check_dirty_repos(self, plan: dict[str, Any], owner_projs: list[Any]) -> dict[str, list[str]]:
        involved = {plan["main_project"], *(s["project_id"] for s in plan.get("sub_tasks", []))}
        proj_map = {p.project_id: p for p in owner_projs if p.project_id in involved}

        async def _probe(pid: str, p: Any) -> tuple[str, list[str]]:
            try:
                files = await asyncio.wait_for(aget_dirty_files(p.local_path), timeout=self.dirty_check_timeout_sec)
                return pid, files
            except Exception:
                return pid, []

        pairs = await asyncio.gather(*(_probe(pid, p) for pid, p in proj_map.items()))
        return {pid: files for pid, files in pairs if files}

    async def confirm_and_create_issues(
        self, req_key: str, *, chat_id: int, msg_id: int, callback_id: str, from_id: int
    ) -> dict[str, Any]:
        async with self._d.issue_creation_lock:
            return await intake_issues.confirm_and_create_issues(
                self._d, req_key, chat_id=chat_id, msg_id=msg_id, callback_id=callback_id, from_id=from_id
            )

    async def handle_intake_callback(
        self,
        act_type: str,
        proj: Any,
        parsed: dict[str, Any],
        chat_id: int,
        msg_id: int,
        callback_id: str,
        act_payload: dict[str, Any],
    ) -> dict[str, Any]:
        from_id = int(parsed["from_id"])
        if act_type == "stop_task":
            ref = str(act_payload.get("task_ref") or "")
            state = self._running.get(ref)
            if state is not None:
                if int(state["chat_id"]) != chat_id or int(state["owner_id"]) != from_id:
                    await self._d._answer_cb_safe(callback_id, "无权停止他人的任务", show_alert=True)
                    return error_envelope(ErrorCode.ERR_AUTH_DENIED, "not owner of running task").to_dict()
                state["cancel_event"].set()
                fp = state.get("fingerprint")
                state["fingerprint"] = None
                if fp is not None:
                    live = inspect_live_process(int(fp.pgid))
                    if live is not None and (
                        live.pgid == fp.pgid
                        and live.proc_start_time == fp.proc_start_time
                        and live.cmd_fingerprint == fp.cmd_fingerprint
                    ):
                        kill_process_group(int(fp.pgid))
            stopped_kb = {"inline_keyboard": [[{"text": "⏹ 已停止", "callback_data": "stopped"}]]}
            self._d.store.enqueue_outbox(
                "telegram",
                "edit_reply_markup",
                {"chat_id": chat_id, "message_id": msg_id, "reply_markup": stopped_kb},
            )
            await self._d._answer_cb_safe(callback_id, "已发送停止信号")
            return ok_envelope({"action": "stop_task", "taskRef": ref}).to_dict()

        req_key = str(act_payload.get("req_key") or "")
        if act_type == "intake_confirm":
            return await self.confirm_and_create_issues(
                req_key, chat_id=chat_id, msg_id=msg_id, callback_id=callback_id, from_id=from_id
            )
        draft = self._d.store.get_intake_draft(req_key)
        if draft is None or int(draft["chat_id"]) != chat_id:
            await self._d._answer_cb_safe(callback_id, "草稿不存在或已失效", show_alert=True)
            return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "draft missing").to_dict()
        if int(draft["owner_id"]) != from_id:
            await self._d._answer_cb_safe(callback_id, "仅需求发起人可操作该草稿", show_alert=True)
            return error_envelope(ErrorCode.ERR_AUTH_DENIED, "not owner of intake draft").to_dict()
        if act_type == "intake_cancel":
            self._d.store.update_intake_draft_state(req_key, status="CANCELLED")
            cancelled_kb = {"inline_keyboard": [[{"text": "🗑 已取消", "callback_data": "cancelled"}]]}
            self._d.store.enqueue_outbox(
                "telegram",
                "edit_reply_markup",
                {"chat_id": chat_id, "message_id": msg_id, "reply_markup": cancelled_kb},
            )
            await self._d._answer_cb_safe(callback_id, "已取消本次需求草稿")
            return ok_envelope({"action": "intake_cancel", "reqKey": req_key}).to_dict()
        if act_type == "intake_edit":
            self._d._enqueue_raw_tg_message(
                chat_id,
                "请直接 Reply 预览卡或 @产品 补充修改意见。",
                thread_id=act_payload.get("thread_id"),
            )
            await self._d._answer_cb_safe(callback_id, "已等待你补充修改")
            return ok_envelope({"action": "intake_edit", "reqKey": req_key}).to_dict()
        if act_type == "intake_choose":
            choice = str(act_payload.get("choice") or "")
            new_text = f"{draft['raw_text']}\n用户确认选择：{choice}"
            chat_projs = self._d._projects_for_chat(chat_id)
            draft_owner = int(draft["owner_id"])
            batch = {
                "req_key": req_key, "chat_id": chat_id, "thread_id": draft.get("thread_id"),
                "owner_id": draft_owner, "role_id": "product",
                "anchor_message_id": int(draft["anchor_message_id"]), "primary_proj": proj,
                "chat_projs": self._collect_owner_projects(chat_projs, draft_owner),
                "texts": [new_text], "attachments": [],
            }
            bg = asyncio.create_task(self._run_product_analysis(batch))
            self._d._background_tasks.add(bg)
            bg.add_done_callback(self._d._background_tasks.discard)
            await self._d._answer_cb_safe(callback_id, f"已选择：{choice}")
            return ok_envelope({"action": "intake_choose", "reqKey": req_key, "choice": choice}).to_dict()
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, f"unsupported intake action {act_type}").to_dict()

    async def close_issue_topic_if_any(self, project_id: str, issue_id: int) -> bool:
        return await intake_issues.close_issue_topic_if_any(self._d, project_id, issue_id)
