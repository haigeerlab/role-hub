"""Pure Telegram authorization, mention routing, and dual-lane conflict detection."""

from __future__ import annotations

import re
from typing import Any

from role_hub.core.models import (
    ErrorCode,
    PermissionLevel,
    RoleId,
    RouteDecision,
)

OWNER_ONLY_COMMANDS = frozenset(
    {"/approve", "/deployed", "/retry", "/fallback", "/cancel", "/override-close", "/pause", "/resume", "/bind"}
)
COLLABORATOR_COMMANDS = frozenset({"/status", "/projects"})
ALL_COMMANDS = OWNER_ONLY_COMMANDS | COLLABORATOR_COMMANDS

MENTION_ALIASES: dict[str, tuple[str, str | None]] = {
    "@product": (RoleId.PRODUCT.value, None),
    "@产品": (RoleId.PRODUCT.value, None),
    "@designer": (RoleId.DESIGNER.value, None),
    "@设计": (RoleId.DESIGNER.value, None),
    "@设计师": (RoleId.DESIGNER.value, None),
    "@architect": (RoleId.ARCHITECT.value, None),
    "@架构": (RoleId.ARCHITECT.value, None),
    "@架构师": (RoleId.ARCHITECT.value, None),
    "@qa": (RoleId.QA.value, None),
    "@测试": (RoleId.QA.value, None),
    "@developer": (RoleId.DEVELOPER.value, None),
    "@开发": (RoleId.DEVELOPER.value, None),
    "@热修开发": (RoleId.DEV_HOTFIX.value, RoleId.DEV_HOTFIX.value),
    "@热修值班": (RoleId.DEV_HOTFIX.value, RoleId.DEV_HOTFIX.value),
    "@hotfix": (RoleId.DEV_HOTFIX.value, RoleId.DEV_HOTFIX.value),
    "@security": (RoleId.SECURITY.value, None),
    "@安全": (RoleId.SECURITY.value, None),
    "@安全审计": (RoleId.SECURITY.value, None),
}

_MENTION_RE = re.compile(r"@[\w\u4e00-\u9fff-]+")
_COMMAND_RE = re.compile(r"^(/[a-z-]+)(?:@[A-Za-z0-9_]+)?(?:\s+(.*))?$", re.DOTALL)
_PROJECT_TAG_RE = re.compile(r"\[([A-Za-z0-9][A-Za-z0-9._-]{0,63})\]")


def extract_explicit_project_tag(
    text: str,
    project_ids: frozenset[str] | set[str] | tuple[str, ...] | list[str],
) -> str | None:
    """Extract an explicit project_id from `[<project_id>]` or `/bind|/status <project_id>`."""
    allowed = set(project_ids)
    stripped = text.strip()
    cmd_match = _COMMAND_RE.match(stripped)
    if cmd_match:
        cmd = cmd_match.group(1).lower()
        raw_args = (cmd_match.group(2) or "").strip()
        if cmd in ("/bind", "/status") and raw_args:
            first = raw_args.split()[0]
            if first in allowed:
                return first
    for match in _PROJECT_TAG_RE.findall(stripped):
        if match in allowed:
            return match
    return None


def resolve_chat_project(
    *,
    chat_projects: tuple[str, ...] | list[str],
    thread_id: int | None,
    text: str,
    static_topic_map: dict[int, str],
    dynamic_binding: tuple[str, str] | None = None,
) -> tuple[str | None, str | None, str]:
    """Resolve target (project_id, bound_lane, reason) for single- or multi-project chats.

    Priority in multi-project chats:
    1) explicit `[<project_id>]` tag or `/bind|/status <project_id>`
    2) dynamic SQLite `topic_bindings` entry
    3) static `topic_ids` / `default_thread_id` mapping
    4) Fail-Closed (`None`, `None`, `"ambiguous_multi_project_chat"`)
    """
    if not chat_projects:
        return None, None, "unbound_chat"
    if len(chat_projects) == 1:
        pid = chat_projects[0]
        lane = dynamic_binding[1] if (dynamic_binding and dynamic_binding[0] == pid) else None
        return pid, lane, "single_project_chat"

    explicit = extract_explicit_project_tag(text, chat_projects)
    if explicit is not None:
        return explicit, None, "explicit_project_tag"
    if dynamic_binding is not None and dynamic_binding[0] in chat_projects:
        return dynamic_binding[0], dynamic_binding[1], "dynamic_topic_binding"
    if thread_id is not None and thread_id in static_topic_map:
        mapped = static_topic_map[thread_id]
        if mapped in chat_projects:
            return mapped, None, "static_topic_binding"
    return None, None, "ambiguous_multi_project_chat"


def classify_tg_user(
    user_id: int,
    owner_tg_ids: frozenset[int] | set[int] | tuple[int, ...],
    collaborator_tg_ids: frozenset[int] | set[int] | tuple[int, ...],
) -> PermissionLevel:
    if user_id in owner_tg_ids:
        return PermissionLevel.OWNER
    if user_id in collaborator_tg_ids:
        return PermissionLevel.COLLABORATOR
    return PermissionLevel.IGNORED


def _resolve_mention(text: str) -> tuple[str | None, str | None]:
    for token in _MENTION_RE.findall(text):
        key = token.lower()
        if key in MENTION_ALIASES:
            return MENTION_ALIASES[key]
    return None, None


