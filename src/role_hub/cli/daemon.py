"""role-hubd daemon entry shell (minimal glue layer)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import stat
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from role_hub.adapters.agy_runner import AgyRunner, inspect_live_process, kill_process_group
from role_hub.adapters.github import GitHubAdapter
from role_hub.adapters.ipc_server import BridgeIpcServer, generate_and_save_client_token
from role_hub.adapters.store import RoleHubStore
from role_hub.adapters.telegram import TelegramAdapter
from role_hub.core.media_cards import DEFAULT_TG_BOT_COMMANDS
from role_hub.core.models import ErrorCode, error_envelope
from role_hub.core.parsers import redact_secrets
from role_hub.orchestrator import release_authorization
from role_hub.orchestrator.dispatcher import RoleHubDispatcher, load_projects_config
from role_hub.orchestrator.regression import RegressionCoordinator
from role_hub.orchestrator.scheduler import RoleHubScheduler

SLOW_POLL_INTERVAL_SEC = 120.0
FAST_PR_POLL_INTERVAL_SEC = 20.0


def _read_tg_token(state_dir: Path) -> str:
    env_tok = os.environ.get("ROLE_HUB_TG_TOKEN", "").strip()
    if env_tok:
        return env_tok
    token_file = state_dir / "tg.token"
    if token_file.is_file() and stat.S_IMODE(token_file.stat().st_mode) == 0o600:
        return token_file.read_text(encoding="utf-8").strip()
    return ""


def _log_stderr(message: str, secrets: tuple[str, ...]) -> None:
    print(f"[role-hubd] {redact_secrets(message, secrets)}", file=sys.stderr, flush=True)


class PrPollCoordinator:
    """Dual-cadence polling: slow full sweep + fast polling for active/woken PR projects."""

    def __init__(
        self,
        dispatcher: Any,
        scheduler: Any,
        projects: dict[str, Any],
        secrets: tuple[str, ...] = (),
        *,
        slow_interval_sec: float = SLOW_POLL_INTERVAL_SEC,
        fast_interval_sec: float = FAST_PR_POLL_INTERVAL_SEC,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._dispatcher = dispatcher
        self._scheduler = scheduler
        self._projects = projects
        self._secrets = secrets
        self.slow_interval_sec = slow_interval_sec
        self.fast_interval_sec = fast_interval_sec
        self._clock = clock
        self.active_pr_projects: set[str] = set()
        self.last_slow_poll_at: float | None = None
        self.last_fast_pr_poll_at: float = 0.0
        if not isinstance(getattr(dispatcher, "_pr_poll_wakeup_projects", None), set):
            dispatcher._pr_poll_wakeup_projects = set()

    def _wakeup_set(self) -> set[str]:
        wakeup = getattr(self._dispatcher, "_pr_poll_wakeup_projects", None)
        if not isinstance(wakeup, set):
            wakeup = set()
            self._dispatcher._pr_poll_wakeup_projects = wakeup
        return wakeup

    async def _run_slow_poll(self) -> None:
        open_prs_cache: dict[str, list[dict[str, object]]] = {}
        wakeup = self._wakeup_set()
        for proj in self._projects.values():
            if proj.pr_approvals.enabled:
                try:
                    prs = await self._dispatcher.github.alist_open_prs_with_status(proj.repo, limit=50)
                    open_prs_cache[proj.project_id] = prs
                    if prs:
                        self.active_pr_projects.add(proj.project_id)
                    else:
                        self.active_pr_projects.discard(proj.project_id)
                except (RuntimeError, ValueError, TypeError, OSError) as exc:
                    _log_stderr(f"open_prs_fetch({proj.project_id}) failed: {exc}", self._secrets)
            probes: list[tuple[str, Awaitable[Any]]] = [
                ("release_poll", self._scheduler.tick_release_poll(proj)),
                ("release_authorization", release_authorization.tick(self._dispatcher, proj)),
                ("new_issue_poll", self._scheduler.tick_new_issue_poll(proj)),
                ("daily_patrol", self._scheduler.tick_daily_patrol(proj)),
            ]
            if proj.pr_approvals.enabled and proj.project_id in open_prs_cache:
                wakeup.discard(proj.project_id)
                probes.append(
                    (
                        "pr_approval_poll",
                        self._scheduler.tick_pr_approval_poll(
                            proj, open_prs=open_prs_cache[proj.project_id]
                        ),
                    )
                )
            for probe_name, coro in probes:
                try:
                    await coro
                except (RuntimeError, ValueError, TypeError, OSError) as exc:
                    _log_stderr(f"{probe_name}({proj.project_id}) failed: {exc}", self._secrets)
        for cid in sorted({p.tg_chat_id for p in self._projects.values()}):
            for dash_name, coro in (
                ("assets_dashboard", self._scheduler.tick_assets_dashboard(cid)),
                (
                    "active_dashboard",
                    self._scheduler.tick_active_dashboard(cid, open_prs_by_project=open_prs_cache),
                ),
            ):
                try:
                    await coro
                except RuntimeError as exc:
                    _log_stderr(f"{dash_name}({cid}) failed: {exc}", self._secrets)
        done_at = self._clock()
        self.last_slow_poll_at = done_at
        self.last_fast_pr_poll_at = done_at

    async def _run_fast_poll(self, target_pids: set[str], wakeup_targets: set[str] | None = None) -> None:
        woken = wakeup_targets or set()
        for pid in sorted(target_pids):
            proj = self._projects.get(pid)
            if proj is None or not proj.pr_approvals.enabled:
                continue
            try:
                prs = await self._dispatcher.github.alist_open_prs_with_status(proj.repo, limit=50)
            except (RuntimeError, ValueError, TypeError, OSError) as exc:
                if pid in woken:
                    self.active_pr_projects.add(pid)
                _log_stderr(f"fast_open_prs_fetch({pid}) failed: {exc}", self._secrets)
                continue
            if prs:
                self.active_pr_projects.add(pid)
            else:
                self.active_pr_projects.discard(pid)
            try:
                await self._scheduler.tick_pr_approval_poll(proj, open_prs=prs)
            except (RuntimeError, ValueError, TypeError, OSError) as exc:
                _log_stderr(f"fast_pr_approval_poll({pid}) failed: {exc}", self._secrets)
        self.last_fast_pr_poll_at = self._clock()

    async def run_tick(self) -> str:
        now = self._clock()
        if self.last_slow_poll_at is None or (now - self.last_slow_poll_at) >= self.slow_interval_sec:
            await self._run_slow_poll()
            return "slow"
        wakeup = self._wakeup_set()
        wakeup_pids = set(wakeup)
        wakeup.clear()
        fast_candidates = {
            pid
            for pid in (self.active_pr_projects | wakeup_pids)
            if pid in self._projects and self._projects[pid].pr_approvals.enabled
        }
        wakeup_targets = wakeup_pids & fast_candidates
        if wakeup_targets or (fast_candidates and (now - self.last_fast_pr_poll_at) >= self.fast_interval_sec):
            await self._run_fast_poll(fast_candidates, wakeup_targets)
            return "fast"
        return "idle"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="role-hubd daemon")
    parser.add_argument("--config", required=True, help="Path to projects.yaml")
    parser.add_argument("--state-dir", default=str(Path.home() / ".role-hub"))
    parser.add_argument("--roles-dir", default="roles")
    parser.add_argument("--schema", default="schemas/role_result.schema.json")
    args = parser.parse_args(argv)

    state_dir = Path(args.state_dir)
    tg_token = _read_tg_token(state_dir)
    if not tg_token:
        print(
            json.dumps(
                error_envelope(
                    ErrorCode.ERR_CONTRACT_INVALID, "ROLE_HUB_TG_TOKEN or 0600 tg.token is required"
                ).to_dict()
            )
        )
        return 2

    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    store = RoleHubStore(state_dir / "state.db")
    store.recover_in_progress_on_startup(inspect_live_process, kill_process_group)
    projects = load_projects_config(args.config)
    telegram = TelegramAdapter(tg_token)
    regression = RegressionCoordinator(store)
    dispatcher = RoleHubDispatcher(
        store=store,
        projects=projects,
        telegram=telegram,
        github=GitHubAdapter(),
        agy_runner=AgyRunner(state_dir=state_dir, use_sandbox_exec=True),
        roles_dir=args.roles_dir,
        sandbox_root=state_dir.parent / ".role-hub-sandbox",
        schema_path=args.schema,
        regression=regression,
    )
    scheduler = RoleHubScheduler(dispatcher, regression)
    token = generate_and_save_client_token(state_dir / "bridge.token")
    secrets = (tg_token, token)
    ipc = BridgeIpcServer(state_dir / "bridge.sock", token, dispatcher.handle_bridge_request)

    async def _run() -> None:
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass
        await ipc.start()
        _log_stderr(f"started projects={','.join(sorted(projects))}", secrets)
        try:
            await telegram.aset_my_commands(DEFAULT_TG_BOT_COMMANDS)
        except RuntimeError as exc:
            _log_stderr(f"set_my_commands failed: {exc}", secrets)
        tick = 0
        coordinator = PrPollCoordinator(dispatcher, scheduler, projects, secrets)
        try:
            while not stop_event.is_set():
                offset = store.get_tg_cursor(dispatcher.bot_id) + 1
                try:
                    updates = await telegram.aget_updates(offset=offset, timeout=2)
                    for upd in updates:
                        await dispatcher.handle_tg_update(upd)
                except RuntimeError as exc:
                    _log_stderr(f"get_updates failed: {exc}", secrets)
                await dispatcher.flush_outbox_once()
                if tick % 15 == 0:
                    await scheduler.tick_health_probe()
                    for proj in projects.values():
                        try:
                            await scheduler.tick_deploy_poll(proj)
                        except RuntimeError as exc:
                            _log_stderr(f"deploy_poll({proj.project_id}) failed: {exc}", secrets)
                await coordinator.run_tick()
                tick += 1
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass
        finally:
            _log_stderr("stopping", secrets)
            await ipc.stop()
            store.close()

    asyncio.run(_run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
