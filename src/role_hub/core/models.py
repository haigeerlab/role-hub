"""Pure data models, enums, error codes, and authoritative JSON schemas."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

SCHEMA_VERSION = 1
TICKET_CREATE_CONTRACT_VERSION = 2


class RoleId(str, Enum):
    OWNER = "owner"
    PRODUCT = "product"
    DESIGNER = "designer"
    ARCHITECT = "architect"
    DEVELOPER = "developer"
    DEV_FEATURE = "dev-feature"
    DEV_HOTFIX = "dev-hotfix"
    QA = "qa"
    SECURITY = "security"


HEADLESS_ROLES = frozenset(
    {
        RoleId.PRODUCT.value,
        RoleId.DESIGNER.value,
        RoleId.ARCHITECT.value,
        RoleId.DEV_HOTFIX.value,
        RoleId.QA.value,
        RoleId.SECURITY.value,
    }
)


class PermissionLevel(str, Enum):
    OWNER = "owner"
    COLLABORATOR = "collaborator"
    IGNORED = "ignored"


class ResultStatus(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    BLOCKED = "BLOCKED"
    STALE = "STALE"
    SKIPPED = "SKIPPED"


class TaskStatus(str, Enum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    PASS = "PASS"
    FAIL = "FAIL"
    BLOCKED = "BLOCKED"
    STALE = "STALE"
    SKIPPED = "SKIPPED"
    CANCELLED = "CANCELLED"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"


class TaskMode(str, Enum):
    SYNC_WAIT = "sync_wait"
    ASYNC_FIRE = "async_fire"
    TG_MENTION = "tg_mention"
    REGRESSION = "regression"


class SignoffAction(str, Enum):
    NONE = "NONE"
    GRANT = "GRANT"
    REVOKE = "REVOKE"
    REQUEST_CLOSE = "REQUEST_CLOSE"


class SignoffStatus(str, Enum):
    PASS = "PASS"
    STALE = "STALE"
    REVOKED = "REVOKED"


class IdemState(str, Enum):
    IN_PROGRESS = "IN_PROGRESS"
    SUCCEEDED = "SUCCEEDED"
    FAILED_RETRYABLE = "FAILED_RETRYABLE"
    FAILED_TERMINAL = "FAILED_TERMINAL"


class StageLabel(str, Enum):
    PREP = "stage:prep"
    IN_DEV = "stage:in-dev"
    IN_STAGING = "stage:in-staging"
    CHANGES_REQUESTED = "stage:changes-requested"


ALL_STAGE_LABELS = frozenset(stage.value for stage in StageLabel)


class TypeLabel(str, Enum):
    FEATURE = "type:feature"
    BUG = "type:bug"
    CHORE = "type:chore"
    FOLLOWUP = "type:followup"


ALL_TYPE_LABELS = frozenset(label.value for label in TypeLabel)


class CloseReason(str, Enum):
    QA_PASS = "qa_pass"
    RELEASED = "released"
    CANCELLED = "cancelled"
    OVERRIDE_CLOSE = "override_close"
    INVALID = "invalid"
    DUPLICATE = "duplicate"


class ErrorCode(str, Enum):
    ERR_AUTH_DENIED = "ERR_AUTH_DENIED"
    ERR_QUOTA_EXCEEDED = "ERR_QUOTA_EXCEEDED"
    ERR_AGY_OFFLINE = "ERR_AGY_OFFLINE"
    ERR_CIRCUIT_OPEN = "ERR_CIRCUIT_OPEN"
    ERR_WORKTREE_CONFLICT = "ERR_WORKTREE_CONFLICT"
    ERR_SIGNOFF_MISSING = "ERR_SIGNOFF_MISSING"
    ERR_SIGNOFF_INVALIDATED = "ERR_SIGNOFF_INVALIDATED"
    ERR_TIMEOUT = "ERR_TIMEOUT"
    ERR_LOCK_BUSY = "ERR_LOCK_BUSY"
    ERR_CONTRACT_INVALID = "ERR_CONTRACT_INVALID"


ROLE_DISPLAY_NAMES: dict[str, str] = {
    RoleId.OWNER.value: "Owner",
    RoleId.PRODUCT.value: "产品",
    RoleId.DESIGNER.value: "设计师",
    RoleId.ARCHITECT.value: "架构师",
    RoleId.DEVELOPER.value: "开发",
    RoleId.DEV_FEATURE.value: "主开发",
    RoleId.DEV_HOTFIX.value: "热修开发",
    RoleId.QA.value: "测试",
    RoleId.SECURITY.value: "安全审计",
}

ROLE_SIGNOFF_LABELS: dict[str, str] = {
    RoleId.ARCHITECT.value: "signoff:arch",
    RoleId.DESIGNER.value: "signoff:design",
    RoleId.QA.value: "signoff:qa",
    RoleId.SECURITY.value: "signoff:security",
}

ROLE_CHECKLIST_PREFIXES: dict[str, str] = {
    RoleId.PRODUCT.value: "PM",
    RoleId.DESIGNER.value: "UI",
    RoleId.ARCHITECT.value: "ARCH",
    RoleId.QA.value: "QA",
    RoleId.SECURITY.value: "SEC",
}

STANDARD_GITHUB_LABELS: tuple[dict[str, str], ...] = (
    {"name": "type:feature", "color": "1d76db", "description": "role-hub: feature request"},
    {"name": "type:bug", "color": "d73a4a", "description": "role-hub: bug fix"},
    {"name": "type:chore", "color": "6f42c1", "description": "role-hub: chore or governance decision"},
    {"name": "type:followup", "color": "5319e7", "description": "role-hub: follow-up item"},
    {"name": "stage:prep", "color": "c5def5", "description": "role-hub stage: preparation"},
    {"name": "stage:in-dev", "color": "0e8a16", "description": "role-hub stage: in development"},
    {"name": "stage:in-staging", "color": "fbca04", "description": "role-hub stage: in staging"},
    {"name": "stage:changes-requested", "color": "d93f0b", "description": "role-hub stage: changes requested"},
    {"name": "needs:qa", "color": "0075ca", "description": "role-hub gate: requires QA verification"},
    {"name": "needs:arch", "color": "bfd4f2", "description": "role-hub gate: requires architect review"},
    {"name": "needs:security", "color": "d93f0b", "description": "role-hub gate: requires security audit"},
    {"name": "ui-change", "color": "f9d0c4", "description": "role-hub gate: includes UI changes"},
    {"name": "signoff:arch", "color": "0e8a16", "description": "role-hub signoff: architect approved"},
    {"name": "signoff:design", "color": "0e8a16", "description": "role-hub signoff: designer approved"},
    {"name": "signoff:qa", "color": "0e8a16", "description": "role-hub signoff: QA passed"},
    {"name": "signoff:security", "color": "0e8a16", "description": "role-hub signoff: security approved"},
    {"name": "status:ready-for-prod", "color": "0e8a16", "description": "role-hub status: ready for production"},
    {"name": "priority:p0", "color": "b60205", "description": "role-hub priority: urgent P0"},
    {"name": "override:closed", "color": "e99695", "description": "role-hub: owner override closed"},
    {"name": "cancelled", "color": "cfd3d7", "description": "role-hub: cancelled by owner"},
)
STANDARD_GITHUB_LABEL_NAMES: frozenset[str] = frozenset(item["name"] for item in STANDARD_GITHUB_LABELS)

ROLE_RESULT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "schemaVersion",
        "role",
        "status",
        "summary",
        "artifacts",
        "checklistItems",
        "signoffAction",
        "needsOwner",
    ],
    "properties": {
        "schemaVersion": {"type": "integer", "const": 1},
        "role": {"type": "string", "enum": sorted(HEADLESS_ROLES)},
        "status": {"type": "string", "enum": [s.value for s in ResultStatus]},
        "summary": {"type": "string", "maxLength": 400},
        "artifacts": {"type": "array", "items": {"type": "string"}},
        "checklistItems": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["id", "checked", "text"],
                "properties": {
                    "id": {"type": "string", "pattern": "^(UI|QA|ARCH|PM|SEC)-[1-9][0-9]*$"},
                    "checked": {"type": "boolean"},
                    "text": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        "signoffAction": {"type": "string", "enum": [a.value for a in SignoffAction]},
        "headSha": {"type": ["string", "null"], "pattern": "^[0-9a-f]{40}$"},
        "needsOwner": {"type": "boolean"},
        "ownerReason": {"type": ["string", "null"]},
    },
    "additionalProperties": False,
}


@dataclass(frozen=True)
class EnvelopeError:
    code: str
    message: str
    retryable: bool = False
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class Envelope:
    ok: bool
    data: dict[str, Any] | None
    error: EnvelopeError | None
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schemaVersion": self.schema_version,
            "ok": self.ok,
            "data": self.data if self.ok else None,
            "error": None if self.ok or self.error is None else self.error.to_dict(),
        }


def ok_envelope(data: dict[str, Any] | None = None) -> Envelope:
    return Envelope(ok=True, data={} if data is None else data, error=None)


def error_envelope(
    code: ErrorCode | str,
    message: str,
    *,
    retryable: bool = False,
    details: dict[str, Any] | None = None,
) -> Envelope:
    err_code = code.value if isinstance(code, ErrorCode) else str(code)
    return Envelope(
        ok=False,
        data=None,
        error=EnvelopeError(
            code=err_code,
            message=message,
            retryable=retryable,
            details={} if details is None else details,
        ),
    )


@dataclass(frozen=True)
class ArtifactIndex:
    schema_version: int
    prd: str
    prototype: str
    design_canvas: str
    design_doc: str
    tokens: str
    adr: str
    openapi: str
    test_plan: str
    test_routes: tuple[str, ...]
    test_ids: tuple[str, ...]
    prs: tuple[int, ...]


@dataclass(frozen=True)
class ChecklistItem:
    item_id: str
    prefix: str
    number: int
    checked: bool
    text: str


@dataclass(frozen=True)
class RoleResult:
    schema_version: int
    role: str
    status: ResultStatus
    summary: str
    artifacts: tuple[str, ...]
    checklist_items: tuple[ChecklistItem, ...]
    signoff_action: SignoffAction
    needs_owner: bool
    head_sha: str | None = None
    owner_reason: str | None = None


@dataclass(frozen=True)
class SignoffRecord:
    project_id: str
    issue_id: int
    role_id: str
    task_id: str
    deploy_sha: str
    status: SignoffStatus
    generation: int = 0


@dataclass(frozen=True)
class IssueSnapshot:
    project_id: str
    issue_id: int
    labels: frozenset[str]
    is_open: bool = True
    deploy_sha: str | None = None
    generation: int = 0


@dataclass(frozen=True)
class TransitionEvent:
    event_type: str
    actor: str
    reason: str | None = None
    target_sha: str | None = None
    task_generation: int = 0
    duplicate_of: int | None = None
    has_artifact_index: bool = True
    has_four_step_chain: bool = True
    has_design_artifact: bool = True
    has_adr_artifact: bool = True
    has_forbidden_closes: bool = False
    pr_has_arch_signoff: bool = False
    checklist_items: tuple[ChecklistItem, ...] = ()
    unchecked_items: tuple[str, ...] = ()
    trusted_signoffs: dict[str, SignoffRecord] = field(default_factory=dict)


@dataclass(frozen=True)
class TransitionDecision:
    allowed: bool
    error_code: ErrorCode | None = None
    error_message: str | None = None
    labels_to_add: tuple[str, ...] = ()
    labels_to_remove: tuple[str, ...] = ()
    close_issue: bool = False
    close_reason: CloseReason | None = None
    destroy_sessions: bool = False
    create_followup_issue: bool = False
    followup_labels: tuple[str, ...] = ()
    grant_signoff_role: str | None = None
    revoke_signoff_roles: tuple[str, ...] = ()
    notify_roles: tuple[str, ...] = ()


@dataclass(frozen=True)
class RouteDecision:
    action: str  # ignore | auth_denied | command | mention | invalid
    permission: PermissionLevel
    target_role: str | None = None
    lane: str | None = None
    command: str | None = None
    args: tuple[str, ...] = ()
    error_code: ErrorCode | None = None
    reason: str = ""
    requires_owner_approval: bool = False


@dataclass(frozen=True)
class CircuitState:
    round_count: int
    is_open: bool
    error_code: ErrorCode | None = None
    last_summary: str | None = None


@dataclass(frozen=True)
class ProcessFingerprint:
    pgid: int
    proc_start_time: int
    cmd_fingerprint: str
