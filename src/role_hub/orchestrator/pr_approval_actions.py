"""Owner-confirmed PR approval actions with async live re-verification (C06, C08)."""

from __future__ import annotations

import asyncio
import subprocess
import time
from typing import Any

from role_hub.core.models import ErrorCode, error_envelope, ok_envelope
from role_hub.core.notifications import NotificationTarget
from role_hub.core.parsers import format_t4_approval_command, redact_secrets
from role_hub.core.pr_approvals import (
    MERGE_ACTION_METHODS,
    ApprovalActionKind,
    PrSnapshot,
    evaluate_pr_approvals,
)
from role_hub.orchestrator.architecture_review import approval_review_passed

CONFIRM_TTL_SEC = 60
_METHOD_LABELS: dict[str, str] = {
    "squash": "Squash",
    "merge": "Merge",
    "rebase": "Rebase",
}


def _build_markup(rows: list[list[dict[str, str]]], url: str) -> dict[str, Any]:
    keyboard = [list(row) for row in rows]
    if url:
        if not keyboard:
            keyboard.append([])
        keyboard[-1].append({"text": "🔗 查看 PR", "url": url})
    return {"inline_keyboard": keyboard}


def _edit_markup(
    dispatcher: Any, chat_id: int, msg_id: int, rows: list[list[dict[str, str]]], url: str = ""
) -> None:
    dispatcher.store.enqueue_outbox(
        "telegram",
        "edit_reply_markup",
        {
            "chat_id": chat_id,
            "message_id": msg_id,
            "reply_markup": _build_markup(rows, url),
        },
    )


def _mark_terminal(dispatcher: Any, chat_id: int, msg_id: int, label: str, url: str = "") -> None:
    _edit_markup(dispatcher, chat_id, msg_id, [[{"text": label, "callback_data": "expired"}]], url)


async def handle_pr_merge_request(
    dispatcher: Any,
    proj: Any,
    chat_id: int,
    msg_id: int,
    callback_id: str,
    from_id: int,
    act_payload: dict[str, Any],
) -> dict[str, Any]:
    """Step 1 of two-step merge confirmation (no GitHub mutation, 60s requester-bound TTL)."""
    pr_number = int(act_payload["pr_number"])
    action_name = str(act_payload.get("action") or "")
    try:
        action_kind = ApprovalActionKind(action_name)
    except ValueError:
        await dispatcher._answer_cb_safe(callback_id, "不支持的合并动作", show_alert=True)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, f"unsupported action: {action_name}").to_dict()
    method = MERGE_ACTION_METHODS.get(action_kind)
    if method is None:
        await dispatcher._answer_cb_safe(callback_id, "不支持的合并动作", show_alert=True)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, f"non-merge action: {action_name}").to_dict()

    url = str(act_payload.get("url") or f"https://github.com/{proj.repo}/pull/{pr_number}")
    bound_payload = {
        "pr_number": pr_number,
        "rule_id": str(act_payload.get("rule_id") or ""),
        "action": action_kind.value,
        "base_ref": str(act_payload.get("base_ref") or ""),
        "base_sha": str(act_payload.get("base_sha") or ""),
        "head_sha": str(act_payload.get("head_sha") or ""),
        "url": url,
        "requested_by": from_id,
    }
    confirm_aid = dispatcher.store.create_callback_action(
        chat_id, proj.project_id, "pr_merge_confirm", bound_payload, ttl_sec=CONFIRM_TTL_SEC
    )
    cancel_payload = {**bound_payload, "confirm_action_id": confirm_aid}
    cancel_aid = dispatcher.store.create_callback_action(
        chat_id, proj.project_id, "pr_merge_cancel", cancel_payload, ttl_sec=CONFIRM_TTL_SEC
    )
    label = _METHOD_LABELS[method]
    _edit_markup(
        dispatcher,
        chat_id,
        msg_id,
        [
            [{"text": f"⚠️ 确认 {label} 合并（{CONFIRM_TTL_SEC}s）", "callback_data": f"act:{confirm_aid}"}],
            [{"text": "✖️ 取消", "callback_data": f"act:{cancel_aid}"}],
        ],
        url,
    )
    await dispatcher._answer_cb_safe(callback_id, f"请在 {CONFIRM_TTL_SEC} 秒内再次点击确认 {label} 合并")
    return ok_envelope(
        {
            "action": "pr_merge_request",
            "project": proj.project_id,
            "pr": pr_number,
            "confirm_action_id": confirm_aid,
        }
    ).to_dict()


