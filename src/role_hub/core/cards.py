"""Pure Telegram HTML cards, business hashing, and handoff derivation (C01 zero I/O)."""

from __future__ import annotations

import hashlib
import html
import json
from typing import Any

from role_hub.core.parsers import format_t4_approval_command

_HANDOFF_ROLE_LABELS: dict[str, str] = {
    "product": "@产品",
    "designer": "@设计师",
    "architect": "@架构师",
    "security": "@安全审计",
    "qa": "@测试",
    "developer": "@开发",
    "dev-feature": "@开发",
    "dev-hotfix": "@热修开发",
    "owner": "@Owner",
}


def escape_html(text: str) -> str:
    """Escape dynamic text for Telegram HTML parse_mode."""
    return html.escape(str(text), quote=True)


def compute_business_hash(payload: dict[str, Any]) -> str:
    """Compute a deterministic 16-char SHA-256 digest over structured business data."""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def truncate_html_lines(
    header_lines: list[str],
    body_lines: list[str],
    *,
    expandable_title: str = "",
    expandable_lines: list[str] | tuple[str, ...] = (),
    footer_lines: list[str] | tuple[str, ...] = (),
    max_chars: int = 3200,
    overflow_url: str = "",
) -> str:
    """Build a Telegram HTML message keeping whole lines and tags strictly within max_chars."""
    overflow_line = (
        f'🔗 <a href="{escape_html(overflow_url)}">查看全部</a>' if overflow_url else "…（已按长度预算截断）"
    )

    def _render(b_lines: list[str], e_lines: list[str], truncated: bool) -> str:
        parts: list[str] = []
        parts.extend(header_lines)
        if b_lines:
            if parts:
                parts.append("")
            parts.extend(b_lines)
        if e_lines:
            block_inner = ([expandable_title] if expandable_title else []) + e_lines
            if parts:
                parts.append("")
            parts.append("<blockquote expandable>" + "\n".join(block_inner) + "</blockquote>")
        if truncated:
            parts.append(overflow_line)
        if footer_lines:
            if parts:
                parts.append("")
            parts.extend(footer_lines)
        return "\n".join(parts)

    cur_body = list(body_lines)
    cur_exp = list(expandable_lines)
    rendered = _render(cur_body, cur_exp, False)
    if len(rendered) <= max_chars:
        return rendered

    while cur_exp and len(_render(cur_body, cur_exp, True)) > max_chars:
        cur_exp.pop()
    while cur_body and len(_render(cur_body, cur_exp, True)) > max_chars:
        cur_body.pop()
    rendered = _render(cur_body, cur_exp, True)
    if len(rendered) <= max_chars:
        return rendered
    return rendered[: max(1, max_chars - 1)].rstrip() + "…"


def derive_next_handoff_roles(
    labels: set[str] | list[str] | tuple[str, ...], *, release_flow: bool = False
) -> list[str]:
    """Deterministically derive pending handoff roles from existing Issue labels."""
    lbls = set(labels)
    if release_flow:
        if "needs:arch" in lbls and "signoff:arch" not in lbls:
            return ["architect"]
        return ["developer"] if "stage:in-staging" not in lbls else []
    if "stage:changes-requested" in lbls:
        return ["developer"]
    roles: list[str] = []
    if "stage:prep" in lbls:
        if "ui-change" in lbls and "signoff:design" not in lbls:
            roles.append("designer")
        if "needs:arch" in lbls and "signoff:arch" not in lbls:
            roles.append("architect")
        if not roles:
            roles.append("developer")
        return roles
    if "stage:in-staging" in lbls:
        if "ui-change" in lbls and "signoff:design" not in lbls:
            roles.append("designer")
        if "needs:security" in lbls and "signoff:security" not in lbls:
            roles.append("security")
        if "needs:qa" in lbls and "signoff:qa" not in lbls:
            roles.append("qa")
        return roles or ["qa"]
    if "stage:in-dev" in lbls:
        if "needs:arch" in lbls and "signoff:arch" not in lbls:
            roles.append("architect")
        return roles or ["developer"]
    if "ui-change" in lbls and "signoff:design" not in lbls:
        roles.append("designer")
    if "needs:arch" in lbls and "signoff:arch" not in lbls:
        roles.append("architect")
    if "needs:security" in lbls and "signoff:security" not in lbls:
        roles.append("security")
    if "needs:qa" in lbls and "signoff:qa" not in lbls:
        roles.append("qa")
    return roles or ["product"]


