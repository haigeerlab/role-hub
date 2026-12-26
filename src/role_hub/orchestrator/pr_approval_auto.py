"""Auto-execution of architect-approved PR actions with live TOCTOU checks (C06, C08)."""

from __future__ import annotations

import subprocess
import time
from typing import Any

from role_hub.core.notifications import NotificationTarget
from role_hub.core.parsers import redact_secrets
from role_hub.core.pr_approvals import (
    MERGE_ACTION_METHODS,
    T4_CONTEXT,
    ApprovalActionKind,
    ApprovalExecutionMode,
    ApprovalRuleConfig,
    PrSnapshot,
    can_auto_execute_approval,
)
from role_hub.orchestrator.architecture_review import get_passed_review_evidence, review_label
from role_hub.orchestrator.pr_approval_actions import _METHOD_LABELS, _verify_live_pr


async def execute_auto_pr_approval(
    dispatcher: Any,
    proj: Any,
    *,
    pr_number: int,
    rule: ApprovalRuleConfig,
    expected_base: str,
    expected_base_sha: str,
    expected_head_sha: str,
    fallback_url: str = "",
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Execute one auto_on_arch_pass action after live TOCTOU and blacklist re-verification."""
    if (not proj.requires_arch_review or rule.execution_mode != ApprovalExecutionMode.AUTO_ON_ARCH_PASS
            or not rule.enabled or rule not in proj.pr_approvals.rules):
        return {"status": "fallback_manual", "reason": "auto_not_enabled"}
    if len(rule.actions) != 1 or rule.actions[0] == ApprovalActionKind.NOTIFY_ONLY:
        return {"status": "fallback_manual", "reason": "invalid_auto_action"}
    action_kind = rule.actions[0]

    try:
        raw_pr = await dispatcher.github.aget_pr_with_status(proj.repo, pr_number)
    except (RuntimeError, subprocess.TimeoutExpired, OSError, ValueError) as exc:
        dispatcher._audit(
            "pr_auto_lookup_failed",
            project=proj.project_id,
            pr=pr_number,
            rule=rule.rule_id,
            action=action_kind.value,
            error=redact_secrets(str(exc))[:160],
        )
        return {"status": "fallback_manual", "reason": "pr_lookup_failed"}

    snap = PrSnapshot.from_github_dict(raw_pr, repo=proj.repo)
    url = snap.url or fallback_url or f"https://github.com/{proj.repo}/pull/{pr_number}"
    if (
        snap.number != pr_number
        or snap.base_ref != expected_base
        or snap.base_sha != expected_base_sha
        or snap.head_sha != expected_head_sha
    ):
        return {"status": "stale", "reason": "target_drifted"}

    evidence = get_passed_review_evidence(dispatcher, proj, raw_pr)
    if evidence is None:
        return {"status": "stale", "reason": "arch_review_invalidated"}

    ts = int(time.time()) if now_ts is None else now_ts
    ok, detail, err_msg = _verify_live_pr(
        proj,
        snap,
        rule_id=rule.rule_id,
        action_kind=action_kind,
        expected_base=expected_base,
        expected_sha=expected_head_sha,
        now_ts=ts,
    )
    if not ok:
        return {"status": "stale", "reason": err_msg}

    allowed, outcome_kind, reason = can_auto_execute_approval(
        snap,
        rule,
        proj.pr_approvals,
        changed_paths=evidence.get("changed_paths"),
        arch_review_passed=True,
    )
    if not allowed:
        if outcome_kind == "wait":
            return {"status": "wait", "reason": reason}
        dispatcher._audit(
            "pr_auto_fallback_manual",
            project=proj.project_id,
            pr=pr_number,
            rule=rule.rule_id,
            action=action_kind.value,
            reason=reason,
        )
        return {"status": "fallback_manual", "reason": reason}

    # The status context is unique and checked by can_auto_execute_approval above.
    description = next((c.get("description") for c in snap.checks if c.get("context") == T4_CONTEXT), None)
    if action_kind in MERGE_ACTION_METHODS and description not in ("t4-guard [t4-approved]", "t4-guard [non-t4]"):
        return {"status": "fallback_manual", "reason": "unknown_guard_result"}
    if description != "t4-guard [non-t4]" and evidence.get("cross_vendor_verified") is not True:
        return {"status": "fallback_manual", "reason": "cross_vendor_unverified"}

    if action_kind == ApprovalActionKind.APPROVE_T4:
        try:
            await dispatcher.github.acomment_pr_review_once(
                proj.repo,
                pr_number,
                detail,
                expected_base_ref=expected_base,
                expected_base_sha=expected_base_sha,
                expected_head_sha=expected_head_sha,
            )
        except (RuntimeError, subprocess.TimeoutExpired, OSError, ValueError) as exc:
            dispatcher._audit(
                "pr_auto_t4_failed",
                project=proj.project_id,
                pr=pr_number,
                base_ref=expected_base,
                head_sha=expected_head_sha[:12],
                error=redact_secrets(str(exc))[:160],
            )
            return {"status": "fallback_manual", "reason": "t4_comment_failed"}
        dispatcher._audit(
            "pr_auto_t4_sent",
            project=proj.project_id,
            pr=pr_number,
            base_ref=expected_base,
            head_sha=expected_head_sha[:12],
        )
        dispatcher._enqueue_tg_alert(
            proj,
            f"☑️【{proj.project_id} · T4 待确认】PR #{pr_number} 已通过{review_label(evidence)}审查，"
            f"已根据预授权提交评论 `{detail}`，等待门禁转绿。",
            disable_notification=True,
            target=NotificationTarget.ANNOUNCE,
            detail_url=url or None,
        )
        return {"status": "auto_t4_sent", "command": detail}

    method = MERGE_ACTION_METHODS[action_kind]
    method_label = _METHOD_LABELS[method]
    delete_branch = bool(proj.pr_approvals.delete_branch_on_merge and not snap.is_cross_repository)
    try:
        await dispatcher.github.amerge_pr(
            proj.repo,
            pr_number,
            method=method,
            head_sha=expected_head_sha,
            delete_branch=delete_branch,
        )
    except (RuntimeError, subprocess.TimeoutExpired, OSError, ValueError) as exc:
        err_text = redact_secrets(str(exc))[:180]
        try:
            recheck_raw = await dispatcher.github.aget_pr_with_status(proj.repo, pr_number)
            recheck_snap = PrSnapshot.from_github_dict(recheck_raw, repo=proj.repo)
            if recheck_snap.state == "MERGED":
                dispatcher._audit(
                    "pr_auto_merge_confirmed_after_error",
                    project=proj.project_id,
                    pr=pr_number,
                    method=method,
                )
                return {"status": "auto_merged", "method": method, "reconciled": True}
        except (RuntimeError, subprocess.TimeoutExpired, OSError, ValueError):
            pass
        dispatcher._audit(
            "pr_auto_merge_failed",
            project=proj.project_id,
            pr=pr_number,
            method=method,
            error=err_text,
        )
        return {"status": "fallback_manual", "reason": "merge_failed"}

    dispatcher._audit(
        "pr_auto_merged",
        project=proj.project_id,
        pr=pr_number,
        method=method,
        base_ref=expected_base,
        head_sha=expected_head_sha[:12],
        delete_branch=delete_branch,
    )
    dispatcher._enqueue_tg_alert(
        proj,
        f"✅【{proj.project_id} · 自动合并】PR #{pr_number} 已通过{review_label(evidence)}审查，"
        f"已完成 {method_label} 合并。",
        disable_notification=True,
        target=NotificationTarget.ANNOUNCE,
        detail_url=url or None,
    )
    return {
        "status": "auto_merged",
        "method": method,
        "delete_branch": delete_branch,
    }
