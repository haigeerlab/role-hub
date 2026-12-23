"""Pure L1 rules for TG Phase 2 product intake, DAG checks, and HTML cards (zero I/O, C01)."""

from __future__ import annotations

import json
import re
from collections import deque
from typing import Any

from role_hub.core.cards import escape_html, truncate_html_lines
from role_hub.core.models import ROLE_DISPLAY_NAMES
from role_hub.core.routing import _resolve_mention

VOICE_UNSUPPORTED_REPLY = "暂不支持语音直传，请使用输入法语音转文字后发送。"

_VALID_KINDS = frozenset({"single_small", "single_heavy", "cross_repo"})
_VALID_ROLES = frozenset(ROLE_DISPLAY_NAMES.keys())
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def should_coalesce_message(
    *,
    anchor_user_id: int,
    anchor_role: str,
    anchor_message_id: int,
    incoming_user_id: int,
    incoming_text: str,
    incoming_reply_to_id: int | None,
    elapsed_sec: float,
    window_sec: float = 4.0,
) -> bool:
    """Coalesce only same-user follow-ups targeting the same @role or directly replying to the anchor."""
    if incoming_user_id != anchor_user_id:
        return False
    if elapsed_sec < 0 or elapsed_sec > window_sec:
        return False
    incoming_role, _ = _resolve_mention(incoming_text)
    if incoming_role is not None:
        return incoming_role == anchor_role
    return incoming_reply_to_id is not None and incoming_reply_to_id == anchor_message_id


def is_voice_only_message(parsed: dict[str, Any]) -> bool:
    """Return True when a TG message carries voice audio without usable text beyond @mentions."""
    if not parsed.get("has_voice"):
        return False
    without_mentions = re.sub(r"@[\w\u4e00-\u9fff-]+", "", str(parsed.get("text") or "")).strip()
    return not without_mentions


def should_open_topic_for_kind(kind: str) -> bool:
    """Small single-repo issues stay in the main channel; only heavy or cross-repo open a Topic."""
    return kind in ("single_heavy", "cross_repo")


def format_intake_topic_title(
    repo_short: str,
    issue_num: int,
    title: str,
    *,
    is_cross_repo: bool,
    closed: bool = False,
) -> str:
    """Format a Forum Topic title capped at Telegram's 128-character limit."""
    prefix = "✅" if closed else ("🧩" if is_cross_repo else "🔨")
    clean_repo = repo_short.strip() or "repo"
    clean_title = " ".join(title.strip().split())
    head = f"{prefix} {clean_repo}#{issue_num} "
    remaining = max(0, 128 - len(head))
    if len(clean_title) > remaining:
        clean_title = clean_title[: max(0, remaining - 1)].rstrip() + "…" if remaining > 1 else ""
    return (head + clean_title).strip()[:128]


