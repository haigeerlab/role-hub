"""Bind architect review evidence to the live PR base and head before exposing approval actions."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from role_hub.adapters.architecture_review import VENDORS, review_pr
from role_hub.core.notifications import NotificationTarget
from role_hub.core.parsers import is_valid_sha40
from role_hub.orchestrator import architecture_remediation

_MAX_REVIEW_ATTEMPTS = 2
_REVIEW_RETRY_COOLDOWN_SEC = 300
_MAX_TRANSIENT_ATTEMPTS = 4
_TRANSIENT_BACKOFF_SECS = (30, 60, 120)


def pre_review(store: Any, proj: Any, base: str, head: str, author: str) -> dict[str, Any]:
    """Only this local invocation can register an eligible full review, never an imported path."""
    if (not proj.requires_arch_review or author not in VENDORS or not is_valid_sha40(base)
            or not is_valid_sha40(head) or base == head):
        return {"state": "failed", "reason": "invalid review target"}
    key = f"pre_review:{head}"
    store.set_poll_watermark(proj.project_id, key, {})
    result = review_pr(proj.local_path, proj.repo, base, head, author_host=author, pre_review=True)
    if (result.get("state") == "passed" and result.get("mode") == "full"
            and result.get("cross_vendor_verified") is True and result.get("blocking") == 0):
        store.set_poll_watermark(proj.project_id, key, {
            **result, "repo": proj.repo, "branch": proj.staging_branch, "base": base, "head": head,
        })
    elif result.get("state") == "passed":
        return {"state": "failed", "reason": "ineligible review"}
    return result


def _candidate(store: Any, proj: Any, base: str, head: str, branch: str) -> dict[str, Any] | None:
    proof = store.get_poll_watermark(proj.project_id, f"pre_review:{head}")
    if (isinstance(proof, dict) and proof.get("state") == "passed" and proof.get("mode") == "full"
            and proof.get("repo") == proj.repo and proof.get("branch") == branch == proj.staging_branch
            and proof.get("base") == base and proof.get("head") == head
            and proof.get("cross_vendor_verified") is True and proof.get("blocking") == 0):
        return proof
    return None


def _previous_review(prior: dict[str, Any], base: str, head: str, branch: str) -> dict[str, Any] | None:
    candidate = prior.get("previous_review") if prior.get("state") == "failed" else prior
    if (isinstance(candidate, dict) and candidate.get("state") == "blocked"
            and candidate.get("base") == base and candidate.get("branch") == branch
            and candidate.get("head") != head and candidate.get("report_path")):
        return candidate
    return None


def _author_host(dispatcher: Any, proj: Any, raw: dict[str, Any]) -> str | None:
    delivery = architecture_remediation.managed_delivery(dispatcher, proj, raw)
    host = delivery[1].get("author_host") if delivery else None
    return host if isinstance(host, str) and host in VENDORS else None


def _verified_for_target(author: str | None, repo: str, evidence: dict[str, Any]) -> bool:
    """Only the gateway's checked result for this managed delivery can qualify."""
    backend = evidence.get("backend")
    return (
        author is not None and evidence.get("author_host") == author and evidence.get("repo") == repo
        and isinstance(backend, str) and backend in VENDORS and VENDORS[author] != VENDORS[backend]
        and evidence.get("cross_vendor_verified") is True and evidence.get("blocking") == 0
        and bool(re.fullmatch("[0-9a-f]{64}", str(evidence.get("report_sha256"))))
    )


def review_label(evidence: dict[str, Any]) -> str:
    names = {"agy": "AGY", "codex": "Codex", "claude-code": "Claude Code"}
    backend = names.get(evidence.get("backend"), "未知")
    author = names.get(evidence.get("author_host"), "未知")
    status = "已验证" if evidence.get("cross_vendor_verified") is True else "未验证"
    return f"架构师 / {backend}（主开发 {author}，异厂商{status}）"


def _receipt(evidence: dict[str, Any]) -> str:
    mode = "定向复审" if evidence.get("mode") == "recheck" else "完整审查"
    if evidence.get("reused"):
        mode = "完整审查（复用开 PR 前的报告）"
    state = "通过" if evidence["state"] == "passed" else "阻断，待整改"
    # Only fixed fields and checked numeric counts belong in a public repository comment.
    return (f"RoleHub {review_label(evidence)} {mode}：**{state}**\n\n"
            f"提交 `{evidence['head']}` · 基线 `{evidence['base']}`\n\n"
            f"审查文件 {int(evidence['reviewed'])}，阻断 {int(evidence['blocking'])}，"
            f"普通建议 {int(evidence['suggestions'])}。普通建议不阻断交付。")


def get_passed_review_evidence(dispatcher: Any, proj: Any, raw: dict[str, Any]) -> dict[str, Any] | None:
    if not proj.requires_arch_review or raw.get("isCrossRepository") is not False:
        return None
    evidence = dispatcher.store.get_poll_watermark(proj.project_id, f"pr_arch_review:{raw.get('number')}") or {}
    if (
        evidence.get("state") == "passed"
        and evidence.get("base") == raw.get("baseRefOid")
        and evidence.get("head") == raw.get("headRefOid")
        and evidence.get("branch") == raw.get("baseRefName")
    ):
        author = _author_host(dispatcher, proj, raw)
        if _needs_reroute(author, proj.repo, evidence):
            return None
        if evidence.get("cross_vendor_verified") is True and not _verified_for_target(author, proj.repo, evidence):
            return {**evidence, "author_host": author, "cross_vendor_verified": False}
        return evidence
    return None


def _needs_reroute(author: str | None, repo: str, evidence: dict[str, Any]) -> bool:
    return evidence.get("repo", repo) != repo or (author is not None and author != evidence.get("author_host"))


