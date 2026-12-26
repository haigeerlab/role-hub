"""Pure PR approval rule engine and watermark helpers (C01 zero I/O)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from role_hub.core.parsers import format_t4_approval_command, is_valid_sha40
from role_hub.core.pr_approval_policy import (
    AUTHORIZATION_PATHS,
    DEFAULT_AUTO_T4_TIMEOUT_SEC,
    DEFAULT_GRACE_PERIOD_SEC,
    DEFAULT_IGNORE_LABELS,
    DEFAULT_NEVER_AUTO_APPROVE_PATHS,
    DEFAULT_WATERMARK_RETENTION_SEC,
    KNOWN_APPROVAL_RULE_IDS,
    MAX_AUTO_T4_TIMEOUT_SEC,
    MAX_GRACE_PERIOD_SEC,
    MERGE_ACTION_METHODS,
    MIN_AUTO_T4_TIMEOUT_SEC,
    ApprovalActionKind,
    ApprovalExecutionMode,
    ApprovalMatch,
    ApprovalRuleConfig,
    PrApprovalPolicy,
    PrEvaluationResult,
    PrSnapshot,
    parse_iso_utc_ts,
    parse_pr_approval_policy,
)
from role_hub.core.signoff import match_glob_patterns

__all__ = [
    "ALLOWED_MERGE_STATE_STATUSES",
    "DEFAULT_AUTO_T4_TIMEOUT_SEC",
    "DEFAULT_GRACE_PERIOD_SEC",
    "DEFAULT_IGNORE_LABELS",
    "DEFAULT_NEVER_AUTO_APPROVE_PATHS",
    "DEFAULT_WATERMARK_RETENTION_SEC",
    "KNOWN_APPROVAL_RULE_IDS",
    "MAX_AUTO_T4_TIMEOUT_SEC",
    "MAX_GRACE_PERIOD_SEC",
    "MERGE_ACTION_METHODS",
    "MIN_AUTO_T4_TIMEOUT_SEC",
    "RULE_REGISTRY",
    "T4_CONTEXT",
    "ApprovalActionKind",
    "ApprovalExecutionMode",
    "ApprovalMatch",
    "ApprovalRuleConfig",
    "PrApprovalPolicy",
    "PrEvaluationResult",
    "PrSnapshot",
    "can_auto_execute_approval",
    "evaluate_ci_green",
    "evaluate_non_t4_ci_green",
    "evaluate_pr_approvals",
    "filter_notified_watermark",
    "find_blocked_auto_paths",
    "is_t4_explicit_success_check",
    "is_t4_incomplete_check",
    "is_t4_pending_check",
    "parse_iso_utc_ts",
    "parse_pr_approval_policy",
    "t4_guard_state",
    "update_ready_since_map",
]

ALLOWED_MERGE_STATE_STATUSES = frozenset({"CLEAN", "HAS_HOOKS"})
_CHECKRUN_PASS_CONCLUSIONS = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
T4_CONTEXT = "autopilot/t4-guard"
_T4_REASON = "[t4-approval-required]"


@dataclass(frozen=True)
class _RuleOutcome:
    match: ApprovalMatch | None
    ready_key: str | None = None


RuleEvaluator = Callable[[PrSnapshot, ApprovalRuleConfig, PrApprovalPolicy, int, int | None, bool], _RuleOutcome]


def _is_t4_check(check: dict[str, Any]) -> bool:
    label = f"{check.get('context', '')} {check.get('name', '')}".lower()
    return "t4-guard" in label or "t4_guard" in label


def is_t4_pending_check(check: dict[str, Any]) -> bool:
    """Only Autopilot's explicit pending Commit Status can request approval."""
    return (
        check.get("context") == T4_CONTEXT
        and str(check.get("state")).upper() == "PENDING"
        and not check.get("status") and not check.get("conclusion")
        and str(check.get("description")).endswith(_T4_REASON)
    )