def _format_role_mentions(role_ids: list[str] | tuple[str, ...]) -> str:
    return " / ".join(f"<b>{escape_html(_HANDOFF_ROLE_LABELS.get(r, '@' + r))}</b>" for r in role_ids)


def format_assets_dashboard_card(
    repos: list[dict[str, Any]],
    recent_commits: list[dict[str, Any]],
    *,
    project_url: str = "",
    max_chars: int = 3200,
) -> tuple[str, str, dict[str, Any]]:
    """Format pinned dashboard card #1 (assets, versions, and latest 10 commits)."""
    norm_repos = sorted(
        (
            {
                "project_id": str(r.get("project_id", "")),
                "version": str(r.get("version") or ""),
                "healthy": bool(r.get("healthy", True)),
                "description": str(r.get("description") or "").strip(),
            }
            for r in repos
        ),
        key=lambda x: x["project_id"],
    )
    norm_commits = [
        {
            "project_id": str(c.get("project_id", "")),
            "sha": str(c.get("sha", ""))[:7],
            "title": str(c.get("title", "")).strip(),
            "date": str(c.get("date", "")),
        }
        for c in recent_commits[:10]
    ]
    business_hash = compute_business_hash({"repos": norm_repos, "commits": norm_commits})

    header = [f"🗂️ <b>【AI 协作 · 项目组资产全景】</b>  <i>(共 {len(norm_repos)} 仓 · 自动同步)</i>"]
    body: list[str] = []
    for r in norm_repos:
        icon = "🟢" if r["healthy"] else "🔴"
        ver = r["version"] or "sha:unknown"
        desc = f" — {escape_html(r['description'])}" if r["description"] else ""
        body.append(f"• <b>{escape_html(r['project_id'])}</b> <code>{escape_html(ver)}</code> {icon}{desc}")
    exp_lines = [
        f"• [{escape_html(c['project_id'])}] <code>{escape_html(c['sha'])}</code> {escape_html(c['title'])}"
        for c in norm_commits
    ]
    html_text = truncate_html_lines(
        header,
        body,
        expandable_title="🕒 <b>最近 10 条默认分支提交 / 合并记录（跨仓倒序）</b>" if exp_lines else "",
        expandable_lines=exp_lines,
        max_chars=max_chars,
        overflow_url=project_url,
    )
    buttons: list[dict[str, str]] = [{"text": "🔄 刷新资产", "callback_data": "dash:refresh_assets"}]
    if project_url:
        buttons.append({"text": "📋 GitHub Project", "url": project_url})
    return html_text, business_hash, {"inline_keyboard": [buttons]}


