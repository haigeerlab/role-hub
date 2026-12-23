"""Owner release authorization cards bound to a current version, main commit and CI."""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path
from typing import Any

from role_hub.adapters import release_authorization as driver
from role_hub.core.models import ErrorCode, error_envelope, ok_envelope
from role_hub.core.notifications import NotificationTarget
from role_hub.orchestrator import development_delivery

_KEY = "pending_release_authorization"
_AUTH_TTL = 86400


async def changed_version(dispatcher: Any, proj: Any, raw: dict[str, Any]) -> str | None:
    try:
        profile = await asyncio.to_thread(driver.release_profile, proj.local_path)
        if profile is None or not any(f.get("path") == profile["version_file"] for f in raw.get("files") or []
                                      if isinstance(f, dict)):
            return None
        old, new = await asyncio.gather(*(
            dispatcher.github.aversion_at(proj.repo, profile["version_file"], raw.get(field, ""))
            for field in ("baseRefOid", "headRefOid")
        ))
        if driver.version_number(new) is not None and driver.version_number(old) is not None:
            if driver.version_number(new) > driver.version_number(old):
                return new.removeprefix("v")
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


async def snapshot(dispatcher: Any, proj: Any) -> dict[str, Any] | None:
    if not proj.release_flow or not proj.pr_approvals.enabled or not proj.watch_releases:
        return None
    profile = await asyncio.to_thread(driver.release_profile, proj.local_path)
    if profile is None or profile.get("policy") == "auto":
        return None
    return await dispatcher.github.arelease_snapshot(proj.repo, proj.staging_branch, profile)


def _mark(dispatcher: Any, proj: Any, msg_id: int, label: str) -> None:
    dispatcher.store.enqueue_outbox("telegram", "edit_reply_markup", {
        "chat_id": proj.tg_chat_id, "message_id": msg_id,
        "reply_markup": {"inline_keyboard": [[{"text": label, "callback_data": "done"}]]},
    })


async def tick(dispatcher: Any, proj: Any) -> bool:
    previous = dispatcher.store.get_poll_watermark(proj.project_id, _KEY) or {}
    try:
        plan = await snapshot(dispatcher, proj)
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
        return False
    reconciled = False
    if (plan != previous.get("plan") and previous.get("state") in {"approved_manual", "executed", "failed"}
            and previous.get("message_id")):
        approved = previous["plan"]
        tag = "v" + approved["version"]
        try:
            release = await dispatcher.github.aget_release(proj.repo, tag)
            if (release.get("tagName") == tag and release.get("publishedAt") and not release.get("isDraft")
                    and not release.get("isPrerelease")
                    and await dispatcher.github.aresolve_release_commit(proj.repo, tag) == approved["head"]):
                label = "✅ 已发布 · 后续安装待核验" if previous["state"] == "failed" else "✅ 已发布"
                _mark(dispatcher, proj, int(previous["message_id"]), label)
                previous = {**previous, "state": "published"}
                dispatcher.store.set_poll_watermark(proj.project_id, _KEY, previous)
                reconciled = True
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            pass
    if plan is None:
        return reconciled
    now = int(time.time())
    if previous.get("plan") == plan:
        age = now - int(previous.get("at", 0))
        state = previous.get("state")
        if (state not in {"notified", "failed", "running"}
                or (state == "notified" and (not plan["ci_green"] or age < _AUTH_TTL))
                or (state == "failed" and age < 300)
                or (state == "running" and age < 1800)):
            return False
    if previous.get("state") == "running" and now - int(previous.get("at", 0)) < 1800:
        return False
    tag = "v" + plan["version"]
    if not plan["ci_green"]:
        text = f"⏳ {tag} 发版待办 · 等待主干 CI 通过。"
        buttons = []
    else:
        manual = plan.get("policy") == "human" or plan.get("driver") != "plugin"
        mode = "授权后由人工完成发布" if manual else "授权后调用 Autopilot 发版流程"
        text = f"📦 发版授权 {tag}\n目标 {plan['base']}:{plan['head'][:12]} · CI 通过\n{mode}。"
        aid = dispatcher.store.create_callback_action(
            proj.tg_chat_id, proj.project_id, "release_authorize", plan, ttl_sec=_AUTH_TTL,
        )
        buttons = [{"text": f"✅ 授权发布 {tag}", "callback_data": f"act:{aid}"}]
    buttons.append({"text": "查看 GitHub 发布", "url": f"https://github.com/{proj.repo}/releases"})
    dispatcher._enqueue_tg_alert(proj, text, target=NotificationTarget.ANNOUNCE,
                                 reply_markup={"inline_keyboard": [buttons]})
    dispatcher.store.set_poll_watermark(proj.project_id, _KEY, {"plan": plan, "state": "notified", "at": now})
    return True


