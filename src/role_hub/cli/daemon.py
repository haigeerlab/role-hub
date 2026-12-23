"""role-hubd daemon entry shell (minimal glue layer)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import stat
import sys
from collections.abc import Awaitable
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
                if tick % 30 == 0:
                    open_prs_cache: dict[str, list[dict[str, object]]] = {}
                    for proj in projects.values():
                        if proj.pr_approvals.enabled:
                            try:
                                open_prs_cache[proj.project_id] = await dispatcher.github.alist_open_prs_with_status(
                                    proj.repo, limit=50
                                )
                            except (RuntimeError, ValueError, TypeError, OSError) as exc:
                                _log_stderr(f"open_prs_fetch({proj.project_id}) failed: {exc}", secrets)
                        probes: list[tuple[str, Awaitable[Any]]] = [
                            ("release_poll", scheduler.tick_release_poll(proj)),
                            ("release_authorization", release_authorization.tick(dispatcher, proj)),
                            ("new_issue_poll", scheduler.tick_new_issue_poll(proj)),
                            ("daily_patrol", scheduler.tick_daily_patrol(proj)),
                        ]
                        if proj.pr_approvals.enabled and proj.project_id in open_prs_cache:
                            probes.append(
                                (
                                    "pr_approval_poll",
                                    scheduler.tick_pr_approval_poll(
                                        proj, open_prs=open_prs_cache[proj.project_id]
                                    ),
                                )
                            )
                        for probe_name, coro in probes:
                            try:
                                await coro
                            except (RuntimeError, ValueError, TypeError, OSError) as exc:
                                _log_stderr(f"{probe_name}({proj.project_id}) failed: {exc}", secrets)
                    for cid in sorted({p.tg_chat_id for p in projects.values()}):
                        for dash_name, coro in (
                            ("assets_dashboard", scheduler.tick_assets_dashboard(cid)),
                            (
                                "active_dashboard",
                                scheduler.tick_active_dashboard(cid, open_prs_by_project=open_prs_cache),
                            ),
                        ):
                            try:
                                await coro
                            except RuntimeError as exc:
                                _log_stderr(f"{dash_name}({cid}) failed: {exc}", secrets)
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