def format_active_dashboard_card(
    pr_alerts: list[dict[str, Any]],
    circuit_alerts: list[dict[str, Any]],
    active_issues: list[dict[str, Any]],
    *,
    agy_ok: bool,
    repo_count: int,
    active_workers: int,
    max_workers: int = 3,
    paused: bool = False,
    updated_hhmm: str = "",
    stale_note: str = "",
    max_chars: int = 3200,
) -> tuple[str, str, dict[str, Any]]:
    """Format pinned dashboard card #2 (pending decisions & active issues; excludes timestamp from hash)."""
    parent_refs = {str(i.get("ref", "")) for i in active_issues if i.get("ref") and not i.get("parent_ref")}
    dedup_issues: list[dict[str, Any]] = []
    for item in active_issues:
        pref = str(item.get("parent_ref") or "")
        if pref and pref in parent_refs:
            continue
        dedup_issues.append(
            {
                "ref": str(item.get("ref", "")),
                "title": str(item.get("title", "")).strip(),
                "handoff_roles": list(item.get("handoff_roles") or ()),
                "status_text": str(item.get("status_text") or ""),
                "sub_summary": str(item.get("sub_summary") or ""),
                "is_cross_repo": bool(item.get("is_cross_repo", False)),
            }
        )
    dedup_issues.sort(key=lambda x: x["ref"])
    norm_pr = sorted(
        (
            {
                "project_id": str(t.get("project_id", "")),
                "pr_number": int(t.get("pr_number", 0)),
                "title": str(t.get("title", "")).strip(),
                "reason": str(t.get("reason") or "待人工审批").strip(),
            }
            for t in pr_alerts
        ),
        key=lambda x: (x["project_id"], x["pr_number"], x["reason"]),
    )
    norm_cb = sorted(
        (
            {
                "project_id": str(c.get("project_id", "")),
                "issue_id": int(c.get("issue_id", 0)),
                "pair_key": str(c.get("pair_key", "")),
            }
            for c in circuit_alerts
        ),
        key=lambda x: (x["project_id"], x["issue_id"], x["pair_key"]),
    )
    business_hash = compute_business_hash(
        {
            "pr_alerts": norm_pr,
            "cb": norm_cb,
            "issues": dedup_issues,
            "agy_ok": bool(agy_ok),
            "repo_count": int(repo_count),
            "active_workers": int(active_workers),
            "paused": bool(paused),
            "stale_note": stale_note,
        }
    )

    stamp = f"变更于 {escape_html(updated_hhmm)}" if updated_hhmm else "0 Token"
    header = [f"📊 <b>【AI 协作 · 活跃需求与待拍板】</b>  <i>(0 Token · {stamp})</i>"]
    body: list[str] = []
    pending_total = len(norm_pr) + len(norm_cb)
    if pending_total:
        body.append(f"🔴 <b>待你拍板 / 阻塞（{pending_total}）</b>")
        for t in norm_pr[:8]:
            body.append(
                f"• <code>{escape_html(t['project_id'])}#{t['pr_number']}</code> {escape_html(t['reason'])}"
                + (f"（{escape_html(t['title'])}）" if t["title"] else "")
            )
        overflow_pr = len(norm_pr) - 8
        if overflow_pr > 0:
            body.append(f"• …及其他 {overflow_pr} 个待审批 PR")
        for c in norm_cb:
            cb_ref = escape_html(f"{c['project_id']}#{c['issue_id']}")
            cb_pair = escape_html(c["pair_key"])
            body.append(f"• <code>{cb_ref}</code> 2 轮熔断（{cb_pair}）")
    else:
        body.append("🟢 <b>待你拍板 / 阻塞</b>：无")

    if dedup_issues:
        body.append("")
        body.append(f"🧩 <b>活跃需求（{len(dedup_issues)} · 母单去重，仅显待接棒角色）</b>")
        for it in dedup_issues:
            icon = "🧩" if it["is_cross_repo"] else "🔨"
            sub = f" [{escape_html(it['sub_summary'])}]" if it["sub_summary"] else ""
            role_txt = _format_role_mentions(it["handoff_roles"]) if it["handoff_roles"] else "确认"
            status = escape_html(it["status_text"]) if it["status_text"] else f"待 {role_txt}"
            body.append(
                f"• {icon} <code>{escape_html(it['ref'])}</code> <b>{escape_html(it['title'])}</b>{sub} — {status}"
            )
    else:
        body.append("")
        body.append("🧩 <b>活跃需求</b>：暂无进行中重点需求")

    health_icon = "💚" if agy_ok else "🚨"
    health_txt = "agy 在线" if agy_ok else "agy 离线"
    pause_txt = " · 已暂停派发" if paused else ""
    footer = [
        f"{health_icon} 系统：{health_txt} · {repo_count} 仓同步 · "
        f"活跃 Worker {active_workers}/{max_workers}{pause_txt}"
    ]
    if stale_note:
        footer.append(f"⚠️ {escape_html(stale_note)}")

    html_text = truncate_html_lines(header, body, footer_lines=footer, max_chars=max_chars)
    pause_btn = {"text": "▶️ 恢复派发" if paused else "⏸ 暂停派发", "callback_data": "dash:toggle_pause"}
    markup = {"inline_keyboard": [[{"text": "🔄 刷新总览", "callback_data": "dash:refresh_active"}, pause_btn]]}
    return html_text, business_hash, markup


