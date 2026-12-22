"""Pure L1 helpers for desktop ticket creation, label diffing, and TG cards (C01 zero I/O)."""

from __future__ import annotations

import re
from typing import Any

from role_hub.core.cards import escape_html, truncate_html_lines
from role_hub.core.models import STANDARD_GITHUB_LABELS, ErrorCode

VALID_TICKET_TYPES = ("feature", "bug", "chore")
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_REMOTE_URL_RE = re.compile(
    r"^(?:https?|ssh|git)://(?:[^/@\s]+@)?[^/:\s]+(?::\d+)?/([^/\s]+/[^/\s]+?)(?:\.git)?/?\Z"
)
_REMOTE_SCP_RE = re.compile(r"^(?:[^/@:\s]+@)?[A-Za-z0-9][A-Za-z0-9._-]*:([^/\s]+/[^/\s]+?)(?:\.git)?/?\Z")
ALLOWED_DESKTOP_EXTRA_LABELS = frozenset(
    {
        "needs:arch",
        "needs:security",
        "ui-change",
        "priority:p0",
        "type:followup",
        "documentation",
        "enhancement",
    }
)
_TYPE_DISPLAY: dict[str, str] = {
    "feature": "功能需求",
    "bug": "缺陷修复",
    "chore": "治理 / 决策记录",
}


def _clean_str_list(
    raw: Any, field_name: str, *, max_items: int = 20, max_len: int = 300
) -> tuple[list[str] | None, str | None]:
    if raw is None:
        return [], None
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        return None, f"{field_name} must be a list of strings"
    out: list[str] = []
    for item in raw:
        val = " ".join(item.strip().split())
        if val:
            out.append(val[:max_len])
            if len(out) >= max_items:
                break
    return out, None


def validate_desktop_extra_labels(labels: list[str]) -> str | None:
    """Enforce C02: desktop ticket creation cannot inject signoff/stage/release labels."""
    for lbl in labels:
        if lbl.startswith("-") or lbl not in ALLOWED_DESKTOP_EXTRA_LABELS:
            return f"disallowed extra label: {lbl!r}"
    return None


def validate_repo_path_lexical(raw: Any) -> tuple[str | None, str | None]:
    """Pure lexical check requiring an absolute POSIX repo_path without traversal segments."""
    if not isinstance(raw, str) or not raw.strip():
        return None, "repo_path must be a non-empty string"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None, "repo_path must not contain control characters"
    if "\\" in raw:
        return None, "repo_path must use POSIX '/' separators"
    val = raw.strip()
    if not val.startswith("/"):
        return None, "repo_path must be an absolute POSIX path"
    if ".." in val.split("/"):
        return None, "repo_path must not contain '..' segments"
    cleaned = val.rstrip("/")
    if not cleaned:
        return None, "repo_path must not be the filesystem root"
    return cleaned, None


def normalize_git_remote_slug(raw_url: Any) -> str | None:
    """Extract normalized 'owner/repo' slug from HTTPS/SSH/git/SCP remote URLs (zero I/O)."""
    if not isinstance(raw_url, str):
        return None
    val = raw_url.strip()
    if not val or any(ch.isspace() or ord(ch) < 32 for ch in val):
        return None
    if val.lower().startswith("file:") or val.startswith("/"):
        return None
    match = _REMOTE_URL_RE.match(val) or _REMOTE_SCP_RE.match(val)
    if not match:
        return None
    slug = match.group(1)
    if not _REPO_SLUG_RE.match(slug) or ".." in slug:
        return None
    owner, repo = slug.split("/", 1)
    if owner == "." or repo == ".":
        return None
    return slug


def _norm_repo_root(path_str: str) -> str:
    return str(path_str or "").strip().rstrip("/")


