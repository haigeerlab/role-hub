"""role-hubd daemon entry shell (minimal glue layer)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import stat
from pathlib import Path

from role_hub.adapters.agy_runner import AgyRunner, inspect_live_process, kill_process_group
from role_hub.adapters.github import GitHubAdapter
from role_hub.adapters.ipc_server import BridgeIpcServer, generate_and_save_client_token
from role_hub.adapters.store import RoleHubStore
from role_hub.adapters.telegram import TelegramAdapter
from role_hub.core.models import ErrorCode, error_envelope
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
    ipc = BridgeIpcServer(state_dir / "bridge.sock", token, dispatcher.handle_bridge_request)

    async def _run() -> None:
        await ipc.start()
        tick = 0
        try:
            while True:
                offset = store.get_tg_cursor(dispatcher.bot_id) + 1
                try:
                    updates = await telegram.aget_updates(offset=offset, timeout=2)
                    for upd in updates:
                        await dispatcher.handle_tg_update(upd)
                except RuntimeError:
                    pass
                await dispatcher.flush_outbox_once()
                if tick % 15 == 0:
                    await scheduler.tick_health_probe()
                    for proj in projects.values():
                        try:
                            await scheduler.tick_deploy_poll(proj)
                        except RuntimeError:
                            pass
                tick += 1
                await asyncio.sleep(2.0)
        finally:
            await ipc.stop()
            store.close()

    asyncio.run(_run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
