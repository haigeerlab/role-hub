"""Pure PR approval rule engine, policy parser, and watermark helpers (C01 zero I/O)."""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

from role_hub.core.parsers import is_valid_sha40

DEFAULT_IGNORE_LABELS: tuple[str, ...] = ("hold", "wip", "do-not-merge")
DEFAULT_GRACE_PERIOD_SEC = 180
DEFAULT_WATERMARK_RETENTION_SEC = 7 * 86400
MAX_GRACE_PERIOD_SEC = 86400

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

_POLICY_ALLOWED_KEYS = frozenset(
    {
        "enabled",
        "skip_draft",
        "grace_period_sec",
        "cold_start_seed",
        "ignore_labels",
        "allowed_base_refs",
        "delete_branch_on_merge",
        "confirm_before_merge",
        "rules",
    }
)
_RULE_ALLOWED_KEYS = frozenset(
    {
        "id",
        "enabled",
        "actions",
        "require_ci_green",
        "allow_empty_checks",
        "require_mergeable",
        "labels",
        "grace_period_sec",
    }
)


class ApprovalActionKind(str, Enum):
    """Supported outbound Telegram approval action kinds."""

    APPROVE_T4 = "approve_t4"
    MERGE_SQUASH = "merge_squash"
    MERGE_COMMIT = "merge_commit"
    MERGE_REBASE = "merge_rebase"
    NOTIFY_ONLY = "notify_only"


MERGE_ACTION_METHODS: dict[ApprovalActionKind, str] = {
    ApprovalActionKind.MERGE_SQUASH: "squash",
    ApprovalActionKind.MERGE_COMMIT: "merge",
    ApprovalActionKind.MERGE_REBASE: "rebase",
}

_VALID_ACTION_VALUES = frozenset(kind.value for kind in ApprovalActionKind)


@dataclass(frozen=True)
class ApprovalRuleConfig:
    """Declarative configuration for one registered PR approval rule."""

    rule_id: str
    enabled: bool = True
    actions: tuple[ApprovalActionKind, ...] = (ApprovalActionKind.NOTIFY_ONLY,)
    require_ci_green: bool = True
    allow_empty_checks: bool = False
    require_mergeable: bool = True
    labels: tuple[str, ...] = ()
    grace_period_sec: int | None = None


@dataclass(frozen=True)
class PrApprovalPolicy:
    """Project-level PR approval policy (zero implicit defaults when unconfigured)."""

    enabled: bool = False
    skip_draft: bool = True
    grace_period_sec: int = DEFAULT_GRACE_PERIOD_SEC
    cold_start_seed: bool = True
    ignore_labels: frozenset[str] = field(default_factory=lambda: frozenset(DEFAULT_IGNORE_LABELS))
    allowed_base_refs: frozenset[str] = frozenset()
    delete_branch_on_merge: bool = True
    confirm_before_merge: bool = True
    rules: tuple[ApprovalRuleConfig, ...] = ()

    @classmethod
    def default_ai_collab(cls, staging_branch: str = "main") -> PrApprovalPolicy:
        """Recommended default policy for AI-collab repositories."""
        return cls(
            enabled=True,
            allowed_base_refs=frozenset({staging_branch}),
            rules=(
                ApprovalRuleConfig(
                    rule_id="t4_guard_pending",
                    actions=(ApprovalActionKind.APPROVE_T4,),
                ),
                ApprovalRuleConfig(
                    rule_id="manual_merge_ready",
                    actions=(ApprovalActionKind.MERGE_SQUASH,),
                ),
            ),
        )


@dataclass(frozen=True)
class PrSnapshot:
    """Normalized immutable pull request snapshot parsed from GitHub CLI JSON."""

    number: int
    title: str
    url: str
    state: str
    is_draft: bool
    base_ref: str
    head_sha: str
    has_auto_merge: bool
    mergeable: str
    merge_state_status: str
    review_decision: str
    labels: frozenset[str]
    created_at_ts: int | None
    updated_at_ts: int | None
    is_cross_repository: bool
    checks: tuple[dict[str, Any], ...]

    @classmethod
    def from_github_dict(cls, raw: dict[str, Any], *, repo: str = "") -> PrSnapshot:
        raw_num = raw.get("number")
        num = raw_num if type(raw_num) is int and raw_num > 0 else 0
        raw_labels = raw.get("labels") or []
        norm_labels: set[str] = set()
        if isinstance(raw_labels, list):
            for lbl in raw_labels:
                if isinstance(lbl, dict):
                    name = str(lbl.get("name") or "").strip()
                else:
                    name = str(lbl).strip()
                if name:
                    norm_labels.add(name)
        raw_checks = raw.get("statusCheckRollup") or []
        norm_checks = tuple(c for c in raw_checks if isinstance(c, dict)) if isinstance(raw_checks, list) else ()
        url = str(raw.get("url") or "")
        if not url and repo and num > 0:
            url = f"https://github.com/{repo}/pull/{num}"
        raw_state = str(raw.get("state") or "OPEN").strip().upper()
        return cls(
            number=num,
            title=str(raw.get("title") or ""),
            url=url,
            state=raw_state,
            is_draft=bool(raw.get("isDraft", False)),
            base_ref=str(raw.get("baseRefName") or ""),
            head_sha=str(raw.get("headRefOid") or ""),
            has_auto_merge=bool(raw.get("autoMergeRequest")),
            mergeable=str(raw.get("mergeable") or "").strip().upper(),
            merge_state_status=str(raw.get("mergeStateStatus") or "").strip().upper(),
            review_decision=str(raw.get("reviewDecision") or "").strip().upper(),
            labels=frozenset(norm_labels),
            created_at_ts=parse_iso_utc_ts(raw.get("createdAt")),
            updated_at_ts=parse_iso_utc_ts(raw.get("updatedAt")),
            is_cross_repository=bool(raw.get("isCrossRepository", False)),
            checks=norm_checks,
        )


