"""role-hubd daemon entry shell (minimal glue layer)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path

from role_hub.adapters.agy_runner import AgyRunner, inspect_live_process, kill_process_group
from role_hub.adapters.github import GitHubAdapter
from role_hub.adapters.ipc_server import BridgeIpcServer, generate_and_save_client_token
from role_hub.adapters.store import RoleHubStore
from role_hub.adapters.telegram import TelegramAdapter
from role_hub.core.models import ErrorCode, error_envelope
from role_hub.orchestrator.dispatcher import RoleHubDispatcher, load_projects_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="role-hubd daemon")
    parser.add_argument("--config", required=True, help="Path to projects.yaml")
    parser.add_argument("--state-dir", default=str(Path.home() / ".role-hub"))
    parser.add_argument("--roles-dir", default="roles")
    parser.add_argument("--schema", default="schemas/role_result.schema.json")
    args = parser.parse_args(argv)

    tg_token = os.environ.get("ROLE_HUB_TG_TOKEN", "")
    if not tg_token:
        print(json.dumps(error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "ROLE_HUB_TG_TOKEN is required").to_dict()))
        return 2

    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    store = RoleHubStore(state_dir / "state.db")
    store.recover_in_progress_on_startup(inspect_live_process, kill_process_group)
    projects = load_projects_config(args.config)
    dispatcher = RoleHubDispatcher(
        store=store,
        projects=projects,
        telegram=TelegramAdapter(tg_token),
        github=GitHubAdapter(),
        agy_runner=AgyRunner(state_dir=state_dir, use_sandbox_exec=True),
        roles_dir=args.roles_dir,
        sandbox_root=state_dir.parent / ".role-hub-sandbox",
        schema_path=args.schema,
    )
    token = generate_and_save_client_token(state_dir / "bridge.token")
    ipc = BridgeIpcServer(state_dir / "bridge.sock", token, dispatcher.handle_bridge_request)

    async def _run() -> None:
        await ipc.start()
        try:
            while True:
                await dispatcher.flush_outbox_once()
                await asyncio.sleep(2.0)
        finally:
            await ipc.stop()
            store.close()

    asyncio.run(_run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
