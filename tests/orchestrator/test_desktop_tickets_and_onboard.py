"""Tests for desktop ticket orchestration, role-hub onboard CLI, doctor label check, and bridge CLI."""

from __future__ import annotations

import io
import json
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

from role_hub.adapters.store import RoleHubStore
from role_hub.cli.bridge import main as bridge_main
from role_hub.cli.doctor import run_doctor
from role_hub.cli.onboard import run_onboard
from role_hub.core.models import STANDARD_GITHUB_LABELS, ErrorCode, ok_envelope
from role_hub.orchestrator.dispatcher import ProjectConfig
from role_hub.orchestrator.tickets import handle_bridge_ticket_create, handle_bridge_tickets_list


class _FakeGitHub:
    def __init__(self, *, fail_project: bool = False, missing_labels: bool = False) -> None:
        self.created_issues: list[dict[str, Any]] = []
        self.project_edits: list[dict[str, Any]] = []
        self.ensured_repos: list[tuple[str, bool]] = []
        self.fail_project = fail_project
        self.missing_labels = missing_labels
        self.issues_by_repo: dict[str, list[dict[str, Any]]] = {}

    def list_labels(self, repo: str, *, limit: int = 100) -> list[dict[str, Any]]:
        if self.missing_labels:
            return [{"name": "bug", "color": "d73a4a", "description": "bug"}]
        return list(STANDARD_GITHUB_LABELS)

    def ensure_labels(
        self, repo: str, labels: Any = STANDARD_GITHUB_LABELS, *, dry_run: bool = False
    ) -> dict[str, Any]:
        self.ensured_repos.append((repo, dry_run))
        missing = ["type:feature"] if self.missing_labels else []
        return {
            "repo": repo,
            "existingCount": 1 if self.missing_labels else len(STANDARD_GITHUB_LABELS),
            "missing": missing,
            "created": [] if dry_run else missing,
            "dryRun": dry_run,
        }

    async def aensure_labels(
        self, repo: str, labels: Any = STANDARD_GITHUB_LABELS, *, dry_run: bool = False
    ) -> dict[str, Any]:
        return self.ensure_labels(repo, labels, dry_run=dry_run)

    async def acreate_issue(self, repo: str, title: str, body: str, labels: Any = ()) -> str:
        num = len(self.created_issues) + 10
        url = f"https://github.com/{repo}/issues/{num}"
        self.created_issues.append({"repo": repo, "title": title, "body": body, "labels": list(labels), "url": url})
        return url

    async def aedit_issue_relations(self, repo: str, issue_id: int, **kwargs: Any) -> None:
        if self.fail_project:
            raise RuntimeError("missing project scope")
        self.project_edits.append({"repo": repo, "issue_id": issue_id, **kwargs})

    async def alist_issues(self, repo: str, *, state: str = "open", limit: int = 50) -> list[dict[str, Any]]:
        return list(self.issues_by_repo.get(repo, []))

    def check_auth(self) -> dict[str, Any]:
        return {"ok": True, "summary": "ok", "has_project_scope": not self.fail_project}


class _FakeDispatcher:
    def __init__(self, store: RoleHubStore, github: _FakeGitHub, projects: dict[str, ProjectConfig]) -> None:
        self.store = store
        self.github = github
        self.projects = projects


