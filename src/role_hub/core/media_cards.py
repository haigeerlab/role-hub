"""Pure L1 rules for TG Phase 3 visual review cards, image filtering, and bot menu (C01)."""

from __future__ import annotations

from typing import Any

from role_hub.core.cards import escape_html, truncate_html_lines
from role_hub.core.parsers import validate_relative_artifact_path

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})

DEFAULT_TG_BOT_COMMANDS: tuple[dict[str, str], ...] = (
    {"command": "status", "description": "查看当前活跃任务与项目状态"},
    {"command": "projects", "description": "列出本群已绑定项目与话题"},
    {"command": "bind", "description": "绑定当前话题到指定项目"},
    {"command": "pause", "description": "暂停当前项目的新任务派发"},
    {"command": "resume", "description": "恢复当前项目的任务派发"},
    {"command": "approve", "description": "放行当前等待审批的门禁"},
    {"command": "cancel", "description": "取消指定排队或运行中任务"},
)


def filter_image_artifacts(
    artifacts: list[str] | tuple[str, ...],
    *,
    max_items: int = 10,
) -> list[str]:
    """Keep safe relative image artifact paths only, preserving order and deduplicating."""
    cap = max(1, min(10, int(max_items)))
    seen: set[str] = set()
    out: list[str] = []
    for raw in artifacts:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned or cleaned.startswith(("http://", "https://")):
            continue
        ok, _err = validate_relative_artifact_path(cleaned)
        if not ok:
            continue
        dot = cleaned.rfind(".")
        ext = cleaned[dot:].lower() if dot >= 0 else ""
        if ext not in IMAGE_EXTS or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
        if len(out) >= cap:
            break
    return out


def format_visual_review_html_card(
    project_id: str,
    issue_id: int,
    role_id: str,
    *,
    status: str,
    summary: str,
    checklist_items: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    url: str = "",
    image_count: int = 0,
    buttons: list[list[dict[str, str]]] | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Render concise HTML conclusion card paired with visual review screenshots."""
    is_design = role_id == "designer"
    icon = "🎨" if is_design else "🧪"
    label = "视觉走查" if is_design else "回归走查"
    st_upper = status.strip().upper() or "PASS"
    st_badge = f"✅ {st_upper}" if st_upper == "PASS" else f"⚠️ {st_upper}"
    header = [
        f"{icon} <b>【{escape_html(project_id)}#{issue_id} · {label}】</b>",
        f"结论：<b>{escape_html(st_badge)}</b>"
        + (f" · 附图：<code>{int(image_count)}</code> 张" if image_count > 0 else ""),
    ]
    body = [escape_html(summary.strip())] if summary.strip() else []
    exp_lines: list[str] = []
    for item in checklist_items:
        if not isinstance(item, dict):
            continue
        mark = "✅" if item.get("checked") else "◻️"
        cid = str(item.get("id") or "").strip()
        txt = str(item.get("text") or "").strip()
        prefix = f"{cid} " if cid else ""
        exp_lines.append(f"{mark} {escape_html(prefix + txt)}")
    text = truncate_html_lines(
        header,
        body,
        expandable_title="检查项与建议：" if exp_lines else "",
        expandable_lines=exp_lines,
        overflow_url=url,
    )
    kb = [list(row) for row in (buttons or []) if row]
    if url:
        kb.append([{"text": "🔗 查看 Issue", "url": url}])
    return text, ({"inline_keyboard": kb} if kb else None)


def format_intake_answer_html_card(title: str, answer: str) -> str:
    """Render concise HTML answer card for pure read-only @product queries (no Issue created)."""
    header = [f"💬 <b>【只读答复】{escape_html(title.strip() or '只读答复')}</b>"]
    body = [escape_html(line) for line in answer.strip().splitlines()]
    footer = ["<i>纯只读查询未建单；如需落地改动请补充需求或 @产品 拆单。</i>"]
    return truncate_html_lines(header, body, footer_lines=footer)
