"""Pure parsers, validators, hashing, and secret redaction utilities (zero I/O)."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import yaml
from jsonschema import Draft202012Validator

from role_hub.core.models import (
    HEADLESS_ROLES,
    ROLE_RESULT_JSON_SCHEMA,
    SCHEMA_VERSION,
    ArtifactIndex,
    ChecklistItem,
    ErrorCode,
    ResultStatus,
    RoleResult,
    SignoffAction,
    TaskMode,
)

ARTIFACT_BEGIN = "<!-- role-hub:artifact-index:begin -->"
ARTIFACT_END = "<!-- role-hub:artifact-index:end -->"
_YAML_FENCE_RE = re.compile(r"```(?:yaml|yml)\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)

CHECKLIST_LINE_RE = re.compile(r"^- \[( |x)\] \[(UI|QA|ARCH|PM|SEC)-([1-9][0-9]*)\] (.+?) — (.+)$")
CHECKLIST_ID_RE = re.compile(r"^(UI|QA|ARCH|PM|SEC)-([1-9][0-9]*)$")

SIGNOFF_MARKER_RE = re.compile(
    r"<!--\s*role-hub:signoff\s+role=(architect|designer|qa|security)\s+sha=([0-9a-f]{40})\s+status=(PASS|STALE|REVOKED)\s*-->"
)

FORBIDDEN_AUTO_CLOSE_RE = re.compile(
    r"(?i)\b(?:closes|closed|close|fixes|fixed|fix|resolves|resolved|resolve)"
    r"(?:\s*:\s*|\s+)(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#([0-9]+)\b"
)
ALLOWED_REF_RE = re.compile(r"(?i)\b(?:refs|ref)\s+#([0-9]+)\b")
HEX_SHA40_RE = re.compile(r"^[0-9a-f]{40}\Z")
PROJECT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}\Z")

_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{20,}\b"), "[REDACTED_TG_TOKEN]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-+/=]{12,}"), r"\1[REDACTED_TOKEN]"),
    (re.compile(r"/(?:Users|home)/[^/\s'\"]+"), "<HOME>"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL), "[REDACTED_KEY]"),
)

_ARTIFACT_STR_FIELDS = (
    "prd",
    "prototype",
    "design_canvas",
    "design_doc",
    "tokens",
    "adr",
    "openapi",
    "test_plan",
)
_ARTIFACT_ALLOWED_KEYS = frozenset({"schemaVersion", *_ARTIFACT_STR_FIELDS, "test_routes", "test_ids", "prs"})

_ROLE_RESULT_VALIDATOR = Draft202012Validator(ROLE_RESULT_JSON_SCHEMA)


def _is_strict_int(value: Any) -> bool:
    return type(value) is int


def compute_request_hash(payload: Any) -> str:
    """Compute canonical SHA-256 hex digest for idempotency payload verification."""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def is_valid_sha40(value: Any) -> bool:
    return isinstance(value, str) and bool(HEX_SHA40_RE.match(value))


def is_valid_project_id(value: Any) -> bool:
    return isinstance(value, str) and bool(PROJECT_ID_RE.match(value)) and ".." not in value


def validate_relative_artifact_path(raw: Any) -> tuple[bool, str]:
    """Pure lexical check rejecting absolute paths, traversal segments, backslashes, and NUL bytes."""
    if not isinstance(raw, str) or not raw.strip():
        return False, "artifact path must be a non-empty string"
    if raw == "N/A":
        return True, ""
    if raw.startswith("http://") or raw.startswith("https://"):
        return True, ""
    if "\x00" in raw:
        return False, "artifact path must not contain NUL byte"
    if "\\" in raw:
        return False, "artifact path must use POSIX '/' separators"
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        return False, "artifact path must be relative"
    segments = raw.split("/")
    for seg in segments:
        if seg in ("..", ""):
            return False, f"artifact path contains disallowed segment '{seg}'"
    return True, ""


def extract_artifact_index(issue_body: str) -> tuple[ArtifactIndex | None, ErrorCode | None, str | None]:
    """Extract and strictly validate the artifact-index YAML block from an Issue body."""
    if not isinstance(issue_body, str):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "issue body must be a string"
    start = issue_body.find(ARTIFACT_BEGIN)
    if start == -1:
        return None, ErrorCode.ERR_CONTRACT_INVALID, "missing artifact-index begin marker"
    end = issue_body.find(ARTIFACT_END, start + len(ARTIFACT_BEGIN))
    if end == -1:
        return None, ErrorCode.ERR_CONTRACT_INVALID, "missing artifact-index end marker"
    block = issue_body[start + len(ARTIFACT_BEGIN) : end]
    fence = _YAML_FENCE_RE.search(block)
    raw_yaml = fence.group(1) if fence else block.strip()
    try:
        parsed = yaml.safe_load(raw_yaml)
    except yaml.YAMLError as exc:
        return None, ErrorCode.ERR_CONTRACT_INVALID, f"invalid artifact-index YAML: {exc}"
    if not isinstance(parsed, dict):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "artifact-index YAML must be a mapping"
    unknown = set(parsed.keys()) - _ARTIFACT_ALLOWED_KEYS
    if unknown:
        return None, ErrorCode.ERR_CONTRACT_INVALID, f"unknown artifact-index keys: {sorted(unknown)}"
    sv = parsed.get("schemaVersion")
    if not _is_strict_int(sv) or sv != SCHEMA_VERSION:
        return None, ErrorCode.ERR_CONTRACT_INVALID, f"artifact-index schemaVersion must be {SCHEMA_VERSION}"

    str_values: dict[str, str] = {}
    for key in _ARTIFACT_STR_FIELDS:
        val = parsed.get(key)
        if not isinstance(val, str) or not val.strip():
            return None, ErrorCode.ERR_CONTRACT_INVALID, f"artifact-index '{key}' must be a non-empty string"
        ok, err = validate_relative_artifact_path(val)
        if not ok:
            return None, ErrorCode.ERR_CONTRACT_INVALID, f"artifact-index '{key}' invalid: {err}"
        str_values[key] = val

    test_routes = parsed.get("test_routes")
    if not isinstance(test_routes, list) or not all(isinstance(r, str) for r in test_routes):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "artifact-index 'test_routes' must be a list of strings"

    test_ids = parsed.get("test_ids")
    if not isinstance(test_ids, list) or not all(isinstance(t, str) for t in test_ids):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "artifact-index 'test_ids' must be a list of strings"

    prs = parsed.get("prs")
    if not isinstance(prs, list) or not all(_is_strict_int(p) and p > 0 for p in prs):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "artifact-index 'prs' must be a list of positive ints"

    return (
        ArtifactIndex(
            schema_version=sv,
            prd=str_values["prd"],
            prototype=str_values["prototype"],
            design_canvas=str_values["design_canvas"],
            design_doc=str_values["design_doc"],
            tokens=str_values["tokens"],
            adr=str_values["adr"],
            openapi=str_values["openapi"],
            test_plan=str_values["test_plan"],
            test_routes=tuple(test_routes),
            test_ids=tuple(test_ids),
            prs=tuple(prs),
        ),
        None,
        None,
    )


def parse_checklist_lines(text: str) -> list[ChecklistItem]:
    """Parse checklist lines strictly matching the glossary/contract regex."""
    items: list[ChecklistItem] = []
    if not isinstance(text, str):
        return items
    for line in text.splitlines():
        match = CHECKLIST_LINE_RE.match(line.strip())
        if not match:
            continue
        mark, prefix, num_str, location, detail = match.groups()
        num = int(num_str)
        items.append(
            ChecklistItem(
                item_id=f"{prefix}-{num}",
                prefix=prefix,
                number=num,
                checked=(mark == "x"),
                text=f"{location} — {detail}",
            )
        )
    return items


def parse_signoff_marker(text: str) -> dict[str, str] | None:
    """Parse the human-readable signoff mirror marker (never used as closure trust root)."""
    if not isinstance(text, str):
        return None
    match = SIGNOFF_MARKER_RE.search(text)
    if not match:
        return None
    return {"role": match.group(1), "sha": match.group(2), "status": match.group(3)}


def format_signoff_marker(role_id: str, sha: str, status: str) -> str:
    return f"<!-- role-hub:signoff role={role_id} sha={sha} status={status} -->"


def find_forbidden_auto_close_refs(text: str) -> list[int]:
    """Return issue IDs referenced via forbidden Closes/Fixes/Resolves keywords."""
    if not isinstance(text, str):
        return []
    return [int(m.group(1)) for m in FORBIDDEN_AUTO_CLOSE_RE.finditer(text)]


def find_allowed_refs(text: str) -> list[int]:
    """Return issue IDs referenced via allowed Refs/Ref keywords."""
    if not isinstance(text, str):
        return []
    return [int(m.group(1)) for m in ALLOWED_REF_RE.finditer(text)]


def validate_role_result(payload: Any) -> tuple[RoleResult | None, ErrorCode | None, str | None]:
    """Validate untrusted role JSON output against role_result.schema.json (Fail-Closed)."""
    if not isinstance(payload, dict):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "role result must be a JSON object"
    errors = sorted(_ROLE_RESULT_VALIDATOR.iter_errors(payload), key=lambda e: list(e.path))
    if errors:
        first = errors[0]
        loc = ".".join(str(p) for p in first.path) or "<root>"
        return None, ErrorCode.ERR_CONTRACT_INVALID, f"invalid role result at {loc}: {first.message}"

    artifacts: list[str] = []
    for raw_art in payload["artifacts"]:
        ok, err = validate_relative_artifact_path(raw_art)
        if not ok:
            return None, ErrorCode.ERR_CONTRACT_INVALID, f"invalid artifact path '{raw_art}': {err}"
        artifacts.append(raw_art)

    items: list[ChecklistItem] = []
    for raw_item in payload["checklistItems"]:
        id_match = CHECKLIST_ID_RE.match(raw_item["id"])
        if not id_match:
            return None, ErrorCode.ERR_CONTRACT_INVALID, f"invalid checklist id '{raw_item['id']}'"
        prefix, num_str = id_match.groups()
        items.append(
            ChecklistItem(
                item_id=raw_item["id"],
                prefix=prefix,
                number=int(num_str),
                checked=bool(raw_item["checked"]),
                text=raw_item["text"],
            )
        )

    return (
        RoleResult(
            schema_version=payload["schemaVersion"],
            role=payload["role"],
            status=ResultStatus(payload["status"]),
            summary=payload["summary"],
            artifacts=tuple(artifacts),
            checklist_items=tuple(items),
            signoff_action=SignoffAction(payload["signoffAction"]),
            needs_owner=bool(payload["needsOwner"]),
            head_sha=payload.get("headSha"),
            owner_reason=payload.get("ownerReason"),
        ),
        None,
        None,
    )


def validate_tg_update(payload: Any) -> tuple[dict[str, Any] | None, ErrorCode | None, str | None]:
    """Fail-Closed structural validation for incoming Telegram Bot API Update payloads."""
    if not isinstance(payload, dict):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram update must be a dict"
    update_id = payload.get("update_id")
    if not _is_strict_int(update_id) or update_id < 0:
        return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram update_id must be a non-negative int"

    if "callback_query" in payload:
        cb = payload.get("callback_query")
        if not isinstance(cb, dict):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram callback_query must be a dict"
        callback_id = cb.get("id")
        if not isinstance(callback_id, str) or not callback_id.strip():
            return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram callback_query.id must be a non-empty string"
        sender = cb.get("from")
        if not isinstance(sender, dict) or not _is_strict_int(sender.get("id")):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram callback_query.from.id must be an int"
        data = cb.get("data")
        if not isinstance(data, str) or not data.strip():
            return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram callback_query.data must be a non-empty string"
        if len(data.encode("utf-8")) > 64:
            return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram callback_query.data exceeds 64 bytes"
        message = cb.get("message")
        if not isinstance(message, dict):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram callback_query missing message object"
        msg_id = message.get("message_id")
        chat = message.get("chat")
        if not _is_strict_int(msg_id) or msg_id <= 0:
            return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram callback_query.message.message_id must be positive"
        if not isinstance(chat, dict) or not _is_strict_int(chat.get("id")):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram callback_query.message.chat.id must be an int"
        thread_id = message.get("message_thread_id")
        if thread_id is not None and not _is_strict_int(thread_id):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram message_thread_id must be an int"
        return (
            {
                "kind": "callback_query",
                "update_id": update_id,
                "callback_id": callback_id,
                "message_id": msg_id,
                "chat_id": chat["id"],
                "thread_id": thread_id,
                "from_id": sender["id"],
                "from_is_bot": bool(sender.get("is_bot", False)),
                "data": data,
            },
            None,
            None,
        )

    message = payload.get("message")
    if not isinstance(message, dict):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram update missing message object"
    msg_id = message.get("message_id")
    chat = message.get("chat")
    sender = message.get("from")
    if not _is_strict_int(msg_id) or msg_id <= 0:
        return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram message_id must be a positive int"
    if not isinstance(chat, dict) or not _is_strict_int(chat.get("id")):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram chat.id must be an int"
    if not isinstance(sender, dict) or not _is_strict_int(sender.get("id")):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram from.id must be an int"
    text = message.get("text", "")
    if not isinstance(text, str):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram message.text must be a string"
    caption = message.get("caption", "")
    if not isinstance(caption, str):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram message.caption must be a string"
    effective_text = text if text.strip() else caption
    thread_id = message.get("message_thread_id")
    if thread_id is not None and not _is_strict_int(thread_id):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "telegram message_thread_id must be an int"
    reply_msg = message.get("reply_to_message")
    reply_to_message_id: int | None = None
    if isinstance(reply_msg, dict):
        rmid = reply_msg.get("message_id")
        if _is_strict_int(rmid) and rmid > 0:
            reply_to_message_id = rmid
    photo_file_id: str | None = None
    raw_photos = message.get("photo")
    if isinstance(raw_photos, list) and raw_photos:
        last_photo = raw_photos[-1]
        if isinstance(last_photo, dict):
            fid = last_photo.get("file_id")
            if isinstance(fid, str) and fid.strip():
                photo_file_id = fid.strip()
    document: dict[str, str] | None = None
    raw_doc = message.get("document")
    if isinstance(raw_doc, dict):
        dfid = raw_doc.get("file_id")
        if isinstance(dfid, str) and dfid.strip():
            document = {
                "file_id": dfid.strip(),
                "file_name": str(raw_doc.get("file_name") or ""),
                "mime_type": str(raw_doc.get("mime_type") or ""),
            }
    has_voice = isinstance(message.get("voice"), dict)
    return (
        {
            "kind": "message",
            "update_id": update_id,
            "message_id": msg_id,
            "chat_id": chat["id"],
            "thread_id": thread_id,
            "reply_to_message_id": reply_to_message_id,
            "from_id": sender["id"],
            "from_is_bot": bool(sender.get("is_bot", False)),
            "text": effective_text,
            "photo_file_id": photo_file_id,
            "document": document,
            "has_voice": has_voice,
        },
        None,
        None,
    )


def validate_bridge_request(payload: Any) -> tuple[dict[str, Any] | None, ErrorCode | None, str | None]:
    """Fail-Closed structural validation for Unix-socket bridge IPC requests."""
    if not isinstance(payload, dict):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "bridge request must be a JSON object"
    if payload.get("schemaVersion") != SCHEMA_VERSION or type(payload.get("schemaVersion")) is not int:
        return None, ErrorCode.ERR_CONTRACT_INVALID, f"bridge schemaVersion must be {SCHEMA_VERSION}"
    action = payload.get("action")
    if action not in ("send", "wait", "inbox", "status", "ticket_create", "tickets"):
        return None, ErrorCode.ERR_CONTRACT_INVALID, f"unsupported bridge action: {action!r}"

    if action == "send":
        project_id = payload.get("project")
        issue_id = payload.get("issue")
        to_role = payload.get("to")
        mode = payload.get("mode")
        message = payload.get("message")
        idem_key = payload.get("idempotencyKey")
        artifacts = payload.get("artifacts", [])
        if not is_valid_project_id(project_id):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "invalid project identifier"
        if not _is_strict_int(issue_id) or issue_id <= 0:
            return None, ErrorCode.ERR_CONTRACT_INVALID, "issue must be a positive integer"
        if to_role not in HEADLESS_ROLES:
            return None, ErrorCode.ERR_CONTRACT_INVALID, f"unsupported target role: {to_role!r}"
        if mode not in (TaskMode.SYNC_WAIT.value, TaskMode.ASYNC_FIRE.value):
            return None, ErrorCode.ERR_CONTRACT_INVALID, f"unsupported bridge mode: {mode!r}"
        if not isinstance(message, str) or not message.strip():
            return None, ErrorCode.ERR_CONTRACT_INVALID, "message must be a non-empty string"
        if not isinstance(idem_key, str) or not idem_key.strip():
            return None, ErrorCode.ERR_CONTRACT_INVALID, "idempotencyKey must be a non-empty string"
        if not isinstance(artifacts, list):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "artifacts must be a list"
        for art in artifacts:
            ok, err = validate_relative_artifact_path(art)
            if not ok:
                return None, ErrorCode.ERR_CONTRACT_INVALID, f"invalid artifact path: {err}"
    elif action == "wait":
        task_id = payload.get("taskId")
        timeout = payload.get("timeout", 180)
        if not isinstance(task_id, str) or not task_id.strip():
            return None, ErrorCode.ERR_CONTRACT_INVALID, "taskId must be a non-empty string"
        if not _is_strict_int(timeout) or timeout <= 0 or timeout > 3600:
            return None, ErrorCode.ERR_CONTRACT_INVALID, "timeout must be an integer between 1 and 3600"
    elif action == "inbox":
        project_id = payload.get("project")
        if not is_valid_project_id(project_id):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "invalid project identifier"
        issue_id = payload.get("issue")
        if issue_id is not None and (not _is_strict_int(issue_id) or issue_id <= 0):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "issue must be a positive integer"
    elif action == "status":
        project_id = payload.get("project")
        if project_id is not None and not is_valid_project_id(project_id):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "invalid project identifier"
    elif action == "ticket_create":
        from role_hub.core.tickets import validate_desktop_extra_labels

        project_id = payload.get("project")
        title = payload.get("title")
        ticket_type = payload.get("type", "feature")
        idem_key = payload.get("idempotencyKey")
        summary = payload.get("summary", "")
        if not is_valid_project_id(project_id):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "invalid project identifier"
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 120:
            return None, ErrorCode.ERR_CONTRACT_INVALID, "title must be 1..120 characters"
        if ticket_type not in ("feature", "bug", "chore"):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "type must be feature, bug, or chore"
        if not isinstance(idem_key, str) or not idem_key.strip():
            return None, ErrorCode.ERR_CONTRACT_INVALID, "idempotencyKey must be a non-empty string"
        if summary is not None and not isinstance(summary, str):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "summary must be a string"
        for field_key in ("inScope", "outOfScope", "acceptance", "relatedRefs", "extraLabels"):
            val = payload.get(field_key, [])
            if val is not None and (not isinstance(val, list) or not all(isinstance(x, str) for x in val)):
                return None, ErrorCode.ERR_CONTRACT_INVALID, f"{field_key} must be a list of strings"
        extra_labels = [x.strip() for x in (payload.get("extraLabels") or []) if x.strip()]
        label_err = validate_desktop_extra_labels(extra_labels)
        if label_err is not None:
            return None, ErrorCode.ERR_CONTRACT_INVALID, label_err
    elif action == "tickets":
        project_id = payload.get("project")
        state = payload.get("state", "all")
        limit = payload.get("limit", 15)
        query = payload.get("query", "")
        if project_id is not None and not is_valid_project_id(project_id):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "invalid project identifier"
        if state not in ("open", "closed", "all"):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "state must be open, closed, or all"
        if not _is_strict_int(limit) or limit <= 0 or limit > 50:
            return None, ErrorCode.ERR_CONTRACT_INVALID, "limit must be an integer between 1 and 50"
        if query is not None and not isinstance(query, str):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "query must be a string"
    return payload, None, None


def redact_secrets(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Redact credentials, tokens, private keys, and local home paths from log/alert text."""
    if not isinstance(text, str):
        return ""
    sanitized = text
    for secret in extra_secrets:
        if secret:
            sanitized = sanitized.replace(secret, "[REDACTED_SECRET]")
    for pattern, repl in _REDACTION_PATTERNS:
        sanitized = pattern.sub(repl, sanitized)
    return sanitized