@dataclass(frozen=True)
class ApprovalMatch:
    """One actionable approval trigger emitted by a registered rule."""

    rule_id: str
    priority: int
    reason_title: str
    reason_detail: str
    actions: tuple[ApprovalActionKind, ...]
    dedupe_key: str
    urgent: bool = True


@dataclass(frozen=True)
class PrEvaluationResult:
    """Evaluated matches (priority-ordered, suppressed) plus active grace-period keys."""

    matches: tuple[ApprovalMatch, ...]
    active_ready_keys: frozenset[str]


@dataclass(frozen=True)
class _RuleOutcome:
    match: ApprovalMatch | None
    ready_key: str | None = None


RuleEvaluator = Callable[[PrSnapshot, ApprovalRuleConfig, PrApprovalPolicy, int, int | None, bool], _RuleOutcome]


def parse_iso_utc_ts(value: Any) -> int | None:
    """Parse an ISO-8601 timestamp into UTC epoch seconds (Python 3.10 'Z' safe)."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return int(dt.astimezone(datetime.timezone.utc).timestamp())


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


def _require_bool(mapping: dict[str, Any], key: str, default: bool, ctx: str) -> bool:
    if key not in mapping:
        return default
    val = mapping[key]
    if type(val) is not bool:
        raise ValueError(f"{ctx}.{key} must be a boolean")
    return val


def _require_str_list(value: Any, ctx: str, *, allow_empty: bool) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError(f"{ctx} must be a list of strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{ctx} entries must be non-empty strings")
        out.append(item.strip())
    if not allow_empty and not out:
        raise ValueError(f"{ctx} must not be empty")
    return tuple(dict.fromkeys(out))


def _parse_actions(raw_actions: Any, rule_id: str) -> tuple[ApprovalActionKind, ...]:
    names = _require_str_list(raw_actions, f"pr_approvals.rules[{rule_id}].actions", allow_empty=False)
    actions: list[ApprovalActionKind] = []
    for name in names:
        if name not in _VALID_ACTION_VALUES:
            raise ValueError(f"unsupported approval action '{name}' in rule '{rule_id}'")
        kind = ApprovalActionKind(name)
        if kind not in actions:
            actions.append(kind)
    if rule_id == "t4_guard_pending" and any(a in MERGE_ACTION_METHODS for a in actions):
        raise ValueError("rule 't4_guard_pending' must not include merge actions")
    if rule_id != "t4_guard_pending" and ApprovalActionKind.APPROVE_T4 in actions:
        raise ValueError(f"rule '{rule_id}' must not include 'approve_t4'")
    return tuple(actions)


def parse_pr_approval_policy(entry: dict[str, Any], *, staging_branch: str) -> PrApprovalPolicy:
    """Strictly parse and validate project pr_approvals config (Fail-Closed)."""
    if "watch_t4_prs" in entry:
        raise ValueError("legacy 'watch_t4_prs' is removed; migrate to 'pr_approvals'")
    if "pr_approvals" not in entry or entry["pr_approvals"] is None:
        return PrApprovalPolicy(enabled=False, allowed_base_refs=frozenset({staging_branch}))
    raw = entry["pr_approvals"]
    if not isinstance(raw, dict):
        raise ValueError("pr_approvals must be a mapping")
    unknown_keys = set(raw.keys()) - _POLICY_ALLOWED_KEYS
    if unknown_keys:
        raise ValueError(f"unknown pr_approvals keys: {sorted(unknown_keys)}")

    enabled = _require_bool(raw, "enabled", True, "pr_approvals")
    skip_draft = _require_bool(raw, "skip_draft", True, "pr_approvals")
    cold_start_seed = _require_bool(raw, "cold_start_seed", True, "pr_approvals")
    delete_branch_on_merge = _require_bool(raw, "delete_branch_on_merge", True, "pr_approvals")
    confirm_before_merge = _require_bool(raw, "confirm_before_merge", True, "pr_approvals")

    grace = raw.get("grace_period_sec", DEFAULT_GRACE_PERIOD_SEC)
    if type(grace) is not int or grace < 0 or grace > MAX_GRACE_PERIOD_SEC:
        raise ValueError(f"pr_approvals.grace_period_sec must be an int in [0, {MAX_GRACE_PERIOD_SEC}]")

    if "ignore_labels" in raw:
        ignore_labels = frozenset(
            _require_str_list(raw["ignore_labels"], "pr_approvals.ignore_labels", allow_empty=True)
        )
    else:
        ignore_labels = frozenset(DEFAULT_IGNORE_LABELS)

    if "allowed_base_refs" in raw and raw["allowed_base_refs"] is not None:
        allowed_base_refs = frozenset(
            _require_str_list(raw["allowed_base_refs"], "pr_approvals.allowed_base_refs", allow_empty=False)
        )
    else:
        allowed_base_refs = frozenset({staging_branch})

    raw_rules = raw.get("rules")
    if raw_rules is None:
        if enabled:
            return PrApprovalPolicy(
                enabled=True,
                skip_draft=skip_draft,
                grace_period_sec=grace,
                cold_start_seed=cold_start_seed,
                ignore_labels=ignore_labels,
                allowed_base_refs=allowed_base_refs,
                delete_branch_on_merge=delete_branch_on_merge,
                confirm_before_merge=confirm_before_merge,
                rules=PrApprovalPolicy.default_ai_collab(staging_branch).rules,
            )
        return PrApprovalPolicy(enabled=False, allowed_base_refs=allowed_base_refs)
    if not isinstance(raw_rules, list):
        raise ValueError("pr_approvals.rules must be a list")

    parsed_rules: list[ApprovalRuleConfig] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_rules):
        if not isinstance(item, dict):
            raise ValueError(f"pr_approvals.rules[{idx}] must be a mapping")
        unknown_rule_keys = set(item.keys()) - _RULE_ALLOWED_KEYS
        if unknown_rule_keys:
            raise ValueError(f"unknown pr_approvals.rules[{idx}] keys: {sorted(unknown_rule_keys)}")
        rid = item.get("id")
        if not isinstance(rid, str) or rid not in RULE_REGISTRY:
            raise ValueError(f"unknown pr_approvals rule id: {rid!r}")
        if rid in seen_ids:
            raise ValueError(f"duplicate pr_approvals rule id: '{rid}'")
        seen_ids.add(rid)
        r_enabled = _require_bool(item, "enabled", True, f"pr_approvals.rules[{rid}]")
        actions = _parse_actions(item.get("actions"), rid)
        default_ci_green = rid != "label_required"
        require_ci_green = _require_bool(item, "require_ci_green", default_ci_green, f"pr_approvals.rules[{rid}]")
        allow_empty_checks = _require_bool(item, "allow_empty_checks", False, f"pr_approvals.rules[{rid}]")
        require_mergeable = _require_bool(item, "require_mergeable", True, f"pr_approvals.rules[{rid}]")
        labels: tuple[str, ...] = ()
        if "labels" in item:
            labels = _require_str_list(item["labels"], f"pr_approvals.rules[{rid}].labels", allow_empty=True)
        if rid == "label_required" and r_enabled and not labels:
            raise ValueError("rule 'label_required' requires non-empty 'labels' when enabled")
        r_grace = item.get("grace_period_sec")
        if r_grace is not None and (type(r_grace) is not int or r_grace < 0 or r_grace > MAX_GRACE_PERIOD_SEC):
            raise ValueError(
                f"pr_approvals.rules[{rid}].grace_period_sec must be an int in [0, {MAX_GRACE_PERIOD_SEC}]"
            )
        parsed_rules.append(
            ApprovalRuleConfig(
                rule_id=rid,
                enabled=r_enabled,
                actions=actions,
                require_ci_green=require_ci_green,
                allow_empty_checks=allow_empty_checks,
                require_mergeable=require_mergeable,
                labels=labels,
                grace_period_sec=r_grace,
            )
        )

    return PrApprovalPolicy(
        enabled=enabled,
        skip_draft=skip_draft,
        grace_period_sec=grace,
        cold_start_seed=cold_start_seed,
        ignore_labels=ignore_labels,
        allowed_base_refs=allowed_base_refs,
        delete_branch_on_merge=delete_branch_on_merge,
        confirm_before_merge=confirm_before_merge,
        rules=tuple(parsed_rules),
    )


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