def resolve_ticket_project(
    *,
    main_repo_root: str,
    origin_slug: str | None,
    configured_projects: list[dict[str, str]],
    requested_project: str | None = None,
) -> tuple[str | None, str | None]:
    """Derive and verify the unique onboarded project for a resolved git repository (Fail-Closed)."""
    norm_root = _norm_repo_root(main_repo_root)
    if not norm_root:
        return None, "unable to resolve repository root from repo_path"
    norm_slug = origin_slug.strip().lower() if isinstance(origin_slug, str) and origin_slug.strip() else ""

    path_matches: list[dict[str, str]] = []
    slug_matches: list[dict[str, str]] = []
    exact_matches: list[dict[str, str]] = []
    for entry in configured_projects:
        cfg_root = _norm_repo_root(entry.get("local_path", ""))
        cfg_repo = str(entry.get("repo", "")).strip().lower()
        hit_path = bool(cfg_root) and cfg_root == norm_root
        hit_slug = bool(norm_slug) and bool(cfg_repo) and cfg_repo == norm_slug
        if hit_path:
            path_matches.append(entry)
        if hit_slug:
            slug_matches.append(entry)
        if hit_path and hit_slug:
            exact_matches.append(entry)

    if not norm_slug:
        if path_matches:
            pid = path_matches[0]["project_id"]
            return None, f"repo_path matches local_path of '{pid}' but has no valid git origin remote"
        return None, "repo_path has no valid git origin remote and does not match any onboarded project"

    if len(exact_matches) == 1:
        derived = exact_matches[0]
        if requested_project is not None and requested_project != derived["project_id"]:
            return (
                None,
                f"repo_path belongs to project '{derived['project_id']}' ({derived['repo']}), "
                f"conflicting with requested project '{requested_project}'",
            )
        return derived["project_id"], None

    if len(exact_matches) > 1:
        ids = ", ".join(sorted(entry["project_id"] for entry in exact_matches))
        return None, f"ambiguous onboarded projects for repo_path: {ids}"

    if path_matches:
        matched = path_matches[0]
        return (
            None,
            f"repo_path matches local_path of '{matched['project_id']}' ({matched['repo']}), "
            f"but git origin is '{origin_slug}'",
        )
    if slug_matches:
        matched = slug_matches[0]
        return (
            None,
            f"repo_path git origin '{origin_slug}' matches '{matched['project_id']}', "
            "but main repository root does not match configured local_path",
        )
    if requested_project is not None:
        return (
            None,
            f"repo_path (origin '{origin_slug}') does not belong to any onboarded project; "
            f"refusing to create ticket under '{requested_project}'",
        )
    return None, f"repo_path (origin '{origin_slug}') does not belong to any onboarded project"


def evaluate_project_repo_consistency(
    *,
    configured_repo: str,
    configured_local_path: str,
    inspected_main_root: str | None,
    inspected_origin_slug: str | None,
    inspect_error: str | None,
) -> dict[str, Any]:
    """Evaluate doctor consistency between projects.yaml local_path/repo and inspected git identity."""
    if inspect_error:
        return {
            "ok": False,
            "status": "FAIL",
            "configuredRepo": configured_repo,
            "actualOrigin": None,
            "reason": inspect_error,
        }
    if not inspected_origin_slug:
        return {
            "ok": False,
            "status": "FAIL",
            "configuredRepo": configured_repo,
            "actualOrigin": None,
            "reason": "missing or invalid git remote 'origin'",
        }
    if inspected_origin_slug.strip().lower() != configured_repo.strip().lower():
        return {
            "ok": False,
            "status": "FAIL",
            "configuredRepo": configured_repo,
            "actualOrigin": inspected_origin_slug,
            "reason": f"git origin '{inspected_origin_slug}' does not match configured repo '{configured_repo}'",
        }
    if _norm_repo_root(configured_local_path) != _norm_repo_root(inspected_main_root or ""):
        return {
            "ok": False,
            "status": "FAIL",
            "configuredRepo": configured_repo,
            "actualOrigin": inspected_origin_slug,
            "reason": "local_path is not the main git repository root",
        }
    return {
        "ok": True,
        "status": "PASS",
        "configuredRepo": configured_repo,
        "actualOrigin": inspected_origin_slug,
    }


