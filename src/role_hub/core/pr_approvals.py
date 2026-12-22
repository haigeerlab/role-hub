"""Pure PR approval rule engine and watermark helpers (C01 zero I/O)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from role_hub.core.parsers import is_valid_sha40
from role_hub.core.pr_approval_policy import (
    DEFAULT_GRACE_PERIOD_SEC,
    DEFAULT_IGNORE_LABELS,
    DEFAULT_WATERMARK_RETENTION_SEC,
    KNOWN_APPROVAL_RULE_IDS,
    MAX_GRACE_PERIOD_SEC,
    MERGE_ACTION_METHODS,
    ApprovalActionKind,
    ApprovalMatch,
    ApprovalRuleConfig,
    PrApprovalPolicy,
    PrEvaluationResult,
    PrSnapshot,
    parse_iso_utc_ts,
    parse_pr_approval_policy,
)

__all__ = [
    "ALLOWED_MERGE_STATE_STATUSES",
    "DEFAULT_GRACE_PERIOD_SEC",
    "DEFAULT_IGNORE_LABELS",
    "DEFAULT_WATERMARK_RETENTION_SEC",
    "KNOWN_APPROVAL_RULE_IDS",
    "MAX_GRACE_PERIOD_SEC",
    "MERGE_ACTION_METHODS",
    "RULE_REGISTRY",
    "ApprovalActionKind",
    "ApprovalMatch",
    "ApprovalRuleConfig",
    "PrApprovalPolicy",
    "PrEvaluationResult",
    "PrSnapshot",
    "evaluate_ci_green",
    "evaluate_pr_approvals",
    "filter_notified_watermark",
    "is_t4_incomplete_check",
    "is_t4_pending_check",
    "parse_iso_utc_ts",
    "parse_pr_approval_policy",
    "update_ready_since_map",
]

ALLOWED_MERGE_STATE_STATUSES = frozenset({"CLEAN", "HAS_HOOKS"})
_CHECKRUN_PASS_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
_T4_PENDING_STATES = frozenset({"action_required", "pending", "failure"})
_T4_INCOMPLETE_STATES = frozenset(
    {
        "action_required",
        "pending",
        "failure",
        "error",
        "queued",
        "in_progress",
        "waiting",
        "requested",
        "expected",
    }
)


@dataclass(frozen=True)
class _RuleOutcome:
    match: ApprovalMatch | None
    ready_key: str | None = None


RuleEvaluator = Callable[[PrSnapshot, ApprovalRuleConfig, PrApprovalPolicy, int, int | None, bool], _RuleOutcome]


def _is_t4_check(check: dict[str, Any]) -> bool:
    label = f"{check.get('context', '')} {check.get('name', '')}".lower()
    return "t4-guard" in label or "t4_guard" in label


def is_t4_pending_check(check: dict[str, Any]) -> bool:
    """Return True if a GitHub statusCheckRollup item indicates a pending T4 guard check."""
    if not _is_t4_check(check):
        return False
    state = str(check.get("state", "")).lower()
    conclusion = str(check.get("conclusion", "")).lower()
    status = str(check.get("status", "")).lower()
    description = str(check.get("description", "")).lower()
    if state == "success" or conclusion == "success":
        return False
    return (
        state in _T4_PENDING_STATES
        or conclusion in _T4_PENDING_STATES
        or status in _T4_PENDING_STATES
        or "/t4-approve" in description
    )


def is_t4_incomplete_check(check: dict[str, Any]) -> bool:
    """Return True if a T4 guard check exists and has not succeeded (blocks queued race)."""
    if not _is_t4_check(check):
        return False
    state = str(check.get("state", "")).lower()
    conclusion = str(check.get("conclusion", "")).lower()
    status = str(check.get("status", "")).lower()
    description = str(check.get("description", "")).lower()
    if state == "success" or conclusion == "success":
        return False
    return (
        state in _T4_INCOMPLETE_STATES
        or conclusion in _T4_INCOMPLETE_STATES
        or status in _T4_INCOMPLETE_STATES
        or "/t4-approve" in description
        or not (state or conclusion or status)
    )


def evaluate_ci_green(
    checks: tuple[dict[str, Any], ...],
    *,
    allow_empty_checks: bool = False,
) -> tuple[bool, str]:
    """Strictly verify both CheckRun and StatusContext rollup items are green."""
    if not checks:
        return (True, "no_checks_allowed") if allow_empty_checks else (False, "no_checks")
    real_success = 0
    for item in checks:
        has_run_fields = "status" in item or "conclusion" in item
        if has_run_fields:
            status_u = str(item.get("status") or "").strip().upper()
            concl_u = str(item.get("conclusion") or "").strip().upper()
            if status_u and status_u != "COMPLETED":
                return False, "check_in_progress"
            if concl_u not in _CHECKRUN_PASS_CONCLUSIONS:
                return False, f"check_conclusion_{concl_u or 'empty'}"
            if concl_u == "SUCCESS":
                real_success += 1
        else:
            state_u = str(item.get("state") or "").strip().upper()
            if state_u != "SUCCESS":
                return False, f"status_state_{state_u or 'empty'}"
            real_success += 1
    if real_success == 0:
        return False, "no_real_success"
    return True, f"{real_success}_passed"


def _eval_t4_guard_pending(
    pr: PrSnapshot,
    rule: ApprovalRuleConfig,
    policy: PrApprovalPolicy,
    now_ts: int,
    ready_since_ts: int | None,
    ignore_grace_period: bool,
) -> _RuleOutcome:
    del now_ts, ready_since_ts, ignore_grace_period
    if pr.state != "OPEN" or (policy.skip_draft and pr.is_draft):
        return _RuleOutcome(match=None)
    if not any(is_t4_pending_check(item) for item in pr.checks):
        return _RuleOutcome(match=None)
    return _RuleOutcome(
        match=ApprovalMatch(
            rule_id=rule.rule_id,
            priority=100,
            reason_title="触发 T4 门禁",
            reason_detail="命中受保护路径或治理红线，请确认 Diff 与 CI 绿灯后再放行。",
            actions=rule.actions,
            dedupe_key=f"{pr.number}:{rule.rule_id}:{pr.base_ref}:{pr.head_sha}",
        )
    )


def _eval_manual_merge_ready(
    pr: PrSnapshot,
    rule: ApprovalRuleConfig,
    policy: PrApprovalPolicy,
    now_ts: int,
    ready_since_ts: int | None,
    ignore_grace_period: bool,
) -> _RuleOutcome:
    if pr.state != "OPEN" or pr.is_draft or pr.has_auto_merge:
        return _RuleOutcome(match=None)
    if pr.labels & policy.ignore_labels:
        return _RuleOutcome(match=None)
    if any(is_t4_incomplete_check(item) for item in pr.checks):
        return _RuleOutcome(match=None)
    if rule.require_ci_green:
        ci_ok, _ = evaluate_ci_green(pr.checks, allow_empty_checks=rule.allow_empty_checks)
        if not ci_ok:
            return _RuleOutcome(match=None)
    if rule.require_mergeable:
        if pr.mergeable == "CONFLICTING":
            return _RuleOutcome(match=None)
        if pr.merge_state_status not in ALLOWED_MERGE_STATE_STATUSES:
            return _RuleOutcome(match=None)
        if pr.review_decision == "CHANGES_REQUESTED":
            return _RuleOutcome(match=None)

    ready_key = f"{pr.number}:{rule.rule_id}:{pr.head_sha}"
    eff_grace = policy.grace_period_sec if rule.grace_period_sec is None else rule.grace_period_sec
    if not ignore_grace_period and eff_grace > 0:
        if ready_since_ts is None or (now_ts - ready_since_ts) < eff_grace:
            return _RuleOutcome(match=None, ready_key=ready_key)
    return _RuleOutcome(
        match=ApprovalMatch(
            rule_id=rule.rule_id,
            priority=50,
            reason_title="非自动合并 PR 已就绪",
            reason_detail="未开启 auto-merge，CI 已全部绿灯且分支可合并，待人工确认合并。",
            actions=rule.actions,
            dedupe_key=f"{pr.number}:{rule.rule_id}:{pr.base_ref}:{pr.head_sha}",
        ),
        ready_key=ready_key,
    )


def _eval_label_required(
    pr: PrSnapshot,
    rule: ApprovalRuleConfig,
    policy: PrApprovalPolicy,
    now_ts: int,
    ready_since_ts: int | None,
    ignore_grace_period: bool,
) -> _RuleOutcome:
    del now_ts, ready_since_ts, ignore_grace_period
    if pr.state != "OPEN" or (policy.skip_draft and pr.is_draft):
        return _RuleOutcome(match=None)
    if pr.labels & policy.ignore_labels:
        return _RuleOutcome(match=None)
    matched = sorted(pr.labels & set(rule.labels))
    if not matched:
        return _RuleOutcome(match=None)
    if rule.require_ci_green:
        ci_ok, _ = evaluate_ci_green(pr.checks, allow_empty_checks=rule.allow_empty_checks)
        if not ci_ok:
            return _RuleOutcome(match=None)
    joined = ", ".join(matched)
    return _RuleOutcome(
        match=ApprovalMatch(
            rule_id=rule.rule_id,
            priority=60,
            reason_title=f"标签触发人工审批（{joined}）",
            reason_detail=f"PR 命中人工审批标签：{joined}，请核验后处理。",
            actions=rule.actions,
            dedupe_key=f"{pr.number}:{rule.rule_id}:{pr.base_ref}:{pr.head_sha}",
        )
    )


RULE_REGISTRY: dict[str, RuleEvaluator] = {
    "t4_guard_pending": _eval_t4_guard_pending,
    "manual_merge_ready": _eval_manual_merge_ready,
    "label_required": _eval_label_required,
}


def _effective_actions(
    actions: tuple[ApprovalActionKind, ...],
    base_ref: str,
    allowed_base_refs: frozenset[str],
    head_sha: str,
) -> tuple[ApprovalActionKind, ...]:
    filtered: list[ApprovalActionKind] = []
    for action in actions:
        if action in MERGE_ACTION_METHODS:
            if not base_ref or base_ref not in allowed_base_refs or not is_valid_sha40(head_sha):
                continue
        filtered.append(action)
    if not filtered:
        return (ApprovalActionKind.NOTIFY_ONLY,)
    return tuple(filtered)


def evaluate_pr_approvals(
    pr: PrSnapshot,
    policy: PrApprovalPolicy,
    *,
    now_ts: int,
    ready_since: dict[str, int] | None = None,
    ignore_grace_period: bool = False,
) -> PrEvaluationResult:
    """Evaluate all enabled approval rules for a single PR snapshot."""
    if not policy.enabled:
        return PrEvaluationResult(matches=(), active_ready_keys=frozenset())
    ready_map = ready_since or {}
    raw_matches: list[ApprovalMatch] = []
    active_ready: set[str] = set()
    for rule in policy.rules:
        if not rule.enabled:
            continue
        evaluator = RULE_REGISTRY[rule.rule_id]
        r_key_candidate = f"{pr.number}:{rule.rule_id}:{pr.head_sha}"
        outcome = evaluator(
            pr,
            rule,
            policy,
            now_ts,
            ready_map.get(r_key_candidate),
            ignore_grace_period,
        )
        if outcome.ready_key is not None:
            active_ready.add(outcome.ready_key)
        if outcome.match is not None:
            eff_actions = _effective_actions(
                outcome.match.actions,
                pr.base_ref,
                policy.allowed_base_refs,
                pr.head_sha,
            )
            raw_matches.append(
                ApprovalMatch(
                    rule_id=outcome.match.rule_id,
                    priority=outcome.match.priority,
                    reason_title=outcome.match.reason_title,
                    reason_detail=outcome.match.reason_detail,
                    actions=eff_actions,
                    dedupe_key=outcome.match.dedupe_key,
                    urgent=outcome.match.urgent,
                )
            )
    if any(m.rule_id == "t4_guard_pending" for m in raw_matches):
        raw_matches = [m for m in raw_matches if m.rule_id != "manual_merge_ready"]
    raw_matches.sort(key=lambda m: (-m.priority, m.rule_id))
    return PrEvaluationResult(matches=tuple(raw_matches), active_ready_keys=frozenset(active_ready))


def filter_notified_watermark(
    notified: dict[str, int],
    *,
    now_ts: int,
    retention_sec: int = DEFAULT_WATERMARK_RETENTION_SEC,
) -> dict[str, int]:
    """Keep notified dedupe keys within the retention window to stop watermark resurrection."""
    cutoff = now_ts - retention_sec
    return {k: int(ts) for k, ts in notified.items() if int(ts) >= cutoff}


def update_ready_since_map(
    prev: dict[str, int],
    active_ready_keys: frozenset[str],
    *,
    now_ts: int,
) -> dict[str, int]:
    """Track first-observed continuous readiness timestamp per (pr, rule, head_sha)."""
    return {key: int(prev[key]) if key in prev else now_ts for key in sorted(active_ready_keys)}