def approval_review_passed(dispatcher: Any, proj: Any, raw: dict[str, Any]) -> bool:
    if not proj.requires_arch_review:
        return True
    return get_passed_review_evidence(dispatcher, proj, raw) is not None


async def _review(dispatcher: Any, proj: Any, raw: dict[str, Any], key: str) -> None:
    number = int(raw["number"])
    base = str(raw.get("baseRefOid") or "")
    head = str(raw.get("headRefOid") or "")
    branch = str(raw.get("baseRefName") or "")
    try:
        previous = dispatcher.store.get_poll_watermark(proj.project_id, key) or {}
        prior_block = _previous_review(previous, base, head, branch)
        async with dispatcher._architecture_review_lock:
            candidate = None if previous else _candidate(dispatcher.store, proj, base, head, branch)
            result = await asyncio.to_thread(review_pr, proj.local_path, proj.repo, base, head, prior_block,
                                             author_host=_author_host(dispatcher, proj, raw), candidate=candidate)
        same_target = (
            previous.get("base") == base
            and previous.get("head") == head
            and previous.get("branch") == branch
        )
        attempts = int(previous.get("attempts", 0)) if same_target else 0
        transient_attempts = int(previous.get("transient_attempts", 0)) if same_target else 0
        is_transient = result.get("state") == "failed" and result.get("transient") is True
        if is_transient:
            transient_attempts += 1
        else:
            attempts += 1
        evidence = {**result, "repo": proj.repo, "base": base, "head": head, "branch": branch,
                    "attempts": attempts, "transient_attempts": transient_attempts,
                    "reviewed_at": int(time.time())}
        if result["state"] in {"passed", "blocked"}:
            dispatcher.store.record_architecture_review(
                proj.project_id, proj.repo, number, evidence, _receipt(evidence),
            )
            wakeup = getattr(dispatcher, "_pr_poll_wakeup_projects", None)
            if isinstance(wakeup, set):
                wakeup.add(proj.project_id)
        else:
            if prior_block:
                evidence["previous_review"] = prior_block
            dispatcher.store.set_poll_watermark(proj.project_id, key, evidence)
        if result["state"] == "passed":
            dispatcher.store.set_poll_watermark(proj.project_id, f"pr_arch_remediation:{number}", {})
            kind = "定向复审" if result.get("mode") == "recheck" else "审查"
            text = f"✅ PR #{number} {review_label(evidence)} {kind}通过（{result['reviewed']} 个文件），等待门禁处理。"
        elif result["state"] == "blocked":
            sent = await architecture_remediation.schedule_remediation(dispatcher, proj, raw, evidence)
            if not sent:
                issue = architecture_remediation.managed_issue(dispatcher, proj, raw)
                dispatcher._enqueue_tg_alert(
                    proj, f"⚠️ PR #{number} {review_label(evidence)} 发现 {result['blocking']} 项阻断，等待整改。",
                    target=NotificationTarget.ANNOUNCE,
                    reply_markup=architecture_remediation.review_buttons(dispatcher, proj, raw, issue),
                )
            return
        elif is_transient:
            if transient_attempts < _MAX_TRANSIENT_ATTEMPTS:
                return
            text = f"⚠️ PR #{number} 架构师 / AGY 预检连续超时（{transient_attempts} 次），暂不提供审批按钮。"
        else:
            text = f"⚠️ PR #{number} 架构师审查未完成，暂不提供审批按钮。"
        dispatcher._enqueue_tg_alert(proj, text, disable_notification=True, target=NotificationTarget.ANNOUNCE)
    finally:
        dispatcher._architecture_review_inflight.discard((proj.project_id, number))


def request_review(dispatcher: Any, proj: Any, raw: dict[str, Any]) -> None:
    number = raw.get("number")
    base = str(raw.get("baseRefOid") or "")
    head = str(raw.get("headRefOid") or "")
    branch = str(raw.get("baseRefName") or "")
    if (type(number) is not int or number <= 0 or raw.get("state") != "OPEN"
            or raw.get("isCrossRepository") is not False or not is_valid_sha40(base) or not is_valid_sha40(head)):
        return
    key = f"pr_arch_review:{number}"
    prior = dispatcher.store.get_poll_watermark(proj.project_id, key) or {}
    if prior.get("base") == base and prior.get("head") == head and prior.get("branch") == branch:
        if prior.get("state") == "blocked" or (
            prior.get("state") == "passed" and not _needs_reroute(_author_host(dispatcher, proj, raw), proj.repo, prior)
        ):
            return
        if prior.get("state") == "failed":
            attempts = int(prior.get("attempts", 0))
            transient_attempts = int(prior.get("transient_attempts", 0))
            if attempts >= _MAX_REVIEW_ATTEMPTS or transient_attempts >= _MAX_TRANSIENT_ATTEMPTS:
                return
            if prior.get("transient") is True and transient_attempts > 0:
                cooldown = _TRANSIENT_BACKOFF_SECS[min(transient_attempts - 1, len(_TRANSIENT_BACKOFF_SECS) - 1)]
            else:
                cooldown = _REVIEW_RETRY_COOLDOWN_SEC
            if time.time() - int(prior.get("reviewed_at", 0)) < cooldown:
                return
    ident = (proj.project_id, number)
    if ident in dispatcher._architecture_review_inflight:
        return
    dispatcher._architecture_review_inflight.add(ident)
    task = asyncio.create_task(_review(dispatcher, proj, dict(raw), key))
    dispatcher._background_tasks.add(task)
    task.add_done_callback(dispatcher._background_tasks.discard)