def validate_desktop_ticket_input(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Validate and normalize a desktop ticket creation payload."""
    if not isinstance(raw, dict):
        return None, "ticket payload must be a dict"
    raw_repo_path = raw.get("repoPath") if "repoPath" in raw else raw.get("repo_path")
    repo_path, repo_err = validate_repo_path_lexical(raw_repo_path)
    if repo_err is not None or repo_path is None:
        return None, repo_err or "repo_path is required"
    raw_project = raw.get("project")
    if raw_project is None:
        project: str | None = None
    elif not isinstance(raw_project, str) or not raw_project.strip():
        return None, "project must be a non-empty string if provided"
    else:
        project = raw_project.strip()
    raw_dry_run = raw.get("dryRun") if "dryRun" in raw else raw.get("dry_run", False)
    if not isinstance(raw_dry_run, bool):
        return None, "dry_run must be a boolean"
    raw_title = raw.get("title")
    if not isinstance(raw_title, str):
        return None, "title must be a string"
    title = " ".join(raw_title.split())
    if not title or len(title) > 120:
        return None, "title must be 1..120 characters"
    raw_type = raw.get("type", "feature")
    if not isinstance(raw_type, str):
        return None, f"type must be one of {VALID_TICKET_TYPES}"
    ticket_type = raw_type.strip().lower()
    if ticket_type not in VALID_TICKET_TYPES:
        return None, f"type must be one of {VALID_TICKET_TYPES}"
    raw_idem = raw.get("idempotencyKey") if "idempotencyKey" in raw else raw.get("idempotency_key")
    if not isinstance(raw_idem, str) or not raw_idem.strip():
        return None, "idempotency_key is required"
    idem_key = raw_idem.strip()
    raw_summary = raw.get("summary", "")
    if raw_summary is not None and not isinstance(raw_summary, str):
        return None, "summary must be a string"
    summary = (raw_summary or "").strip()[:2000]

    in_scope, err = _clean_str_list(raw.get("inScope") if "inScope" in raw else raw.get("in_scope"), "in_scope")
    if err is not None or in_scope is None:
        return None, err
    out_of_scope, err = _clean_str_list(
        raw.get("outOfScope") if "outOfScope" in raw else raw.get("out_of_scope"), "out_of_scope"
    )
    if err is not None or out_of_scope is None:
        return None, err
    acceptance, err = _clean_str_list(raw.get("acceptance"), "acceptance")
    if err is not None or acceptance is None:
        return None, err
    related_refs, err = _clean_str_list(
        raw.get("relatedRefs") if "relatedRefs" in raw else raw.get("related_refs"), "related_refs"
    )
    if err is not None or related_refs is None:
        return None, err
    raw_extra = raw.get("extraLabels") if "extraLabels" in raw else raw.get("extra_labels")
    cleaned_extra, err = _clean_str_list(raw_extra, "extra_labels", max_items=10, max_len=60)
    if err is not None or cleaned_extra is None:
        return None, err
    extra_labels: list[str] = []
    for lbl in cleaned_extra:
        if lbl not in extra_labels:
            extra_labels.append(lbl)
    label_err = validate_desktop_extra_labels(extra_labels)
    if label_err is not None:
        return None, label_err
    return (
        {
            "project": project,
            "repo_path": repo_path,
            "dry_run": raw_dry_run,
            "title": title,
            "type": ticket_type,
            "summary": summary,
            "in_scope": in_scope,
            "out_of_scope": out_of_scope,
            "acceptance": acceptance,
            "related_refs": related_refs,
            "extra_labels": extra_labels,
            "idempotency_key": idem_key,
        },
        None,
    )


def format_desktop_ticket_body(ticket: dict[str, Any]) -> str:
    """Render a standardized Markdown GitHub Issue body with scope and non-goals."""
    parts = [
        "## 背景与目标",
        ticket.get("summary") or "（待补充）",
        "",
        "## 本次做什么（In Scope）",
    ]
    in_scope = ticket.get("in_scope") or []
    parts.extend(f"- [ ] {item}" for item in in_scope) if in_scope else parts.append("- （待补充）")

    parts.extend(["", "## 明确不做什么及原因（Out of Scope）"])
    out_of_scope = ticket.get("out_of_scope") or []
    parts.extend(f"- {item}" for item in out_of_scope) if out_of_scope else parts.append("- 无")

    parts.extend(["", "## 验收标准"])
    acceptance = ticket.get("acceptance") or []
    if acceptance:
        parts.extend(f"- [ ] {item}" for item in acceptance)
    else:
        parts.append("- [ ] 符合本次目标并通过相关校验")

    related = ticket.get("related_refs") or []
    if related:
        parts.extend(["", "## 关联引用"])
        parts.extend(f"- {ref}" for ref in related)

    parts.extend(
        [
            "",
            "<!-- role-hub:artifacts:start -->",
            "- source: desktop",
            f"- type: {ticket.get('type', 'feature')}",
            "<!-- role-hub:artifacts:end -->",
        ]
    )
    return "\n".join(parts).strip() + "\n"


def compute_missing_labels(
    existing_names: set[str] | frozenset[str],
    required: tuple[dict[str, str], ...] = STANDARD_GITHUB_LABELS,
) -> list[dict[str, str]]:
    """Return missing label specs using case-insensitive matching while preserving order."""
    lowered = {str(name).strip().lower() for name in existing_names if str(name).strip()}
    return [dict(spec) for spec in required if spec["name"].lower() not in lowered]


def filter_ticket_summaries(
    items: list[dict[str, Any]],
    *,
    query: str = "",
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Normalize and optionally filter GitHub issue summaries for desktop lookup."""
    needle = query.strip().lower()
    cap = max(1, min(int(limit), 50))
    out: list[dict[str, Any]] = []
    for item in items:
        raw_labels = item.get("labels") or []
        labels = [
            str(lbl.get("name") if isinstance(lbl, dict) else lbl).strip()
            for lbl in raw_labels
            if str(lbl.get("name") if isinstance(lbl, dict) else lbl).strip()
        ]
        summary = {
            "project": str(item.get("project") or ""),
            "repo": str(item.get("repo") or ""),
            "number": int(item.get("number") or 0),
            "title": str(item.get("title") or ""),
            "state": str(item.get("state") or "").upper(),
            "labels": labels,
            "url": str(item.get("url") or ""),
            "createdAt": str(item.get("createdAt") or ""),
        }
        if needle:
            haystack = " ".join([summary["project"], summary["title"], *summary["labels"]]).lower()
            if needle not in haystack:
                continue
        out.append(summary)
        if len(out) >= cap:
            break
    return out


def format_desktop_ticket_created_html(
    project_id: str,
    issue_num: int,
    title: str,
    *,
    ticket_type: str,
    issue_url: str,
    in_scope: list[str],
    out_of_scope: list[str],
    project_board_name: str = "",
    project_sync: str = "SKIPPED",
) -> tuple[str, dict[str, Any]]:
    """Render a concise Telegram HTML ticket creation card and inline URL button."""
    type_label = _TYPE_DISPLAY.get(ticket_type, ticket_type)
    header = [f"🆕 <b>【工单已创建 · 桌面端】{escape_html(project_id)}#{issue_num}</b>"]
    body = [f"<b>{escape_html(title)}</b>", f"类型：{escape_html(type_label)}"]
    if project_board_name:
        body.append(f"看板：<code>{escape_html(project_board_name)}</code>（{escape_html(project_sync)}）")

    exp_lines: list[str] = []
    if in_scope:
        exp_lines.append("<b>做什么：</b>")
        exp_lines.extend(f"• {escape_html(line)}" for line in in_scope[:6])
    if out_of_scope:
        exp_lines.append("<b>不做什么及原因：</b>")
        exp_lines.extend(f"• {escape_html(line)}" for line in out_of_scope[:6])

    text = truncate_html_lines(
        header,
        body,
        expandable_title="📋 决策范围摘要" if exp_lines else "",
        expandable_lines=exp_lines,
        max_chars=3200,
        overflow_url=issue_url,
    )
    markup: dict[str, Any] = (
        {"inline_keyboard": [[{"text": "🔗 查看工单", "url": issue_url}]]}
        if issue_url
        else {"inline_keyboard": []}
    )
    return text, markup


def validate_bridge_ticket_request(
    payload: dict[str, Any], *, is_valid_project_id: Any
) -> tuple[dict[str, Any] | None, ErrorCode | None, str | None]:
    """Fail-Closed structural validation for ticket_create and tickets bridge IPC actions."""
    action = payload.get("action")
    if action == "ticket_create":
        raw_repo_path = payload.get("repoPath") if "repoPath" in payload else payload.get("repo_path")
        _, repo_err = validate_repo_path_lexical(raw_repo_path)
        if repo_err is not None:
            return None, ErrorCode.ERR_CONTRACT_INVALID, repo_err
        project_id = payload.get("project")
        dry_run = payload.get("dryRun") if "dryRun" in payload else payload.get("dry_run", False)
        title = payload.get("title")
        ticket_type = payload.get("type", "feature")
        idem_key = payload.get("idempotencyKey")
        summary = payload.get("summary", "")
        if project_id is not None and not is_valid_project_id(project_id):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "invalid project identifier"
        if not isinstance(dry_run, bool):
            return None, ErrorCode.ERR_CONTRACT_INVALID, "dryRun must be a boolean"
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 120:
            return None, ErrorCode.ERR_CONTRACT_INVALID, "title must be 1..120 characters"
        if ticket_type not in VALID_TICKET_TYPES:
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
        return payload, None, None
    project_id = payload.get("project")
    state = payload.get("state", "all")
    limit = payload.get("limit", 15)
    query = payload.get("query", "")
    if project_id is not None and not is_valid_project_id(project_id):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "invalid project identifier"
    if state not in ("open", "closed", "all"):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "state must be open, closed, or all"
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0 or limit > 50:
        return None, ErrorCode.ERR_CONTRACT_INVALID, "limit must be an integer between 1 and 50"
    if query is not None and not isinstance(query, str):
        return None, ErrorCode.ERR_CONTRACT_INVALID, "query must be a string"
    return payload, None, None