def is_t4_explicit_success_check(check: dict[str, Any]) -> bool:
    """Return True only when a T4 guard check explicitly succeeded (never SKIPPED/NEUTRAL)."""
    if not _is_t4_check(check):
        return False
    if check.get("context") == T4_CONTEXT:
        return (
            not check.get("status") and not check.get("conclusion")
            and str(check.get("state")).upper() == "SUCCESS"
            and _T4_REASON not in str(check.get("description"))
        )
    if "status" in check or "conclusion" in check:
        status_u = str(check.get("status") or "").strip().upper()
        concl_u = str(check.get("conclusion") or "").strip().upper()
        return (not status_u or status_u == "COMPLETED") and concl_u == "SUCCESS"
    return str(check.get("state") or "").strip().upper() == "SUCCESS"


def is_t4_incomplete_check(check: dict[str, Any]) -> bool:
    """Return True if a T4 guard check exists and has not succeeded (blocks queued race)."""
    return _is_t4_check(check) and not is_t4_explicit_success_check(check)


def t4_guard_state(pr: PrSnapshot) -> str:
    """A successful workflow run can coexist with a pending Autopilot Commit Status."""
    checks = [item for item in pr.checks if _is_t4_check(item)]
    if not checks:
        return "missing"
    commits = [item for item in checks if item.get("context") == T4_CONTEXT]
    for item in checks:
        if any(str(item.get(key)).upper() in {"FAILURE", "ERROR"} for key in ("state", "conclusion", "status")):
            return "failed"
    if any(str(item.get("status")).upper() in {"QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED"}
           for item in checks):
        return "running"
    if len(commits) != 1 or any(is_t4_incomplete_check(item) for item in checks if item is not commits[0]):
        return "unknown"
    guard = commits[0]
    if is_t4_explicit_success_check(guard):
        return "passed"
    if is_t4_pending_check(guard):
        command = format_t4_approval_command(pr.base_ref, pr.head_sha)
        if command and guard["description"] == f"请评论 {command} 放行 {_T4_REASON}":
            return "approval"
        if guard["description"] == f"待白名单审批人 Approve {_T4_REASON}":
            return "strict"
    return "unknown"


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
    if t4_guard_state(pr) != "approval":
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
    guard_required = any(rule.enabled and rule.rule_id == "t4_guard_pending" for rule in policy.rules)
    guard = t4_guard_state(pr)
    merge_blocked = guard != "passed" and (guard_required or guard != "missing")
    for rule in policy.rules:
        if not rule.enabled:
            continue
        if merge_blocked and (
            rule.rule_id == "manual_merge_ready" or any(a in MERGE_ACTION_METHODS for a in rule.actions)
        ):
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


def evaluate_non_t4_ci_green(
    checks: tuple[dict[str, Any], ...],
    *,
    allow_empty_checks: bool = False,
) -> tuple[bool, str]:
    """Verify all non-t4-guard statusCheckRollup items are green."""
    other_checks = tuple(item for item in checks if not _is_t4_check(item))
    return evaluate_ci_green(other_checks, allow_empty_checks=allow_empty_checks)


def find_blocked_auto_paths(
    changed_paths: tuple[str, ...] | list[str] | None,
    patterns: tuple[str, ...] | list[str],
) -> tuple[bool, list[str], str]:
    """Fail-closed check against never_auto_approve_paths using immutable diff paths."""
    if (
        not isinstance(changed_paths, (tuple, list))
        or not changed_paths
        or any(not isinstance(p, str) or not p.strip() for p in changed_paths)
    ):
        return False, [], "missing_changed_paths"
    if not patterns:
        return True, [], "no_blacklist"
    hits = match_glob_patterns(list(changed_paths), list(patterns))
    if hits:
        return False, hits, "blocked_path"
    return True, [], "ok"