async def _execute(dispatcher: Any, proj: Any, plan: dict[str, Any], owner_id: int, msg_id: int) -> None:
    try:
        current = await snapshot(dispatcher, proj)
        if current != plan or not plan["ci_green"]:
            raise RuntimeError("release snapshot changed")
        lock_key = (str(Path(proj.local_path).expanduser().resolve()), "managed")
        lock = dispatcher._workspace_locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            current = await snapshot(dispatcher, proj)
            if current != plan:
                raise RuntimeError("release snapshot changed while waiting for repository lock")
            await development_delivery.prepare_context(dispatcher, proj, 0)
            await asyncio.to_thread(driver.execute_plugin_release, proj.local_path, proj.repo, plan, owner_id)
        result, label = "executed", "✅ 发版流程执行完成"
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
        result, label = "failed", "⚠️ 发版执行受阻 · 等待重试"
    dispatcher.store.set_poll_watermark(proj.project_id, _KEY,
                                        {"plan": plan, "state": result, "at": int(time.time()), "message_id": msg_id})
    _mark(dispatcher, proj, msg_id, label)
    dispatcher._enqueue_tg_alert(proj, f"{label} v{plan['version']}。", target=NotificationTarget.ANNOUNCE,
                                 detail_url=f"https://github.com/{proj.repo}/releases")


async def authorize(dispatcher: Any, proj: Any, plan: dict[str, Any], owner_id: int,
                    msg_id: int, callback_id: str) -> dict[str, Any]:
    if owner_id not in proj.owner_tg_ids:
        return error_envelope(ErrorCode.ERR_AUTH_DENIED, "not project owner").to_dict()
    try:
        current = await snapshot(dispatcher, proj)
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
        current = None
    if current is None or current != plan or not current.get("ci_green"):
        _mark(dispatcher, proj, msg_id, "⚠️ 发版目标变化 · 授权失效")
        await dispatcher._answer_cb_safe(callback_id, "发版版本、目标或 CI 已变化", show_alert=True)
        previous = dispatcher.store.get_poll_watermark(proj.project_id, _KEY) or {}
        if previous.get("plan") == plan and previous.get("state") == "notified":
            dispatcher.store.set_poll_watermark(proj.project_id, _KEY, {})
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "release snapshot mismatch").to_dict()
    previous = dispatcher.store.get_poll_watermark(proj.project_id, _KEY) or {}
    if (previous.get("plan") == plan
            and previous.get("state") in {"running", "approved_manual", "executed", "published"}):
        await dispatcher._answer_cb_safe(callback_id, "已受理该版本授权")
        return ok_envelope({"action": "release_authorize", "version": plan["version"]}).to_dict()
    manual = plan.get("policy") != "auto-confirm" or plan.get("driver") != "plugin"
    state = "approved_manual" if manual else "running"
    dispatcher.store.set_poll_watermark(proj.project_id, _KEY, {
        "plan": plan, "state": state, "owner": owner_id, "at": int(time.time()), "message_id": msg_id,
    })
    dispatcher._audit("release_authorized", project=proj.project_id, owner=owner_id,
                      version=plan["version"], head=plan["head"])
    if manual:
        _mark(dispatcher, proj, msg_id, "☑️ 已授权 · 等待人工发布")
        dispatcher._enqueue_tg_alert(proj, f"v{plan['version']} 已获 Owner 发布授权，现行策略要求人工发布。",
                                     target=NotificationTarget.ANNOUNCE,
                                     detail_url=f"https://github.com/{proj.repo}/releases/new")
    else:
        _mark(dispatcher, proj, msg_id, "☑️ 已授权 · 发版执行中")
        task = asyncio.create_task(_execute(dispatcher, proj, plan, owner_id, msg_id))
        dispatcher._background_tasks.add(task)
        task.add_done_callback(dispatcher._background_tasks.discard)
    await dispatcher._answer_cb_safe(callback_id, "已受理发布授权")
    return ok_envelope({"action": "release_authorize", "version": plan["version"]}).to_dict()