async def handle_pr_merge_cancel(
    dispatcher: Any,
    proj: Any,
    chat_id: int,
    msg_id: int,
    callback_id: str,
    act_payload: dict[str, Any],
) -> dict[str, Any]:
    """Cancel a pending two-step merge confirmation and revoke its confirm token."""
    pr_number = int(act_payload.get("pr_number") or 0)
    confirm_aid = str(act_payload.get("confirm_action_id") or "")
    revoked = bool(confirm_aid) and bool(dispatcher.store.revoke_callback_action(confirm_aid, chat_id))
    if not revoked:
        await dispatcher._answer_cb_safe(
            callback_id, "确认操作已失效或已被处理，请查看 PR 状态", show_alert=True
        )
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "confirm action not pending").to_dict()
    url = str(act_payload.get("url") or (f"https://github.com/{proj.repo}/pull/{pr_number}" if pr_number else ""))
    _mark_terminal(dispatcher, chat_id, msg_id, "✖️ 已取消合并", url)
    await dispatcher._answer_cb_safe(callback_id, "已取消合并")
    return ok_envelope(
        {
            "action": "pr_merge_cancel",
            "project": proj.project_id,
            "pr": pr_number,
            "revoked_confirm": True,
        }
    ).to_dict()


def _schedule_execution(
    dispatcher: Any,
    proj: Any,
    chat_id: int,
    msg_id: int,
    act_type: str,
    act_payload: dict[str, Any],
    from_id: int,
) -> asyncio.Task[dict[str, Any]]:
    task = asyncio.create_task(
        execute_pr_approval_action(dispatcher, proj, chat_id, msg_id, act_type, act_payload, from_id=from_id)
    )
    bg_tasks = getattr(dispatcher, "_background_tasks", None)
    if isinstance(bg_tasks, set):
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)
    return task


async def handle_pr_approval_execute(
    dispatcher: Any,
    proj: Any,
    chat_id: int,
    msg_id: int,
    callback_id: str,
    act_type: str,
    act_payload: dict[str, Any],
    *,
    from_id: int,
) -> dict[str, Any]:
    """Acknowledge TG callback immediately and run live re-verification + action asynchronously."""
    pr_number = int(act_payload["pr_number"])
    url = str(act_payload.get("url") or f"https://github.com/{proj.repo}/pull/{pr_number}")
    _edit_markup(dispatcher, chat_id, msg_id, [[{"text": "⏳ 核验执行中…", "callback_data": "working"}]], url)
    await dispatcher._answer_cb_safe(callback_id, "⏳ 正在核验 PR 状态，请稍候…")
    _schedule_execution(dispatcher, proj, chat_id, msg_id, act_type, act_payload, from_id)
    return ok_envelope(
        {"action": act_type, "status": "ACCEPTED", "project": proj.project_id, "pr": pr_number}
    ).to_dict()