def parse_tg_intent(
    *,
    from_id: int,
    from_is_bot: bool,
    text: str,
    thread_id: int | None,
    owner_tg_ids: frozenset[int] | set[int] | tuple[int, ...],
    collaborator_tg_ids: frozenset[int] | set[int] | tuple[int, ...],
    feature_topic_ids: frozenset[int] | set[int] | dict[int, int] = (),
) -> RouteDecision:
    """Classify authorization, silence non-@ chatter, and route commands or dual-lane mentions."""
    if from_is_bot:
        return RouteDecision(action="ignore", permission=PermissionLevel.IGNORED, reason="ignore bot self-message")

    perm = classify_tg_user(from_id, owner_tg_ids, collaborator_tg_ids)
    if perm == PermissionLevel.IGNORED:
        return RouteDecision(
            action="auth_denied",
            permission=perm,
            error_code=ErrorCode.ERR_AUTH_DENIED,
            reason="unauthorized telegram user id",
        )

    stripped = text.strip()
    if not stripped:
        return RouteDecision(action="ignore", permission=perm, reason="empty message")

    cmd_match = _COMMAND_RE.match(stripped)
    if cmd_match:
        cmd = cmd_match.group(1).lower()
        raw_args = (cmd_match.group(2) or "").strip()
        args = tuple(raw_args.split()) if raw_args else ()
        if cmd not in ALL_COMMANDS:
            return RouteDecision(
                action="ignore",
                permission=perm,
                reason=f"unknown command {cmd}",
            )
        if perm == PermissionLevel.COLLABORATOR and cmd in OWNER_ONLY_COMMANDS:
            return RouteDecision(
                action="auth_denied",
                permission=perm,
                command=cmd,
                args=args,
                error_code=ErrorCode.ERR_AUTH_DENIED,
                reason=f"collaborator cannot execute {cmd}",
            )
        return RouteDecision(action="command", permission=perm, command=cmd, args=args)

    target_role, explicit_lane = _resolve_mention(stripped)
    if target_role is None:
        return RouteDecision(action="ignore", permission=perm, reason="no @role mention or /command")

    # Enforce strict collaborator action boundary regardless of prompt text (AB-01).
    if perm == PermissionLevel.COLLABORATOR:
        if target_role in (
            RoleId.DEVELOPER.value,
            RoleId.DEV_HOTFIX.value,
            RoleId.ARCHITECT.value,
            RoleId.DESIGNER.value,
            RoleId.PRODUCT.value,
            RoleId.SECURITY.value,
        ):
            return RouteDecision(
                action="auth_denied",
                permission=perm,
                target_role=target_role,
                error_code=ErrorCode.ERR_AUTH_DENIED,
                reason="collaborator can only trigger qa read-only reproduction",
            )
        if target_role == RoleId.QA.value:
            return RouteDecision(
                action="mention",
                permission=perm,
                target_role=RoleId.QA.value,
                lane="readonly-repro",
                requires_owner_approval=True,
                reason="collaborator bug reproduction routed to qa --mode plan",
            )

    if target_role == RoleId.DEVELOPER.value:
        is_feature_topic = thread_id is not None and thread_id in feature_topic_ids
        lane = RoleId.DEV_FEATURE.value if is_feature_topic else RoleId.DEV_HOTFIX.value
        return RouteDecision(action="mention", permission=perm, target_role=lane, lane=lane)

    return RouteDecision(
        action="mention",
        permission=perm,
        target_role=target_role,
        lane=explicit_lane,
    )


_DASHBOARD_ACTIONS = frozenset({"dash:refresh_assets", "dash:refresh_active", "dash:toggle_pause"})
_ACTION_TOKEN_RE = re.compile(r"^act:([A-Za-z0-9_]{1,32})\Z")


def parse_callback_action(
    *,
    from_id: int,
    from_is_bot: bool,
    data: str,
    owner_tg_ids: frozenset[int] | set[int] | tuple[int, ...],
) -> dict[str, Any]:
    """Fail-Closed authorization and action parser for Telegram InlineKeyboard callbacks."""
    if from_is_bot or from_id not in owner_tg_ids:
        return {
            "allowed": False,
            "action": None,
            "action_id": None,
            "error_code": ErrorCode.ERR_AUTH_DENIED,
            "toast": "无操作权限（仅管理员可点）",
        }
    if data in _DASHBOARD_ACTIONS:
        return {
            "allowed": True,
            "action": data,
            "action_id": None,
            "error_code": None,
            "toast": "",
        }
    match = _ACTION_TOKEN_RE.match(data)
    if match:
        return {
            "allowed": True,
            "action": "one_shot",
            "action_id": match.group(1),
            "error_code": None,
            "toast": "",
        }
    return {
        "allowed": False,
        "action": None,
        "action_id": None,
        "error_code": ErrorCode.ERR_CONTRACT_INVALID,
        "toast": "无效或已失效的操作",
    }


def evaluate_conflict_routing(
    hotfix_target_files: tuple[str, ...] | list[str] | set[str],
    feature_dirty_files: tuple[str, ...] | list[str] | set[str],
    *,
    is_p0: bool = False,
) -> tuple[str, list[str], ErrorCode | None]:
    """Compute file intersection between dev-hotfix and dev-feature dirty files.

    Returns (decision, overlapping_files, error_code) where decision is one of:
    'proceed', 'defer_memo', or 'proceed_with_rebase_notice'.
    """
    norm_hotfix = {p.replace("\\", "/").removeprefix("./") for p in hotfix_target_files if p}
    norm_feature = {p.replace("\\", "/").removeprefix("./") for p in feature_dirty_files if p}
    overlap = sorted(norm_hotfix & norm_feature)
    if not overlap:
        return "proceed", [], None
    if is_p0:
        return "proceed_with_rebase_notice", overlap, ErrorCode.ERR_WORKTREE_CONFLICT
    return "defer_memo", overlap, ErrorCode.ERR_WORKTREE_CONFLICT