def can_auto_execute_approval(
    pr: PrSnapshot,
    rule: ApprovalRuleConfig,
    policy: PrApprovalPolicy,
    *,
    changed_paths: tuple[str, ...] | list[str] | None,
    arch_review_passed: bool,
) -> tuple[bool, str, str]:
    """Evaluate whether an approval rule may execute automatically after architect pass.

    Returns (allowed, outcome_kind, reason) where outcome_kind is one of:
    'execute' | 'wait' | 'fallback_manual'.
    """
    if not policy.enabled or not rule.enabled or rule.execution_mode != ApprovalExecutionMode.AUTO_ON_ARCH_PASS:
        return False, "fallback_manual", "manual_mode"
    if pr.state != "OPEN":
        return False, "fallback_manual", "pr_not_open"
    if pr.is_draft:
        return False, "fallback_manual", "pr_is_draft"
    if pr.is_cross_repository:
        return False, "fallback_manual", "cross_repository_pr"
    if pr.labels & policy.ignore_labels or any(label.casefold() == "hold" for label in pr.labels):
        return False, "fallback_manual", "ignored_label"
    if not pr.base_ref or pr.base_ref not in policy.allowed_base_refs:
        return False, "fallback_manual", "base_ref_not_allowed"
    if not is_valid_sha40(pr.head_sha) or not is_valid_sha40(pr.base_sha):
        return False, "fallback_manual", "invalid_sha"
    if pr.review_decision == "CHANGES_REQUESTED":
        return False, "fallback_manual", "changes_requested"

    if rule.rule_id == "t4_guard_pending":
        if rule.actions != (ApprovalActionKind.APPROVE_T4,):
            return False, "fallback_manual", "invalid_auto_action"
        if pr.has_auto_merge:
            return False, "fallback_manual", "t4_auto_merge_queued"
        if format_t4_approval_command(pr.base_ref, pr.head_sha) is None:
            return False, "fallback_manual", "invalid_t4_command"
        if t4_guard_state(pr) != "approval":
            return False, "wait", "t4_approval_unconfirmed"
    else:
        if (rule.rule_id != "manual_merge_ready" or len(rule.actions) != 1
                or rule.actions[0] not in MERGE_ACTION_METHODS):
            return False, "fallback_manual", "invalid_auto_action"
        guard = t4_guard_state(pr)
        if guard not in {"passed", "missing"}:
            return False, "wait", "t4_not_explicit_success"
        if guard == "missing" and any(r.enabled and r.rule_id == "t4_guard_pending" for r in policy.rules):
            return False, "wait", "t4_check_missing"
        if (pr.has_auto_merge or pr.mergeable != "MERGEABLE"
                or pr.merge_state_status not in ALLOWED_MERGE_STATE_STATUSES):
            return False, "wait", "not_mergeable"

    # Only manual actions can relax CI requirements. The guard itself is not a CI test.
    ci_ok, ci_reason = evaluate_non_t4_ci_green(pr.checks)
    if not ci_ok:
        prefix = "non_t4_ci" if rule.rule_id == "t4_guard_pending" else "ci"
        return False, "wait", f"{prefix}:{ci_reason}"
    if not arch_review_passed:
        return False, "wait", "arch_review_pending"

    protected = DEFAULT_NEVER_AUTO_APPROVE_PATHS + AUTHORIZATION_PATHS.get(pr.repo, ())
    paths_ok, hits, path_reason = find_blocked_auto_paths(
        changed_paths, tuple(dict.fromkeys((*protected, *policy.never_auto_approve_paths)))
    )
    if not paths_ok:
        return False, "fallback_manual", f"blocked_path:{hits[0]}" if hits else path_reason
    return True, "execute", "ok"


def update_ready_since_map(
    prev: dict[str, int],
    active_ready_keys: frozenset[str],
    *,
    now_ts: int,
) -> dict[str, int]:
    """Track first-observed continuous readiness timestamp per (pr, rule, head_sha)."""
    return {key: int(prev[key]) if key in prev else now_ts for key in sorted(active_ready_keys)}
