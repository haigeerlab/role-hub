# AGENTS.md — `role-hub` AI Navigation Map

> `haigeerlab/role-hub`: `Python >= 3.10` standard-library-first runtime with minimal dependencies (`PyYAML`, `jsonschema`).

## Authoritative  Docs

- PRD: [docs/PRD.md](./docs/PRD.md)
- Dictionary (roles, labels, commands, error codes): [docs/GLOSSARY.md](./docs/GLOSSARY.md)
- State machine & recovery: [docs/FLOWS-AND-STATES.md](./docs/FLOWS-AND-STATES.md)
- External & IPC contracts: [docs/CONTRACTS.md](./docs/CONTRACTS.md)
- Architecture & SQLite schema: [docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md)
- Role harness specs: [docs/ROLE-HARNESS-SPEC.md](./docs/ROLE-HARNESS-SPEC.md)
- Test strategy & Gate-0: [docs/TESTING-STRATEGY.md](./docs/TESTING-STRATEGY.md)
- Capability map: [spec/CAPABILITY-MAP.md](./spec/CAPABILITY-MAP.md)
- Tier-A redlines (protected): [CONSTRAINTS.md](./CONSTRAINTS.md)
- Harness manifest: [.harness/manifest.json](./.harness/manifest.json)

## Layers & Hard Boundaries

- `src/role_hub/core/`: L1 pure decision kernel (zero I/O, no `adapters`/`orchestrator`/`cli`/`subprocess`/`socket`/`urllib`/`sqlite3`/`os`/`shutil`/`pathlib.Path`, no `Path.resolve()`).
- `src/role_hub/adapters/`: L2 thin I/O adapters (SQLite WAL single-thread executor, Telegram, GitHub `gh`, Git Worktree + 3-check cleanup, `agy` runner, Unix Socket `0600` IPC, memos).
- `src/role_hub/orchestrator/`: L3 single use-case core (`dispatcher`, `regression`, `scheduler`).
- `src/role_hub/cli/`: L4 thin entry shells (`daemon`, `bridge`, `mcp_server`, `doctor`).
- `roles/<role_id>/`: static 6-role declarative harness packages (`product`, `designer`, `architect`, `dev-hotfix`, `qa`, `security`).
- `templates/`: Issue templates, example `projects.yaml`, and `launchd` plist template.

## Common Commands

```bash
ruff check src tests
python3 -m unittest discover -s tests -t . -v
.venv/bin/coverage run --branch --source=src/role_hub/core -m unittest discover -s tests/unit -t .
.venv/bin/coverage report -m --fail-under=95
arch-harness check --json
arch-harness evolve --json
PYTHONPATH=src python3 -m role_hub.cli.doctor --offline --json
```

## Repo Hygiene

- User-facing reports and Git commit messages use Chinese with conventional type prefix; code and comments use English.
- Never commit local absolute paths, usernames, plaintext tokens, or `.venv/`.
- Never weaken `CONSTRAINTS.md` or `.harness/manifest.json` judge fields without explicit human approval.
- Never modify existing `haigeerlab` plugins (`autopilot`, `spec-guard`, `arch-harness`, `delegate`, `kb`, `agent-relay`).