def format_release_html_card(
    project_id: str,
    tag: str,
    title: str,
    url: str,
    closed_issues: list[tuple[int, str]],
    *,
    notes_excerpt: str = "",
    max_chars: int = 3200,
) -> tuple[str, dict[str, Any] | None]:
    """Format a quiet P1 HTML release announcement card."""
    heading = f"🚀 <b>【{escape_html(project_id)} · 发版】{escape_html(tag)}</b>"
    if title and title.strip() and title.strip() != tag:
        heading = f"{heading} — {escape_html(title.strip())}"
    exp_lines: list[str] = []
    if closed_issues:
        for iid, ititle in closed_issues[:5]:
            clean = ititle.strip()
            exp_lines.append(f"• #{iid} {escape_html(clean)}" if clean else f"• #{iid}")
        remaining = len(closed_issues) - 5
        if remaining > 0:
            exp_lines.append(f"• …及其他 {remaining} 项")
    elif notes_excerpt.strip():
        exp_lines.append(f"• {escape_html(notes_excerpt.strip().splitlines()[0].strip())}")
    html_text = truncate_html_lines(
        [heading],
        [],
        expandable_title="📋 <b>关联变更</b>" if exp_lines else "",
        expandable_lines=exp_lines,
        max_chars=max_chars,
        overflow_url=url,
    )
    markup = {"inline_keyboard": [[{"text": "🔗 查看 Release", "url": url}]]} if url else None
    return html_text, markup


def format_new_issue_html_card(
    project_id: str,
    issue_id: int,
    title: str,
    labels: list[str],
    url: str,
    *,
    author: str = "",
    handoff_roles: list[str] | tuple[str, ...] = (),
    max_chars: int = 3200,
) -> tuple[str, dict[str, Any] | None]:
    """Format a quiet P1 HTML new-issue card preserving existing search substrings."""
    header = [f"🆕 <b>【{escape_html(project_id)} · 新工单】#{issue_id} {escape_html(title.strip())}</b>"]
    body: list[str] = []
    meta: list[str] = []
    if author.strip():
        meta.append(f"发起：{escape_html(author.strip())}")
    if labels:
        meta.append(f"标签：{escape_html(', '.join(sorted(set(labels))[:5]))}")
    if meta:
        body.append(" | ".join(meta))
    if handoff_roles:
        body.append(f"下一棒：请 {_format_role_mentions(list(handoff_roles))} 接手")
    html_text = truncate_html_lines(header, body, max_chars=max_chars, overflow_url=url)
    markup = {"inline_keyboard": [[{"text": "🔗 查看 Issue", "url": url}]]} if url else None
    return html_text, markup


def format_issue_completed_html_card(
    project_id: str,
    issue_id: int,
    title: str,
    *,
    summary: str = "",
    sub_issues: list[str] | tuple[str, ...] = (),
    url: str = "",
    max_chars: int = 3200,
) -> tuple[str, dict[str, Any] | None]:
    """Format a quiet P1 HTML completion card (decoupled from releases; omits version line)."""
    header = [f"✅ <b>【需求已完成】{escape_html(project_id)}#{issue_id} {escape_html(title.strip())}</b>"]
    body: list[str] = []
    if sub_issues:
        body.append("子单状态：" + " · ".join(f"<code>{escape_html(s)}</code> ✅" for s in sub_issues))
    exp_lines = [escape_html(line.strip()) for line in summary.splitlines() if line.strip()][:8]
    html_text = truncate_html_lines(
        header,
        body,
        expandable_title="变更摘要：" if exp_lines else "",
        expandable_lines=exp_lines,
        max_chars=max_chars,
        overflow_url=url,
    )
    markup = {"inline_keyboard": [[{"text": "🔗 查看 Issue", "url": url}]]} if url else None
    return html_text, markup


