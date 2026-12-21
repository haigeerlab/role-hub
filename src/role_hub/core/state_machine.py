"""Pure Issue lifecycle state-machine truth table (zero I/O)."""

from __future__ import annotations

from role_hub.core.models import (
    ALL_STAGE_LABELS,
    CloseReason,
    ErrorCode,
    IssueSnapshot,
    ResultStatus,
    RoleId,
    StageLabel,
    TransitionDecision,
    TransitionEvent,
)
from role_hub.core.signoff import check_qa_close_guard


def compute_stage_label_diff(
    current_labels: frozenset[str],
    target_stage: StageLabel | str,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Ensure exactly one mutually exclusive stage:* label remains on an open Issue."""
    target = target_stage.value if isinstance(target_stage, StageLabel) else target_stage
    to_remove = tuple(sorted(lbl for lbl in current_labels if lbl in ALL_STAGE_LABELS and lbl != target))
    to_add = () if target in current_labels else (target,)
    return to_add, to_remove


def _current_stage(labels: frozenset[str]) -> tuple[str | None, bool]:
    stages = sorted(lbl for lbl in labels if lbl in ALL_STAGE_LABELS)
    if len(stages) > 1:
        return None, True
    return (stages[0] if stages else None), False


def evaluate_transition(issue: IssueSnapshot, event: TransitionEvent) -> TransitionDecision:
    """Evaluate FLOWS-AND-STATES 1.2 transition rules purely in memory."""
    etype = event.event_type
    stage, ambiguous = _current_stage(issue.labels)
    if ambiguous:
        return TransitionDecision(
            allowed=False,
            error_code=ErrorCode.ERR_CONTRACT_INVALID,
            error_message="multiple mutually exclusive stage:* labels present on issue",
        )

    if etype == "start_dev":
        if not issue.is_open or stage != StageLabel.PREP.value:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="start_dev requires open issue in stage:prep",
            )
        if not event.has_artifact_index:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="artifact-index block is required before entering stage:in-dev",
            )
        if "type:bug" in issue.labels and not event.has_four_step_chain:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="bug issue requires 4-step causal chain before entering stage:in-dev",
            )
        if "ui-change" in issue.labels and not event.has_design_artifact:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="ui-change issue requires design artifact before entering stage:in-dev",
            )
        if "needs:arch" in issue.labels and not event.has_adr_artifact:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="needs:arch issue requires ADR before entering stage:in-dev",
            )
        add, rem = compute_stage_label_diff(issue.labels, StageLabel.IN_DEV)
        return TransitionDecision(allowed=True, labels_to_add=add, labels_to_remove=rem)

    if etype == "arch_signoff":
        if event.actor != RoleId.ARCHITECT.value:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_AUTH_DENIED,
                error_message="only architect can grant signoff:arch",
            )
        if not issue.is_open or stage != StageLabel.IN_DEV.value or "needs:arch" not in issue.labels:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="arch_signoff requires needs:arch issue in stage:in-dev",
            )
        if any(not item.checked and item.prefix == "ARCH" for item in event.checklist_items):
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_SIGNOFF_MISSING,
                error_message="unchecked [ARCH-N] items block signoff:arch",
            )
        return TransitionDecision(
            allowed=True,
            labels_to_add=("signoff:arch",),
            grant_signoff_role=RoleId.ARCHITECT.value,
        )

    if etype == "security_signoff":
        if event.actor != RoleId.SECURITY.value:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_AUTH_DENIED,
                error_message="only security can grant signoff:security",
            )
        if (
            not issue.is_open
            or stage not in (StageLabel.IN_DEV.value, StageLabel.IN_STAGING.value)
            or "needs:security" not in issue.labels
        ):
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="security_signoff requires needs:security issue in stage:in-dev or stage:in-staging",
            )
        if stage == StageLabel.IN_STAGING.value and event.task_generation != issue.generation:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_SIGNOFF_INVALIDATED,
                error_message="stale generation rejected for security_signoff",
            )
        if any(not item.checked and item.prefix == "SEC" for item in event.checklist_items) or any(
            i.startswith("SEC-") for i in event.unchecked_items
        ):
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_SIGNOFF_MISSING,
                error_message="unchecked [SEC-N] items block signoff:security",
            )
        return TransitionDecision(
            allowed=True,
            labels_to_add=("signoff:security",),
            grant_signoff_role=RoleId.SECURITY.value,
            close_issue=False,
        )

    if etype == "deploy_staging":
        if not issue.is_open or stage not in (StageLabel.IN_DEV.value, StageLabel.CHANGES_REQUESTED.value):
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="deploy_staging requires open issue in stage:in-dev or stage:changes-requested",
            )
        if event.has_forbidden_closes:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="PR must use Refs #ID, forbidden auto-close keyword detected",
            )
        if "needs:arch" in issue.labels and not event.pr_has_arch_signoff:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_SIGNOFF_MISSING,
                error_message="needs:arch requires trusted signoff:arch before entering stage:in-staging",
            )
        if not event.target_sha:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="deploy_staging requires immutable deploy_sha",
            )
        add, rem = compute_stage_label_diff(issue.labels, StageLabel.IN_STAGING)
        return TransitionDecision(allowed=True, labels_to_add=add, labels_to_remove=rem)

    if etype == "request_changes":
        if event.actor not in (
            RoleId.DESIGNER.value,
            RoleId.QA.value,
            RoleId.PRODUCT.value,
            RoleId.SECURITY.value,
        ):
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_AUTH_DENIED,
                error_message=f"actor '{event.actor}' cannot request staging changes",
            )
        if not issue.is_open or stage != StageLabel.IN_STAGING.value:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="request_changes requires stage:in-staging",
            )
        if event.task_generation != issue.generation:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_SIGNOFF_INVALIDATED,
                error_message="stale generation rejected for request_changes",
            )
        if event.actor == RoleId.DESIGNER.value and "ui-change" not in issue.labels:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="designer cannot reject issue without ui-change",
            )
        if event.actor == RoleId.SECURITY.value and "needs:security" not in issue.labels:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="security cannot reject issue without needs:security",
            )
        unchecked = [item for item in event.checklist_items if not item.checked]
        if not unchecked:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="request_changes requires at least one unchecked checklist item",
            )
        add, rem = compute_stage_label_diff(issue.labels, StageLabel.CHANGES_REQUESTED)
        revoke_roles: tuple[str, ...] = ()
        extra_rem: list[str] = list(rem)
        if event.actor == RoleId.DESIGNER.value:
            revoke_roles = (RoleId.DESIGNER.value,)
            if "signoff:design" in issue.labels:
                extra_rem.append("signoff:design")
        elif event.actor == RoleId.QA.value:
            revoke_roles = (RoleId.QA.value,)
            if "signoff:qa" in issue.labels:
                extra_rem.append("signoff:qa")
        elif event.actor == RoleId.SECURITY.value:
            revoke_roles = (RoleId.SECURITY.value,)
            if "signoff:security" in issue.labels:
                extra_rem.append("signoff:security")
        return TransitionDecision(
            allowed=True,
            labels_to_add=add,
            labels_to_remove=tuple(extra_rem),
            revoke_signoff_roles=revoke_roles,
            notify_roles=(RoleId.DEVELOPER.value,),
        )

    if etype == "dev_fix_resubmit":
        if event.actor not in (RoleId.DEV_FEATURE.value, RoleId.DEV_HOTFIX.value, RoleId.DEVELOPER.value):
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_AUTH_DENIED,
                error_message="only developer lanes can resubmit fixes",
            )
        if not issue.is_open or stage != StageLabel.CHANGES_REQUESTED.value:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="dev_fix_resubmit requires stage:changes-requested",
            )
        add, rem = compute_stage_label_diff(issue.labels, StageLabel.IN_DEV)
        return TransitionDecision(allowed=True, labels_to_add=add, labels_to_remove=rem)

    if etype == "design_signoff":
        if event.actor != RoleId.DESIGNER.value:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_AUTH_DENIED,
                error_message="only designer can grant signoff:design",
            )
        if not issue.is_open or stage != StageLabel.IN_STAGING.value or "ui-change" not in issue.labels:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="design_signoff requires ui-change issue in stage:in-staging",
            )
        if event.task_generation != issue.generation:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_SIGNOFF_INVALIDATED,
                error_message="stale generation rejected for design_signoff",
            )
        if any(i.startswith("UI-") for i in event.unchecked_items):
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_SIGNOFF_MISSING,
                error_message="unchecked [UI-N] items block signoff:design",
            )
        return TransitionDecision(
            allowed=True,
            labels_to_add=("signoff:design",),
            grant_signoff_role=RoleId.DESIGNER.value,
            close_issue=False,
        )

    if etype == "qa_close":
        if event.actor != RoleId.QA.value:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_AUTH_DENIED,
                error_message="only qa can execute normal staging close",
            )
        if not issue.is_open or stage != StageLabel.IN_STAGING.value:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="qa_close requires open issue in stage:in-staging",
            )
        if event.target_sha and issue.deploy_sha and event.target_sha != issue.deploy_sha:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_SIGNOFF_INVALIDATED,
                error_message="target_sha conflicts with issue immutable deploy_sha",
            )
        ok, err_code, missing = check_qa_close_guard(
            issue.labels,
            event.trusted_signoffs,
            event.unchecked_items,
            deploy_sha=event.target_sha or issue.deploy_sha,
            current_generation=issue.generation,
            task_generation=event.task_generation,
        )
        if not ok:
            return TransitionDecision(
                allowed=False,
                error_code=err_code,
                error_message="missing prerequisites for qa_close: " + ", ".join(missing),
            )
        return TransitionDecision(
            allowed=True,
            labels_to_add=("status:ready-for-prod",),
            close_issue=True,
            close_reason=CloseReason.QA_PASS,
            destroy_sessions=True,
        )

    if etype in ("close_invalid", "close_duplicate"):
        if event.actor not in (RoleId.QA.value, RoleId.OWNER.value):
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_AUTH_DENIED,
                error_message="only qa or owner can close issue as invalid/duplicate",
            )
        if not issue.is_open:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="issue is already closed",
            )
        if etype == "close_duplicate" and not event.duplicate_of:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="duplicate close requires duplicate_of master issue id",
            )
        label = "invalid" if etype == "close_invalid" else "duplicate"
        reason = CloseReason.INVALID if etype == "close_invalid" else CloseReason.DUPLICATE
        return TransitionDecision(
            allowed=True,
            labels_to_add=(label,),
            close_issue=True,
            close_reason=reason,
            destroy_sessions=True,
        )

    if etype == "cancel":
        if event.actor != RoleId.OWNER.value:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_AUTH_DENIED,
                error_message="only owner can execute /cancel",
            )
        if not issue.is_open:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="cannot cancel an already closed issue",
            )
        return TransitionDecision(
            allowed=True,
            labels_to_add=("cancelled",),
            close_issue=True,
            close_reason=CloseReason.CANCELLED,
            destroy_sessions=True,
        )

    if etype == "override_close":
        if event.actor != RoleId.OWNER.value:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_AUTH_DENIED,
                error_message="only owner can execute /override-close",
            )
        if not issue.is_open or stage not in (StageLabel.IN_STAGING.value, StageLabel.CHANGES_REQUESTED.value):
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="override_close only permitted in stage:in-staging or stage:changes-requested",
            )
        if "priority:p0" not in issue.labels:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="override_close requires priority:p0 label",
            )
        if not event.reason or not event.reason.strip():
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="override_close requires a non-empty reason",
            )
        followup_labels = ["type:followup", "needs:qa", "stage:in-staging"]
        for carry in ("ui-change", "needs:arch", "needs:security"):
            if carry in issue.labels:
                followup_labels.append(carry)
        return TransitionDecision(
            allowed=True,
            labels_to_add=("override:closed",),
            close_issue=True,
            close_reason=CloseReason.OVERRIDE_CLOSE,
            destroy_sessions=True,
            create_followup_issue=True,
            followup_labels=tuple(followup_labels),
        )

    if etype == "release":
        if event.actor != RoleId.OWNER.value:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_AUTH_DENIED,
                error_message="only owner can mark released:<tag>",
            )
        if issue.is_open or "status:ready-for-prod" not in issue.labels or not event.reason:
            return TransitionDecision(
                allowed=False,
                error_code=ErrorCode.ERR_CONTRACT_INVALID,
                error_message="release requires closed status:ready-for-prod issue and tag name",
            )
        return TransitionDecision(
            allowed=True,
            labels_to_add=(f"released:{event.reason.strip()}",),
            labels_to_remove=("status:ready-for-prod",),
        )

    return TransitionDecision(
        allowed=False,
        error_code=ErrorCode.ERR_CONTRACT_INVALID,
        error_message=f"unknown transition event type: {etype!r}",
    )


def should_advance_last_green_sha(
    batch_issue_ids: tuple[int, ...] | list[int],
    issue_verdicts: dict[int, ResultStatus],
    *,
    current_generation: int,
    batch_generation: int,
) -> bool:
    """Advance last_green_sha only when the latest generation batch has all required issues PASS."""
    if batch_generation != current_generation:
        return False
    if not batch_issue_ids:
        return False
    for issue_id in batch_issue_ids:
        if issue_verdicts.get(issue_id) != ResultStatus.PASS:
            return False
    return True


def is_closure_authorized(has_closure_record: bool) -> bool:
    """Only SQLite issue_closures grants closure authorization (never GitHub labels alone)."""
    return bool(has_closure_record)
