"""PR approval polling helper extracted from scheduler.py."""

from __future__ import annotations

import time
from typing import Any

from role_hub.core.notifications import (
    NotificationTarget,
    format_pr_approval_card,
    format_pr_approval_html_card,
)
from role_hub.core.parsers import format_t4_approval_command
from role_hub.core.pr_approvals import (
    MERGE_ACTION_METHODS,
    ApprovalActionKind,
    ApprovalExecutionMode,
    PrSnapshot,
    can_auto_execute_approval,
    evaluate_ci_green,
    evaluate_pr_approvals,
    filter_notified_watermark,
    t4_guard_state,
    update_ready_since_map,
)
from role_hub.orchestrator import (
    architecture_remediation,
    architecture_review,
    pr_approval_auto,
    pr_waiting,
    release_authorization,
)


def _match_dedupe_key(base_key: str, raw_pr: dict[str, Any], proj: Any) -> str:
    if proj.requires_arch_review:
        return f"{base_key}:{str(raw_pr.get('baseRefOid') or '')}"
    return base_key


def _fallback_reason_text(reason: str) -> str:
    if reason.startswith("blocked_path:"):
        path = reason.split(":", 1)[1]
        return f"命中高危护栏黑名单 `{path}`，已降级为人工审批。"
    mapping = {
        "unknown_guard_result": "缺少明确的门禁结果，已暂停自动合并，请人工核查。",
        "cross_vendor_unverified": "异厂商终检未验证，已暂停自动执行，请人工处理。",
        "missing_changed_paths": "缺少不可变变更路径证据，按 Fail-Closed 降级为人工审批。",
        "t4_comment_failed": "自动评论 /t4-approve 失败，请人工处理。",
        "merge_failed": "自动合并失败，请核对 PR 状态后人工处理。",
        "pr_lookup_failed": "实时复核 PR 失败，已降级为人工审批。",
        "ignored_label": "PR 命中忽略标签，未自动放行，请人工核查。",
        "base_ref_not_allowed": "目标分支不在允许自动执行白名单，请人工核查。",
        "pr_is_draft": "草稿 PR 不自动执行，请人工核查。",
        "cross_repository_pr": "外部仓 PR 不自动执行，请人工核查。",
        "t4_auto_merge_queued": "PR 已挂载 auto-merge，请先取消后人工处理。",
        "changes_requested": "PR 存在 CHANGES_REQUESTED，未自动执行。",
        "cold_start_t4": "冷启动存量 T4 PR 不自动放行，请人工确认。",
        "cold_start_merge": "冷启动存量 PR 不自动合并，请人工确认。",
    }
    return mapping.get(reason, f"未满足自动执行条件（{reason}），已降级为人工审批。")