def _verify_live_pr(
    proj: Any,
    snap: PrSnapshot,
    *,
    rule_id: str,
    action_kind: ApprovalActionKind,
    expected_base: str,
    expected_sha: str,
    now_ts: int,
) -> tuple[bool, str, str]:
    """Execute 6-point anti-TOCTOU verification against live GitHub PR state."""
    if snap.state != "OPEN":
        return False, "⚠️ PR 已关闭或已合并", "pr not open"
    if snap.is_draft:
        return False, "⚠️ PR 已转为 Draft", "pr is draft"
    if snap.base_ref != expected_base or snap.head_sha != expected_sha:
        return False, "⚠️ 审批目标已失效", "approval target mismatch"

    policy = proj.pr_approvals
    if not policy.enabled:
        return False, "⚠️ 策略已关闭 · 按钮失效", "pr approvals disabled"
    rule_cfg = next((r for r in policy.rules if r.enabled and r.rule_id == rule_id), None)
    if rule_cfg is None or action_kind not in rule_cfg.actions:
        return False, "⚠️ 策略已变更 · 按钮失效", "rule or action no longer allowed"

    if action_kind in MERGE_ACTION_METHODS and snap.base_ref not in policy.allowed_base_refs:
        return False, "⚠️ 目标分支不在白名单", "base ref not allowed"

    eval_res = evaluate_pr_approvals(snap, policy, now_ts=now_ts, ignore_grace_period=True)
    matched = next((m for m in eval_res.matches if m.rule_id == rule_id), None)
    if matched is None or action_kind not in matched.actions:
        return False, "⚠️ 条件已不满足", "approval rule no longer matches"

    if action_kind == ApprovalActionKind.APPROVE_T4:
        command = format_t4_approval_command(expected_base, expected_sha)
        if command is None:
            return False, "⚠️ 审批目标缺失", "invalid t4 target"
        return True, command, ""
    return True, "", ""