def format_handoff_reminder_html_card(
    project_id: str,
    issue_id: int,
    title: str,
    *,
    from_role: str,
    to_roles: list[str] | tuple[str, ...],
    note: str = "",
    url: str = "",
    buttons: list[list[dict[str, str]]] | None = None,
    max_chars: int = 3200,
) -> tuple[str, dict[str, Any] | None]:
    """Format a handoff reminder card that clearly states roles have NOT been auto-started."""
    header = [
        f"🤝 <b>【待接棒 · 仅提醒未启动】{escape_html(project_id)}#{issue_id} {escape_html(title.strip())}</b>"
    ]
    from_lbl = escape_html(_HANDOFF_ROLE_LABELS.get(from_role, "@" + from_role))
    body = [
        f"上一棒：<b>{from_lbl}</b> 已完成当前阶段交付",
        f"建议下一棒：请 {_format_role_mentions(list(to_roles))} 接手（点击按钮或显式 @ 才会启动）",
    ]
    exp_lines = [escape_html(line.strip()) for line in note.splitlines() if line.strip()][:8]
    html_text = truncate_html_lines(
        header,
        body,
        expandable_title="交付与说明：" if exp_lines else "",
        expandable_lines=exp_lines,
        max_chars=max_chars,
        overflow_url=url,
    )
    rows: list[list[dict[str, str]]] = list(buttons or [])
    if url and not any(btn.get("url") == url for row in rows for btn in row):
        rows.append([{"text": "🔗 查看 Issue", "url": url}])
    markup = {"inline_keyboard": rows} if rows else None
    return html_text, markup


def format_pr_approval_html_card(
    project_id: str,
    pr_number: int,
    title: str,
    url: str,
    *,
    reason_title: str,
    reason_detail: str = "",
    head_sha: str = "",
    base_ref: str = "",
    rule_id: str = "",
    action_buttons: list[dict[str, str]] | tuple[dict[str, str], ...] = (),
    max_chars: int = 3200,
) -> tuple[str, dict[str, Any] | None]:
    """Format an urgent P0 HTML PR approval card bound to base_ref and head_sha."""
    header = [f"🔔 <b>【{escape_html(project_id)} · 待拍板】PR #{pr_number} {escape_html(reason_title)}</b>"]
    body: list[str] = []
    if title.strip():
        body.append(f"标题：{escape_html(title.strip())}")
    if rule_id == "t4_guard_pending":
        command = format_t4_approval_command(base_ref, head_sha)
        if command:
            body.append(f"审批口令：<code>{escape_html(command)}</code>（目标分支或 HEAD 变更后按钮失效）")
        else:
            body.append("审批目标信息缺失，请在 GitHub 核验后审批。")
    elif base_ref and head_sha:
        body.append(
            f"目标：<code>{escape_html(base_ref)}</code> ← <code>{escape_html(head_sha[:12])}</code>"
            "（目标分支或 HEAD 变更后按钮自动失效）"
        )
    elif base_ref:
        body.append(f"目标：<code>{escape_html(base_ref)}</code>")
    else:
        body.append("审批目标信息缺失，请在 GitHub 核验后处理。")

    exp_lines = [escape_html(reason_detail.strip())] if reason_detail.strip() else []
    html_text = truncate_html_lines(
        header,
        body,
        expandable_title="触发说明：" if exp_lines else "",
        expandable_lines=exp_lines,
        max_chars=max_chars,
        overflow_url=url,
    )
    row: list[dict[str, str]] = [dict(btn) for btn in action_buttons]
    if url:
        row.append({"text": "🔗 查看 PR", "url": url})
    markup = {"inline_keyboard": [row]} if row else None
    return html_text, markup