def _build_pr_approval_buttons(
    dispatcher: Any,
    proj: Any,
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
        aid = dispatcher.store.create_callback_action(
            proj.tg_chat_id,
            proj.project_id,
            act_type,
            {
                "pr_number": snap.number,
                "rule_id": rule_id,
                "action": action.value,
                "base_ref": snap.base_ref,
                "base_sha": snap.base_sha,
                "head_sha": snap.head_sha,
                "url": snap.url,
            },
        )
        buttons.append({"text": btn_labels[action], "callback_data": f"act:{aid}"})
    return buttons


async def tick_pr_approval_poll(
    dispatcher: Any,
    proj: Any,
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
        else await dispatcher.github.alist_open_prs_with_status(proj.repo, limit=50)
    )
    wm = dispatcher.store.get_poll_watermark(proj.project_id, "pr_approval") or {}
    raw_notified = wm.get("notified") if isinstance(wm.get("notified"), dict) else {}
    raw_auto_t4_sent = wm.get("auto_t4_sent") if isinstance(wm.get("auto_t4_sent"), dict) else {}
    raw_cold_heads = wm.get("cold_start_manual_heads") if isinstance(wm.get("cold_start_manual_heads"), list) else []
    prev_ready = wm.get("ready_since") if isinstance(wm.get("ready_since"), dict) else {}
    prev_seeded = (
        {str(r) for r in wm.get("seeded_rules", [])}
        if isinstance(wm.get("seeded_rules"), list)
        else set()
    )

    notified = filter_notified_watermark(raw_notified, now_ts=ts)
    auto_t4_sent = filter_notified_watermark(raw_auto_t4_sent, now_ts=ts)
    cold_start_manual_heads: set[str] = {str(item) for item in raw_cold_heads if isinstance(item, str) and ":" in item}
    prev_cold_heads = set(cold_start_manual_heads)
    cold_start_rules = (
        {
            r.rule_id
            for r in policy.rules
            if r.enabled and r.rule_id != "t4_guard_pending" and r.rule_id not in prev_seeded
        }
        if policy.cold_start_seed
        else set()
    )
    cold_start_auto_rules = (
        {
            r.rule_id
            for r in policy.rules
            if r.enabled
            and r.execution_mode == ApprovalExecutionMode.AUTO_ON_ARCH_PASS
            and r.rule_id not in prev_seeded
        }
        if policy.cold_start_seed
        else set()
    )
    rules_by_id = {r.rule_id: r for r in policy.rules if r.enabled}
    open_pr_heads: dict[int, str] = {}
    active_ready: set[str] = set()
    alerted: list[dict[str, Any]] = []

    for raw_pr in prs:
        if not isinstance(raw_pr, dict):
            continue
        snap = PrSnapshot.from_github_dict(raw_pr, repo=proj.repo)
        if snap.number <= 0:
            continue
        if snap.state == "OPEN":
            open_pr_heads[snap.number] = snap.head_sha
            if cold_start_auto_rules:
                cold_start_manual_heads.add(f"{snap.number}:{snap.head_sha}")
        eval_res = evaluate_pr_approvals(snap, policy, now_ts=ts, ready_since=prev_ready)
        active_ready.update(eval_res.active_ready_keys)
        if proj.requires_arch_review:
            evidence = dispatcher.store.get_poll_watermark(proj.project_id, f"pr_arch_review:{snap.number}") or {}
            if evidence.get("state") == "blocked" and evidence.get("head") == snap.head_sha:
                await architecture_remediation.schedule_remediation(dispatcher, proj, raw_pr, evidence)

        if cold_start_rules:
            seed_res = evaluate_pr_approvals(snap, policy, now_ts=ts, ignore_grace_period=True)
            for match in seed_res.matches:
                skip_ext_auto_seed = (
                    proj.requires_arch_review
                    and match.rule_id in cold_start_auto_rules
                    and raw_pr.get("isCrossRepository") is not False
                )
                if match.rule_id in cold_start_rules and not proj.release_flow and not skip_ext_auto_seed:
                    notified[_match_dedupe_key(match.dedupe_key, raw_pr, proj)] = ts

        guard = t4_guard_state(snap)
        awaiting_result = False
        if snap.state == "OPEN":
            t4_key = _match_dedupe_key(
                f"{snap.number}:t4_guard_pending:{snap.base_ref}:{snap.head_sha}",
                raw_pr,
                proj,
            )
            if guard in {"failed", "strict"}:
                notified.pop(t4_key, None)  # A new approval on this head must be announced after recovery.
            if t4_key in auto_t4_sent:
                awaiting_result = guard in {"missing", "running"}
                if guard == "passed":
                    auto_t4_sent.pop(t4_key, None)
                    dispatcher._audit("pr_auto_t4_passed", project=proj.project_id, pr=snap.number,
                                      base_ref=snap.base_ref, head_sha=snap.head_sha[:12])
                elif (
                    t4_key not in notified
                    and (ts - int(auto_t4_sent[t4_key])) >= policy.auto_t4_timeout_sec
                    and awaiting_result
                ):
                    timeout_note = (
                        f"已自动评论 /t4-approve，但超过 {policy.auto_t4_timeout_sec}s 仍未转绿，请人工核查。"
                    )
                    dispatcher._enqueue_tg_alert(
                        proj,
                        f"⚠️【{proj.project_id} · T4 超时待处理】PR #{snap.number} {timeout_note}",
                        disable_notification=False,
                        target=NotificationTarget.ANNOUNCE,
                        detail_url=snap.url or None,
                        reply_markup=(
                            {"inline_keyboard": [[{"text": "🔗 查看 PR", "url": snap.url}]]} if snap.url else None
                        ),
                    )
                    notified[t4_key] = ts
                    alerted.append({"pr_number": snap.number, "rule_id": "t4_guard_pending", "dedupe_key": t4_key})

        notice = None
        if "t4_guard_pending" in rules_by_id and snap.state == "OPEN" and not (policy.skip_draft and snap.is_draft):
            notice = {
                "failed": "T4 检查失败，请查看 GitHub 检查详情并修复",
                "unknown": "T4 状态或审批目标无法确认，请核对 GitHub 检查结果",
                "strict": "T4 需要白名单非作者在 GitHub Review 中批准",
            }.get(guard)
            if guard == "missing" and evaluate_ci_green(snap.checks)[0]:
                notice = "T4 检查状态缺失，请核对 GitHub 检查结果"
        waiting = proj.requires_arch_review and (not eval_res.matches or raw_pr.get("isCrossRepository") is not False)
        if not awaiting_result and (notice or waiting):
            pr_waiting.notify_waiting(dispatcher, proj, snap, raw_pr, notified, ts, reason=notice)

        version_files = {"pyproject.toml", "package.json", "VERSION", "plugin.json"}
        version_change = proj.release_flow and any(
            isinstance(f, dict) and (f.get("path") in version_files
                                     or str(f.get("path") or "").endswith("/plugin.json"))
            for f in (raw_pr.get("files") or [])
        )
        for match in eval_res.matches:
            dedupe_key = _match_dedupe_key(match.dedupe_key, raw_pr, proj)
            if dedupe_key in notified:
                continue

            rule_cfg = rules_by_id.get(match.rule_id)
            fallback_note = ""
            skip_arch_for_external = False
            is_auto = bool(
                rule_cfg is not None
                and rule_cfg.execution_mode == ApprovalExecutionMode.AUTO_ON_ARCH_PASS
                and proj.requires_arch_review
            )
            if match.rule_id in cold_start_rules and not (is_auto and raw_pr.get("isCrossRepository") is not False):
                continue
            if is_auto and rule_cfg is not None:
                if raw_pr.get("isCrossRepository") is not False:
                    fallback_note = _fallback_reason_text("cross_repository_pr")
                    skip_arch_for_external = True
                elif f"{snap.number}:{snap.head_sha}" in cold_start_manual_heads:
                    fallback_note = _fallback_reason_text(
                        "cold_start_t4" if match.rule_id == "t4_guard_pending" else "cold_start_merge"
                    )
                elif match.rule_id == "t4_guard_pending" and dedupe_key in auto_t4_sent:
                    elapsed = ts - int(auto_t4_sent[dedupe_key])
                    if elapsed < policy.auto_t4_timeout_sec:
                        continue
                    fallback_note = (
                        f"已自动评论 /t4-approve，但超过 {policy.auto_t4_timeout_sec}s 仍未转绿，请人工核查。"
                    )
                else:
                    _, pre_kind, pre_reason = can_auto_execute_approval(
                        snap,
                        rule_cfg,
                        policy,
                        changed_paths=None,
                        arch_review_passed=False,
                    )
                    if pre_kind == "wait" and pre_reason != "arch_review_pending":
                        continue
                    if pre_kind == "fallback_manual":
                        fallback_note = _fallback_reason_text(pre_reason)
                        if pre_reason == "cross_repository_pr":
                            skip_arch_for_external = True
                    elif not architecture_review.approval_review_passed(dispatcher, proj, raw_pr):
                        architecture_review.request_review(dispatcher, proj, raw_pr)
                        continue
                    else:
                        auto_res = await pr_approval_auto.execute_auto_pr_approval(
                            dispatcher,
                            proj,
                            pr_number=snap.number,
                            rule=rule_cfg,
                            expected_base=snap.base_ref,
                            expected_base_sha=snap.base_sha,
                            expected_head_sha=snap.head_sha,
                            fallback_url=snap.url,
                            now_ts=ts,
                        )
                        status = auto_res.get("status")
                        if status == "auto_t4_sent":
                            auto_t4_sent[dedupe_key] = ts
                            alerted.append(
                                {
                                    "pr_number": snap.number,
                                    "rule_id": match.rule_id,
                                    "dedupe_key": dedupe_key,
                                    "auto_action": "approve_t4",
                                }
                            )
                            continue
                        if status == "auto_merged":
                            notified[dedupe_key] = ts
                            alerted.append(
                                {
                                    "pr_number": snap.number,
                                    "rule_id": match.rule_id,
                                    "dedupe_key": dedupe_key,
                                    "auto_action": "merge",
                                }
                            )
                            continue
                        if status in {"wait", "stale"}:
                            continue
                        fallback_note = _fallback_reason_text(str(auto_res.get("reason") or "unknown"))

            if (
                not skip_arch_for_external
                and proj.requires_arch_review
                and not architecture_review.approval_review_passed(dispatcher, proj, raw_pr)
            ):
                architecture_review.request_review(dispatcher, proj, raw_pr)
                continue
            release_version = (
                await release_authorization.changed_version(dispatcher, proj, raw_pr) if version_change else None
            )
            reason = match.reason_title
            if release_version:
                reason = f"发版 v{release_version} · {reason}"
            elif version_change:
                reason = f"版本文件 PR · {reason}"
            detail_parts: list[str] = []
            if proj.requires_arch_review and not skip_arch_for_external:
                proof = architecture_review.get_passed_review_evidence(dispatcher, proj, raw_pr) or {}
                detail_parts.append(f"{architecture_review.review_label(proof)}已审查。")
            if fallback_note:
                detail_parts.append(fallback_note)
            detail_parts.append(match.reason_detail)
            reason_detail = "".join(detail_parts)
            if proj.tg_ui_mode == "html":
                action_buttons = (
                    []
                    if skip_arch_for_external
                    else _build_pr_approval_buttons(dispatcher, proj, snap, match.rule_id, match.actions)
                )
                card, markup = format_pr_approval_html_card(
                    proj.project_id,
                    snap.number,
                    snap.title,
                    snap.url,
                    reason_title=reason,
                    reason_detail=reason_detail,
                    head_sha=snap.head_sha,
                    base_ref=snap.base_ref,
                    rule_id=match.rule_id,
                    action_buttons=action_buttons,
                )
                dispatcher._enqueue_tg_alert(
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
                    reason_title=reason,
                    head_sha=snap.head_sha,
                    base_ref=snap.base_ref,
                    rule_id=match.rule_id,
                )
                dispatcher._enqueue_tg_alert(
                    proj,
                    card,
                    disable_notification=not match.urgent,
                    target=NotificationTarget.ANNOUNCE,
                    detail_url=snap.url or None,
                )
            notified[dedupe_key] = ts
            alerted.append(
                {
                    "pr_number": snap.number,
                    "rule_id": match.rule_id,
                    "dedupe_key": dedupe_key,
                }
            )

    next_cold_heads: list[str] = []
    for entry in sorted(cold_start_manual_heads):
        num_str, _, sha = entry.partition(":")
        if num_str.isdigit():
            num = int(num_str)
            if num in open_pr_heads:
                if open_pr_heads[num] == sha:
                    next_cold_heads.append(entry)
            elif len(prs) >= 50:
                next_cold_heads.append(entry)
    next_ready = update_ready_since_map(prev_ready, frozenset(active_ready), now_ts=ts)
    completed_manual_seeds = cold_start_rules - cold_start_auto_rules
    completed_auto_seeds = cold_start_auto_rules if len(prs) < 50 else set()
    next_seeded = sorted(prev_seeded | completed_manual_seeds | completed_auto_seeds)
    if (
        notified != raw_notified
        or auto_t4_sent != raw_auto_t4_sent
        or set(next_cold_heads) != prev_cold_heads
        or next_ready != prev_ready
        or set(next_seeded) != prev_seeded
    ):
        dispatcher.store.set_poll_watermark(
            proj.project_id,
            "pr_approval",
            {
                "notified": notified,
                "auto_t4_sent": auto_t4_sent,
                "cold_start_manual_heads": next_cold_heads,
                "ready_since": next_ready,
                "seeded_rules": next_seeded,
            },
        )
    return alerted