async def execute_pr_approval_action(
    dispatcher: Any,
    proj: Any,
    chat_id: int,
    msg_id: int,
    act_type: str,
    act_payload: dict[str, Any],
    *,
    from_id: int = 0,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Perform live GitHub re-verification and execute approve_t4 or controlled merge."""
    pr_number = int(act_payload["pr_number"])
    rule_id = str(act_payload.get("rule_id") or "")
    expected_base = str(act_payload.get("base_ref") or "")
    expected_sha = str(act_payload.get("head_sha") or "")
    fallback_url = str(act_payload.get("url") or f"https://github.com/{proj.repo}/pull/{pr_number}")
    action_name = "approve_t4" if act_type == "pr_approve_t4" else str(act_payload.get("action") or "")

    try:
        action_kind = ApprovalActionKind(action_name)
    except ValueError:
        _mark_terminal(dispatcher, chat_id, msg_id, "⚠️ 无效动作", fallback_url)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, f"invalid action: {action_name}").to_dict()

    try:
        raw_pr = await dispatcher.github.aget_pr_with_status(proj.repo, pr_number)
    except (RuntimeError, subprocess.TimeoutExpired, OSError, ValueError) as exc:
        dispatcher._audit(
            "pr_action_lookup_failed",
            project=proj.project_id,
            pr=pr_number,
            action=action_kind.value,
            error=redact_secrets(str(exc))[:160],
        )
        _mark_terminal(dispatcher, chat_id, msg_id, "⚠️ 查询失败 · 未执行", fallback_url)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "pr lookup failed").to_dict()

    snap = PrSnapshot.from_github_dict(raw_pr, repo=proj.repo)
    url = snap.url or fallback_url
    ts = int(time.time()) if now_ts is None else now_ts
    ok, detail, err_msg = _verify_live_pr(
        proj,
        snap,
        rule_id=rule_id,
        action_kind=action_kind,
        expected_base=expected_base,
        expected_sha=expected_sha,
        now_ts=ts,
    )
    if not ok:
        dispatcher._audit(
            "pr_action_rejected",
            project=proj.project_id,
            pr=pr_number,
            rule=rule_id,
            action=action_kind.value,
            user=from_id,
            reason=err_msg,
        )
        _mark_terminal(dispatcher, chat_id, msg_id, detail, url)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, err_msg).to_dict()

    if proj.requires_arch_review and (act_payload.get("base_sha") != snap.base_sha
                                      or not approval_review_passed(dispatcher, proj, raw_pr)):
        dispatcher._audit(
            "pr_action_rejected", project=proj.project_id, pr=pr_number, rule=rule_id,
            action=action_kind.value, user=from_id, reason="missing current architecture review",
        )
        _mark_terminal(dispatcher, chat_id, msg_id, "⚠️ 架构师审查失效 · 等待 AGY 复审", url)
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "missing current architecture review").to_dict()

    if action_kind == ApprovalActionKind.APPROVE_T4:
        dispatcher.store.enqueue_outbox(
            "github",
            "comment",
            {"project_id": proj.project_id, "repo": proj.repo, "issue_id": pr_number, "body": detail},
        )
        _edit_markup(
            dispatcher,
            chat_id,
            msg_id,
            [[{"text": "☑️ 已受理 T4 · 查看门禁", "url": url}]] if url else [],
            "",
        )
        dispatcher._audit(
            "pr_t4_approved",
            project=proj.project_id,
            pr=pr_number,
            user=from_id,
            base_ref=expected_base,
            head_sha=expected_sha[:12],
        )
        return ok_envelope({"action": "approve_t4", "project": proj.project_id, "pr": pr_number}).to_dict()

    method = MERGE_ACTION_METHODS[action_kind]
    method_label = _METHOD_LABELS[method]
    delete_branch = bool(proj.pr_approvals.delete_branch_on_merge and not snap.is_cross_repository)
    try:
        await dispatcher.github.amerge_pr(
            proj.repo,
            pr_number,
            method=method,
            head_sha=expected_sha,
            delete_branch=delete_branch,
        )
    except (RuntimeError, subprocess.TimeoutExpired, OSError, ValueError) as exc:
        err_text = redact_secrets(str(exc))[:180]
        try:
            recheck_raw = await dispatcher.github.aget_pr_with_status(proj.repo, pr_number)
            recheck_snap = PrSnapshot.from_github_dict(recheck_raw, repo=proj.repo)
            if recheck_snap.state == "MERGED":
                _mark_terminal(dispatcher, chat_id, msg_id, "✅ 已合并（远端确认）", url)
                dispatcher._audit(
                    "pr_merge_confirmed_after_error",
                    project=proj.project_id,
                    pr=pr_number,
                    user=from_id,
                    method=method,
                )
                return ok_envelope(
                    {"action": action_kind.value, "project": proj.project_id, "pr": pr_number, "reconciled": True}
                ).to_dict()
        except (RuntimeError, subprocess.TimeoutExpired, OSError, ValueError):
            pass
        _mark_terminal(dispatcher, chat_id, msg_id, "❌ 合并失败 · 请在 GitHub 处理", url)
        dispatcher._audit(
            "pr_merge_failed",
            project=proj.project_id,
            pr=pr_number,
            user=from_id,
            method=method,
            error=err_text,
        )
        dispatcher._enqueue_tg_alert(
            proj,
            f"⚠️【{proj.project_id} · 合并失败】PR #{pr_number} 未完成 {method_label} 合并：{err_text}",
            disable_notification=False,
            target=NotificationTarget.ANNOUNCE,
            detail_url=url or None,
        )
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, f"merge failed: {err_text}").to_dict()

    _mark_terminal(dispatcher, chat_id, msg_id, f"✅ 已 {method_label} 合并", url)
    dispatcher._audit(
        "pr_merged",
        project=proj.project_id,
        pr=pr_number,
        user=from_id,
        method=method,
        base_ref=expected_base,
        head_sha=expected_sha[:12],
        delete_branch=delete_branch,
    )
    return ok_envelope(
        {
            "action": action_kind.value,
            "project": proj.project_id,
            "pr": pr_number,
            "method": method,
            "delete_branch": delete_branch,
        }
    ).to_dict()
