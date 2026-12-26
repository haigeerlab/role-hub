"""Declarative PR approval policy models, snapshot parser, and strict validator (C01 zero I/O)."""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

DEFAULT_IGNORE_LABELS: tuple[str, ...] = ("hold", "wip", "do-not-merge")
DEFAULT_GRACE_PERIOD_SEC = 180
DEFAULT_WATERMARK_RETENTION_SEC = 7 * 86400
MAX_GRACE_PERIOD_SEC = 86400
DEFAULT_AUTO_T4_TIMEOUT_SEC = 180
MIN_AUTO_T4_TIMEOUT_SEC = 30
MAX_AUTO_T4_TIMEOUT_SEC = 3600
DEFAULT_NEVER_AUTO_APPROVE_PATHS: tuple[str, ...] = (
    ".github/workflows/**",
    ".github/autopilot.yml",
    ".gitlab/autopilot.yml",
    ".agent/config.json",
    "CONSTRAINTS.md",
    ".harness/manifest.json",
    "**/*.pem",
    "**/.env*",
)
# Changes to the rules that grant preauthorization require independent approval.
AUTHORIZATION_PATHS = {
    "haigeerlab/role-hub": (
        "src/role_hub/core/pr_approval_policy.py", "src/role_hub/core/pr_approvals.py",
        "src/role_hub/orchestrator/pr_approval_*.py", "src/role_hub/orchestrator/architecture_review.py",
        "src/role_hub/orchestrator/architecture_remediation.py", "src/role_hub/orchestrator/development_delivery.py",
        "src/role_hub/adapters/architecture_review.py", "src/role_hub/adapters/github_pr.py",
    ),
    "haigeerlab/autopilot-hub": (
        "rules/t4_guard.py", "risk/templates.json", "risk/tiers.py", "risk/pyproject_bump.py",
        "plugins/autopilot/rules/AGENTS.md", "plugins/autopilot/references/maintainer-ops.md",
    ),
}
KNOWN_APPROVAL_RULE_IDS = frozenset({"t4_guard_pending", "manual_merge_ready", "label_required"})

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
        "require_arch_review",
        "never_auto_approve_paths",
        "auto_t4_timeout_sec",
        "rules",
    }
)
_RULE_ALLOWED_KEYS = frozenset(
    {
        "id",
        "enabled",
        "actions",
        "execution_mode",
        "require_ci_green",
        "allow_empty_checks",
        "require_mergeable",
        "labels",
        "grace_period_sec",
    }
)


class ApprovalExecutionMode(str, Enum):
    """Execution mode for one PR approval rule."""

    MANUAL = "manual"
    AUTO_ON_ARCH_PASS = "auto_on_arch_pass"


_VALID_EXECUTION_MODE_VALUES = frozenset(mode.value for mode in ApprovalExecutionMode)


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
    execution_mode: ApprovalExecutionMode = ApprovalExecutionMode.MANUAL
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
    require_arch_review: bool = False
    never_auto_approve_paths: tuple[str, ...] = DEFAULT_NEVER_AUTO_APPROVE_PATHS
    auto_t4_timeout_sec: int = DEFAULT_AUTO_T4_TIMEOUT_SEC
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
    base_sha: str = ""
    repo: str = ""

    @classmethod
    def from_github_dict(cls, raw: dict[str, Any], *, repo: str = "") -> PrSnapshot:
        raw_num = raw.get("number")
        num = raw_num if type(raw_num) is int and raw_num > 0 else 0
        raw_labels = raw.get("labels") or []
        norm_labels: set[str] = set()
        if isinstance(raw_labels, list):
            for lbl in raw_labels:
                name = str(lbl.get("name") or "").strip() if isinstance(lbl, dict) else str(lbl).strip()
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
            base_sha=str(raw.get("baseRefOid") or ""),
            repo=repo.lower(),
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
    require_arch_review = _require_bool(raw, "require_arch_review", False, "pr_approvals")

    grace = raw.get("grace_period_sec", DEFAULT_GRACE_PERIOD_SEC)
    if type(grace) is not int or grace < 0 or grace > MAX_GRACE_PERIOD_SEC:
        raise ValueError(f"pr_approvals.grace_period_sec must be an int in [0, {MAX_GRACE_PERIOD_SEC}]")

    auto_t4_timeout_sec = raw.get("auto_t4_timeout_sec", DEFAULT_AUTO_T4_TIMEOUT_SEC)
    if (
        type(auto_t4_timeout_sec) is not int
        or auto_t4_timeout_sec < MIN_AUTO_T4_TIMEOUT_SEC
        or auto_t4_timeout_sec > MAX_AUTO_T4_TIMEOUT_SEC
    ):
        raise ValueError(
            "pr_approvals.auto_t4_timeout_sec must be an int in "
            f"[{MIN_AUTO_T4_TIMEOUT_SEC}, {MAX_AUTO_T4_TIMEOUT_SEC}]"
        )

    if "never_auto_approve_paths" in raw:
        never_auto_approve_paths = _require_str_list(
            raw["never_auto_approve_paths"],
            "pr_approvals.never_auto_approve_paths",
            allow_empty=True,
        )
    else:
        never_auto_approve_paths = DEFAULT_NEVER_AUTO_APPROVE_PATHS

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
                require_arch_review=require_arch_review,
                never_auto_approve_paths=never_auto_approve_paths,
                auto_t4_timeout_sec=auto_t4_timeout_sec,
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
        if not isinstance(rid, str) or rid not in KNOWN_APPROVAL_RULE_IDS:
            raise ValueError(f"unknown pr_approvals rule id: {rid!r}")
        if rid in seen_ids:
            raise ValueError(f"duplicate pr_approvals rule id: '{rid}'")
        seen_ids.add(rid)
        r_enabled = _require_bool(item, "enabled", True, f"pr_approvals.rules[{rid}]")
        actions = _parse_actions(item.get("actions"), rid)
        raw_mode = item.get("execution_mode", ApprovalExecutionMode.MANUAL.value)
        if not isinstance(raw_mode, str) or raw_mode not in _VALID_EXECUTION_MODE_VALUES:
            raise ValueError(f"unsupported execution_mode {raw_mode!r} in rule '{rid}'")
        execution_mode = ApprovalExecutionMode(raw_mode)
        if execution_mode == ApprovalExecutionMode.AUTO_ON_ARCH_PASS:
            if rid not in {"t4_guard_pending", "manual_merge_ready"}:
                raise ValueError(f"rule '{rid}' does not support execution_mode 'auto_on_arch_pass'")
            if len(actions) != 1 or ApprovalActionKind.NOTIFY_ONLY in actions:
                raise ValueError(
                    f"rule '{rid}' with execution_mode 'auto_on_arch_pass' requires exactly one executable action"
                )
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
                execution_mode=execution_mode,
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
        require_arch_review=require_arch_review,
        never_auto_approve_paths=never_auto_approve_paths,
        auto_t4_timeout_sec=auto_t4_timeout_sec,
        rules=tuple(parsed_rules),
    )