class TestDesktopTicketsAndOnboard(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rh_tickets_", dir="/tmp")
        self.root = Path(self._tmp.name)
        self.store = RoleHubStore(self.root / "state.sqlite")
        self.proj = ProjectConfig(
            project_id="demo",
            tg_chat_id=-100123,
            repo="org/demo",
            local_path=self.root / "demo",
            worktree_root=self.root / "wt",
            staging_branch="main",
            staging_url="",
            deploy_workflow="",
            ui_globs=(),
            arch_globs=(),
            owner_tg_ids=frozenset({101}),
            collaborator_tg_ids=frozenset(),
            default_thread_id=None,
            announce_thread_id=26,
            ops_thread_id=30,
            project_board_name="AI 协作",
        )

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    async def test_ticket_create_idempotent_conflict_and_project_degrade(self) -> None:
        gh = _FakeGitHub(fail_project=False, missing_labels=True)
        disp = _FakeDispatcher(self.store, gh, {"demo": self.proj})
        payload = {
            "action": "ticket_create",
            "project": "demo",
            "title": "Onboard decision",
            "type": "chore",
            "summary": "record what we do and skip",
            "inScope": ["add onboard"],
            "outOfScope": ["skip bench"],
            "idempotencyKey": "desktop:demo:1",
        }
        first = await handle_bridge_ticket_create(disp, payload)
        self.assertTrue(first["ok"])
        self.assertEqual(first["data"]["issueNumber"], 10)
        self.assertEqual(first["data"]["projectSync"], "DONE")
        self.assertTrue(first["data"]["tgNotified"])
        self.assertEqual(len(gh.created_issues), 1)
        self.assertEqual(gh.created_issues[0]["labels"], ["type:chore", "stage:prep", "needs:qa"])
        self.assertIn("skip bench", gh.created_issues[0]["body"])
        self.assertEqual(gh.ensured_repos, [("org/demo", False)])

        # Replay returns cached response without creating another issue.
        replay = await handle_bridge_ticket_create(disp, payload)
        self.assertEqual(replay, first)
        self.assertEqual(len(gh.created_issues), 1)

        # Same idempotency key with different body returns ERR_CONTRACT_INVALID.
        conflict_payload = {**payload, "title": "Different title"}
        conflict = await handle_bridge_ticket_create(disp, conflict_payload)
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["error"]["code"], ErrorCode.ERR_CONTRACT_INVALID.value)

        # Missing project scope degrades to SKIPPED without losing created issue.
        gh2 = _FakeGitHub(fail_project=True)
        disp2 = _FakeDispatcher(self.store, gh2, {"demo": self.proj})
        degraded = await handle_bridge_ticket_create(disp2, {**payload, "idempotencyKey": "desktop:demo:2"})
        self.assertTrue(degraded["ok"])
        self.assertEqual(degraded["data"]["projectSync"], "SKIPPED")
        self.assertEqual(degraded["data"]["issueNumber"], 10)

    async def test_tickets_list_and_filter(self) -> None:
        gh = _FakeGitHub()
        gh.issues_by_repo["org/demo"] = [
            {
                "number": 1,
                "title": "Alpha onboarding",
                "state": "OPEN",
                "labels": [{"name": "type:chore"}],
                "url": "u1",
                "createdAt": "2026-12-22T01:00:00Z",
            },
            {
                "number": 2,
                "title": "Beta fix",
                "state": "CLOSED",
                "labels": [],
                "url": "u2",
                "createdAt": "2026-12-20T01:00:00Z",
            },
        ]
        disp = _FakeDispatcher(self.store, gh, {"demo": self.proj})
        res = await handle_bridge_tickets_list(disp, {"action": "tickets", "query": "alpha", "limit": 10})
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["count"], 1)
        self.assertEqual(res["data"]["items"][0]["number"], 1)

        bad = await handle_bridge_tickets_list(disp, {"action": "tickets", "project": "missing"})
        self.assertFalse(bad["ok"])

    def test_onboard_dry_run_confirm_and_sync_labels(self) -> None:
        cfg_path = self.root / "projects.yaml"
        seed = {
            "schemaVersion": 1,
            "projects": [
                {
                    "project_id": "role-hub",
                    "tg_chat_id": -100123,
                    "repo": "org/role-hub",
                    "local_path": str(self.root / "role-hub"),
                    "worktree_root": str(self.root / "wt/role-hub"),
                    "owner_tg_ids": [101],
                    "announce_thread_id": 26,
                    "ops_thread_id": 30,
                    "project_board_name": "AI 协作",
                }
            ],
        }
        cfg_path.write_text(yaml.safe_dump(seed, allow_unicode=True, sort_keys=False), encoding="utf-8")
        gh = _FakeGitHub(missing_labels=True)

        dry = run_onboard(
            config_path=cfg_path,
            repo="org/agent-relay",
            local_path=str(self.root / "agent-relay"),
            description="relay",
            confirm=False,
            github_adapter=gh,
        )
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["data"]["dryRun"])
        self.assertEqual(len(yaml.safe_load(cfg_path.read_text(encoding="utf-8"))["projects"]), 1)

        applied = run_onboard(
            config_path=cfg_path,
            repo="org/agent-relay",
            local_path=str(self.root / "agent-relay"),
            description="relay",
            confirm=True,
            github_adapter=gh,
        )
        self.assertTrue(applied["ok"])
        self.assertFalse(applied["data"]["dryRun"])
        self.assertIsNotNone(applied["data"]["backupPath"])
        self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)
        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))["projects"]
        self.assertEqual(len(loaded), 2)
        self.assertEqual(loaded[1]["tg_chat_id"], -100123)
        self.assertEqual(loaded[1]["announce_thread_id"], 26)
        self.assertEqual(loaded[1]["project_board_name"], "AI 协作")

        synced = run_onboard(config_path=cfg_path, sync_labels=True, confirm=True, github_adapter=gh)
        self.assertTrue(synced["ok"])
        self.assertEqual(len(synced["data"]["labelsReport"]), 2)

        bad_repo = run_onboard(
            config_path=cfg_path,
            repo="../evil/repo",
            local_path=str(self.root / "x"),
            github_adapter=gh,
        )
        self.assertFalse(bad_repo["ok"])

        class _ErrGh(_FakeGitHub):
            def ensure_labels(self, repo: str, labels: Any = STANDARD_GITHUB_LABELS, *, dry_run: bool = False):
                raise RuntimeError("api down")

        err_sync = run_onboard(config_path=cfg_path, sync_labels=True, confirm=True, github_adapter=_ErrGh())
        self.assertFalse(err_sync["ok"])

    def test_doctor_online_reports_missing_repo_labels(self) -> None:
        state_dir = self.root / "state"
        state_dir.mkdir()
        tok = state_dir / "tg.token"
        tok.write_text("fake-token", encoding="utf-8")
        tok.chmod(0o600)
        cfg = state_dir / "projects.yaml"
        cfg.write_text(
            yaml.safe_dump(
                {
                    "schemaVersion": 1,
                    "projects": [
                        {
                            "project_id": "demo",
                            "tg_chat_id": -100123,
                            "repo": "org/demo",
                            "local_path": str(self.root / "demo"),
                            "worktree_root": str(self.root / "wt"),
                            "owner_tg_ids": [101],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        repo_dir = Path(__file__).resolve().parents[2]

        class _FakeTg:
            def __init__(self, _t: str) -> None:
                pass

            def get_me(self) -> dict[str, Any]:
                return {"username": "bot", "can_read_all_group_messages": True}

        class _FakeAgy:
            def check_health(self) -> dict[str, Any]:
                return {"ok": True}

        bad_res = run_doctor(
            repo_root=repo_dir,
            offline=False,
            state_dir=state_dir,
            telegram_factory=_FakeTg,
            github_adapter=_FakeGitHub(missing_labels=True),
            agy_runner=_FakeAgy(),
        )
        self.assertFalse(bad_res["data"]["ok"])
        self.assertEqual(bad_res["data"]["checks"]["repo_labels"]["status"], "FAIL")
        self.assertIn("demo", bad_res["data"]["checks"]["repo_labels"]["missingByProject"])

        good_res = run_doctor(
            repo_root=repo_dir,
            offline=False,
            state_dir=state_dir,
            telegram_factory=_FakeTg,
            github_adapter=_FakeGitHub(missing_labels=False),
            agy_runner=_FakeAgy(),
        )
        self.assertTrue(good_res["data"]["ok"])
        self.assertEqual(good_res["data"]["checks"]["repo_labels"]["status"], "PASS")
        self.assertTrue(good_res["data"]["checks"]["gh_auth"]["has_project_scope"])

    def test_bridge_cli_ticket_commands(self) -> None:
        tok_file = self.root / "bridge.token"
        tok_file.write_text("tok", encoding="utf-8")
        buf = io.StringIO()
        with patch("role_hub.cli.bridge.send_ipc_request", return_value=ok_envelope({"ok": True}).to_dict()) as m:
            with redirect_stdout(buf):
                rc1 = bridge_main(
                    [
                        "--socket",
                        str(self.root / "s.sock"),
                        "--token-file",
                        str(tok_file),
                        "ticket-create",
                        "--project",
                        "demo",
                        "--title",
                        "hello",
                        "--type",
                        "chore",
                        "--in-scope",
                        "a",
                        "--out-of-scope",
                        "b",
                        "--idempotency-key",
                        "k1",
                    ]
                )
                rc2 = bridge_main(
                    [
                        "--socket",
                        str(self.root / "s.sock"),
                        "--token-file",
                        str(tok_file),
                        "tickets",
                        "--project",
                        "demo",
                        "--state",
                        "open",
                        "--limit",
                        "5",
                    ]
                )
        self.assertEqual((rc1, rc2), (0, 0))
        self.assertEqual(m.call_args_list[0].args[2]["action"], "ticket_create")
        self.assertEqual(m.call_args_list[1].args[2]["action"], "tickets")
        self.assertEqual(json.loads(buf.getvalue().splitlines()[0])["ok"], True)