def _normalize_labels(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        lbl = str(item).strip()
        if lbl and lbl not in out:
            out.append(lbl)
    return out


def validate_intake_plan(
    plan: Any,
    allowed_projects: dict[str, str],
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate an intake breakdown plan and ensure sub_tasks form an acyclic DAG."""
    if not isinstance(plan, dict):
        return None, "plan must be a dict"
    title = " ".join(str(plan.get("title") or "").split())
    if not title or len(title) > 120:
        return None, "plan title must be 1..120 characters"
    summary = str(plan.get("summary") or "").strip()[:600]
    main_project = str(plan.get("main_project") or "").strip()
    if main_project not in allowed_projects:
        return None, f"main_project '{main_project}' is not allowed"
    kind = str(plan.get("kind") or "").strip()
    if kind not in _VALID_KINDS:
        return None, f"invalid plan kind '{kind}'"

    raw_handoff = plan.get("first_handoff_roles")
    handoff_roles: list[str] = []
    if isinstance(raw_handoff, list):
        for r in raw_handoff:
            rid = str(r).strip()
            if rid in _VALID_ROLES and rid not in handoff_roles:
                handoff_roles.append(rid)
    if not handoff_roles:
        handoff_roles = ["developer"]

    raw_ac = plan.get("acceptance_criteria")
    acceptance_criteria: list[str] = []
    if isinstance(raw_ac, list):
        for item in raw_ac:
            s = str(item).strip()
            if s:
                acceptance_criteria.append(s)

    raw_subs = plan.get("sub_tasks", [])
    if not isinstance(raw_subs, list):
        return None, "sub_tasks must be a list"
    normalized_subs: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    projects_seen: set[str] = set()
    for entry in raw_subs:
        if not isinstance(entry, dict):
            return None, "each sub_task must be a dict"
        key = str(entry.get("key") or "").strip()
        if not key or key.lower() == "mother" or key in seen_keys:
            return None, f"invalid or duplicate sub_task key '{key}'"
        pid = str(entry.get("project_id") or "").strip()
        if pid not in allowed_projects:
            return None, f"sub_task project_id '{pid}' is not allowed"
        sub_title = " ".join(str(entry.get("title") or "").split())
        if not sub_title:
            return None, f"sub_task '{key}' missing title"
        raw_deps = entry.get("blocked_by_keys", [])
        if not isinstance(raw_deps, list):
            return None, f"sub_task '{key}' blocked_by_keys must be a list"
        deps: list[str] = []
        for d in raw_deps:
            dep = str(d).strip()
            if dep and dep not in deps:
                deps.append(dep)
        seen_keys.add(key)
        projects_seen.add(pid)
        normalized_subs.append(
            {
                "key": key,
                "project_id": pid,
                "title": sub_title[:120],
                "body": str(entry.get("body") or "").strip(),
                "labels": _normalize_labels(entry.get("labels")),
                "blocked_by_keys": deps,
            }
        )

    if kind == "cross_repo" and (len(normalized_subs) < 2 or len(projects_seen) < 2):
        return None, "cross_repo plan requires at least 2 sub_tasks across >= 2 projects"

    in_degree: dict[str, int] = {s["key"]: 0 for s in normalized_subs}
    dependents: dict[str, list[str]] = {s["key"]: [] for s in normalized_subs}
    for sub in normalized_subs:
        key = sub["key"]
        for dep in sub["blocked_by_keys"]:
            if dep.lower() == "mother":
                return None, f"sub_task '{key}' cannot depend on mother issue"
            if dep == key:
                return None, f"sub_task '{key}' cannot depend on itself"
            if dep not in seen_keys:
                return None, f"sub_task '{key}' references unknown dependency '{dep}'"
            in_degree[key] += 1
            dependents[dep].append(key)

    queue: deque[str] = deque(s["key"] for s in normalized_subs if in_degree[s["key"]] == 0)
    ordered_keys: list[str] = []
    while queue:
        curr = queue.popleft()
        ordered_keys.append(curr)
        for nxt in dependents[curr]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)
    if len(ordered_keys) != len(normalized_subs):
        return None, "dependency cycle detected in sub_tasks"

    return (
        {
            "title": title,
            "summary": summary,
            "main_project": main_project,
            "kind": kind,
            "first_handoff_roles": handoff_roles,
            "acceptance_criteria": acceptance_criteria,
            "sub_tasks": normalized_subs,
            "ordered_sub_keys": ordered_keys,
        },
        None,
    )


def _try_parse_json_obj(raw: str) -> dict[str, Any] | None:
    text = raw.strip()
    if not text:
        return None
    candidates = [text]
    for match in _JSON_FENCE_RE.findall(text):
        candidates.append(match.strip())
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def parse_intake_analysis(structured_or_text: Any, *, fallback_project: str) -> dict[str, Any]:
    """Parse product analysis output into either 'clarify' or 'plan' mode."""
    payload: dict[str, Any] | None = None
    if isinstance(structured_or_text, dict):
        payload = structured_or_text
    elif isinstance(structured_or_text, str):
        payload = _try_parse_json_obj(structured_or_text)

    if payload is not None:
        if payload.get("mode") == "answer":
            ans_text = str(payload.get("answer") or payload.get("summary") or "").strip()
            if ans_text:
                return {
                    "mode": "answer",
                    "title": str(payload.get("title") or "只读答复").strip()[:120],
                    "answer": ans_text[:2800],
                }
        if payload.get("mode") == "clarify" and isinstance(payload.get("options"), list):
            opts: list[dict[str, str]] = []
            for item in payload["options"][:4]:
                if isinstance(item, dict) and str(item.get("label") or "").strip():
                    opts.append(
                        {
                            "label": str(item["label"]).strip()[:32],
                            "value": str(item.get("value") or item["label"]).strip()[:120],
                            "detail": str(item.get("detail") or "").strip()[:120],
                        }
                    )
            if opts:
                return {
                    "mode": "clarify",
                    "title": str(payload.get("title") or "需求待确认").strip()[:120],
                    "question": str(payload.get("question") or "请选择以下方案：").strip()[:400],
                    "options": opts,
                }
        if payload.get("mode") == "plan" and isinstance(payload.get("plan"), dict):
            return {"mode": "plan", "plan": dict(payload["plan"])}
        summary_str = str(payload.get("summary") or "").strip()
        embedded = _try_parse_json_obj(summary_str) if summary_str else None
        if embedded is not None and embedded.get("mode") in ("answer", "clarify", "plan"):
            return parse_intake_analysis(embedded, fallback_project=fallback_project)
        raw_items = payload.get("checklistItems")
        ac_list = [
            str(it.get("text") or "").strip()
            for it in (raw_items if isinstance(raw_items, list) else [])
            if isinstance(it, dict) and str(it.get("text") or "").strip()
        ]
        fallback_title = (summary_str.splitlines()[0] if summary_str else "新需求")[:80]
        return {
            "mode": "plan",
            "plan": {
                "title": fallback_title or "新需求",
                "summary": summary_str[:600],
                "main_project": fallback_project,
                "kind": "single_small",
                "first_handoff_roles": ["developer"],
                "acceptance_criteria": ac_list,
                "sub_tasks": [],
            },
        }

    text = str(structured_or_text or "").strip()
    title = (text.splitlines()[0] if text else "新需求")[:80]
    return {
        "mode": "plan",
        "plan": {
            "title": title or "新需求",
            "summary": text[:600],
            "main_project": fallback_project,
            "kind": "single_small",
            "first_handoff_roles": ["developer"],
            "acceptance_criteria": [],
            "sub_tasks": [],
        },
    }


def build_mother_issue_body(
    plan: dict[str, Any],
    sub_refs: list[tuple[str, str, list[str]]] = (),
) -> str:
    """Build standard mother Issue markdown body with artifact index and sub-issue links."""
    lines = ["## 目标", plan.get("summary") or plan.get("title") or "", ""]
    ac = plan.get("acceptance_criteria") or []
    lines.append("## 验收标准")
    if ac:
        lines.extend(f"- [ ] {item}" for item in ac)
    else:
        lines.append("- [ ] 见关联执行子单与评审结论")
    lines.append("")
    if sub_refs:
        lines.append("## 执行子单与依赖")
        for ref, sub_title, deps in sub_refs:
            dep_suffix = f"（blocked-by {', '.join(deps)}）" if deps else ""
            lines.append(f"- {ref} {sub_title}{dep_suffix}")
        lines.append("")
    lines.extend(
        [
            "## 产物索引",
            "```yaml",
            f"main_project: {plan.get('main_project', '')}",
            f"kind: {plan.get('kind', 'single_small')}",
            "handoff_roles:",
            *[f"  - {r}" for r in (plan.get("first_handoff_roles") or ["developer"])],
            "```",
        ]
    )
    return "\n".join(lines).strip() + "\n"


def build_sub_issue_body(
    plan: dict[str, Any],
    sub_task: dict[str, Any],
    mother_ref: str,
    dep_refs: list[str] = (),
) -> str:
    """Build execution sub-issue markdown body pointing explicitly to mother and execution deps."""
    lines = [
        f"Parent: {mother_ref}",
        f"Blocked-By: {', '.join(dep_refs) if dep_refs else 'none'}",
        "",
        "## 本仓目标",
        sub_task.get("body") or plan.get("summary") or sub_task.get("title") or "",
        "",
        "## 验收边界",
        f"- 归属母单：{mother_ref}",
    ]
    for item in plan.get("acceptance_criteria") or []:
        lines.append(f"- [ ] {item}")
    return "\n".join(lines).strip() + "\n"


def _role_mentions(roles: list[str] | tuple[str, ...]) -> str:
    labels = [f"@{ROLE_DISPLAY_NAMES.get('developer' if r == 'dev-feature' else r, r)}" for r in roles]
    return " · ".join(labels) if labels else "@开发"


def format_clarify_question_html_card(
    title: str,
    question: str,
    options: list[dict[str, str]],
    buttons: list[list[dict[str, str]]],
) -> tuple[str, dict[str, Any]]:
    """Render HTML clarification choice card when @product needs owner input."""
    header = [
        f"❓ <b>【梳理中】{escape_html(title)}</b>",
        "检测到 1 个需你拍板的分叉：",
        "",
        f"<b>{escape_html(question)}</b>",
    ]
    opt_lines = [
        f"• <b>{escape_html(o.get('label', ''))}</b>"
        + (f"：{escape_html(o['detail'])}" if o.get("detail") else "")
        for o in options
    ]
    footer = ["", "<i>也可直接 Reply 本卡（或 @产品）补充文字或截图。</i>"]
    text = truncate_html_lines(header, opt_lines, footer_lines=footer)
    return text, {"inline_keyboard": buttons}


def format_intake_preview_html_card(
    plan: dict[str, Any],
    dirty_repos: dict[str, list[str]],
    buttons: list[list[dict[str, str]]],
) -> tuple[str, dict[str, Any]]:
    """Render HTML breakdown preview card before any GitHub Issue is created."""
    kind = str(plan.get("kind") or "single_small")
    main_pid = str(plan.get("main_project") or "")
    icon = "🧩" if kind == "cross_repo" else ("🔨" if kind == "single_heavy" else "📌")
    kind_desc = {
        "cross_repo": "跨仓母单（将开独立楼）",
        "single_heavy": "单仓多角色重单（将开独立楼）",
        "single_small": "单仓小单（主通道闭环，不开楼）",
    }.get(kind, kind)
    header = [
        f"{icon} <b>【需求拆解预览】{escape_html(str(plan.get('title') or ''))}</b>",
        f"主责仓：<code>{escape_html(main_pid)}</code> · {escape_html(kind_desc)}",
    ]
    subs = plan.get("sub_tasks") or []
    body_lines: list[str] = []
    if subs:
        key_idx = {s["key"]: i + 1 for i, s in enumerate(subs)}
        for i, s in enumerate(subs, start=1):
            deps = [f"#{key_idx[d]}" for d in s.get("blocked_by_keys", []) if d in key_idx]
            dep_txt = f"（<code>blocked-by {', '.join(deps)}</code>）" if deps else ""
            body_lines.append(
                f"{i}. <code>{escape_html(s['project_id'])}</code>：{escape_html(s['title'])}{dep_txt}"
            )
    elif plan.get("summary"):
        body_lines.append(escape_html(str(plan["summary"])))
    body_lines.append(f"首棒交接：<b>{escape_html(_role_mentions(plan.get('first_handoff_roles') or []))}</b>")
    for pid, files in sorted(dirty_repos.items()):
        if files:
            body_lines.append(
                f"⚠️ 本机 <code>{escape_html(pid)}</code> 有 {len(files)} 个未提交改动（将用独立 Worktree 隔离）"
            )
    ac = plan.get("acceptance_criteria") or []
    footer: list[str] = []
    if ac:
        footer.append("")
        footer.append("<blockquote expandable>")
        footer.append("📋 <b>验收标准</b>")
        for item in ac[:10]:
            footer.append(f"• {escape_html(item)}")
        footer.append("</blockquote>")
    text = truncate_html_lines(header, body_lines, footer_lines=footer)
    return text, {"inline_keyboard": buttons}


def format_intake_progress_html_card(
    role_display: str,
    elapsed_sec: int,
    stop_button: dict[str, str] | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Render silent progress card for owner-initiated tasks taking longer than 8s."""
    text = (
        f"⏳ <b>{escape_html(role_display)} 分析中…</b>\n"
        f"已耗时：<code>{max(0, int(elapsed_sec))}s</code>（完成后将自动替换为结果卡）"
    )
    markup = {"inline_keyboard": [[stop_button]]} if stop_button else None
    return text, markup


def format_mother_created_html_card(
    main_project: str,
    mother_number: int,
    title: str,
    *,
    mother_url: str,
    sub_lines: list[str],
    handoff_roles: list[str],
    project_name: str = "",
    project_sync: str = "SKIPPED",
    buttons: list[list[dict[str, str]]] | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Render HTML demand-created card after idempotent issue creation succeeds."""
    proj_note = (
        f"，Project：<code>{escape_html(project_name)}</code>（{escape_html(project_sync)}）"
        if project_name
        else ""
    )
    header = [
        f"🆕 <b>【需求已创建】{escape_html(main_project)}#{mother_number} {escape_html(title)}</b>",
        f"主单：<code>{escape_html(main_project)}#{mother_number}</code>{proj_note}",
        f"下一棒：请 <b>{escape_html(_role_mentions(handoff_roles))}</b> 接手推进",
    ]
    footer: list[str] = []
    if sub_lines:
        footer.append("")
        footer.append("<blockquote expandable>")
        footer.append("关联执行子单：")
        for line in sub_lines:
            footer.append(f"• {escape_html(line)}")
        footer.append("</blockquote>")
    text = truncate_html_lines(header, [], footer_lines=footer)
    kb = list(buttons or [])
    if mother_url:
        kb.append([{"text": "🔗 查看主单", "url": mother_url}])
    return text, ({"inline_keyboard": kb} if kb else None)
