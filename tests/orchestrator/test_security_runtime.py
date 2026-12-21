"""Runtime integration tests for M3-security-runtime wiring."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from role_hub.adapters.agy_runner import AgyRunner
from role_hub.adapters.github import GitHubAdapter
from role_hub.adapters.store import RoleHubStore
from role_hub.adapters.telegram import TelegramAdapter
from role_hub.cli.doctor import STATIC_ROLES, run_doctor
from role_hub.core.models import (
    ROLE_RESULT_JSON_SCHEMA,
    ErrorCode,
    SignoffRecord,
    SignoffStatus,
)
from role_hub.core.signoff import match_glob_patterns
from role_hub.orchestrator.dispatcher import (
    DEFAULT_SECURITY_GLOBS,
    ProjectConfig,
    RoleHubDispatcher,
    load_projects_config,
)
from role_hub.orchestrator.regression import RegressionCoordinator, format_deploy_card
from role_hub.orchestrator.scheduler import RoleHubScheduler, format_daily_patrol_card

REPO_ROOT = Path(__file__).resolve().parents[2]
SHA1 = "1" * 40
SHA2 = "2" * 40


class _SecurityFakeAgy(AgyRunner):
    def __init__(self, output: dict[str, Any]) -> None:
        super().__init__(agy_bin="agy")
        self.output = output
        self.last_mode: str | None = None

    async def arun_role(self, prompt: str, schema_path: str | Path, **kwargs: Any) -> dict[str, Any]:
        self.last_mode = str(kwargs.get("mode", ""))
        return {
            "ok": True,
            "error_code": None,
            "structured_output": self.output,
            "conversation_id": "conv-sec",
            "usage": {},
        }


class TestSecurityRuntime(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo_dir = self.root / "repo"
        self.repo_dir.mkdir()
        self.store = RoleHubStore(self.root / "state.db")
        self.tg_sent: list[str] = []
        self.gh_calls: list[list[str]] = []
        self.issue_labels: dict[int, list[str]] = {
            7: ["type:bug", "needs:qa", "needs:security", "priority:p0", "stage:in-staging"],
        }

        def fake_post(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            self.tg_sent.append(str(payload.get("text", "")))
            return {"ok": True, "result": {"message_id": len(self.tg_sent)}}

        def fake_gh(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            self.gh_calls.append(argv)
            if len(argv) >= 4 and argv[1] == "issue" and argv[2] == "view":
                iid = int(argv[3])
                labels = [{"name": lb} for lb in self.issue_labels.get(iid, [])]
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps({"number": iid, "state": "OPEN", "labels": labels}),
                    stderr="",
                )
            if "list" in argv and "issue" in argv:
                items = [
                    {
                        "number": 21,
                        "labels": [
                            {"name": "stage:in-staging"},
                            {"name": "needs:security"},
                            {"name": "needs:qa"},
                        ],
                    },
                    {
                        "number": 22,
                        "labels": [
                            {"name": "stage:in-staging"},
                            {"name": "needs:security"},
                            {"name": "signoff:security"},
                            {"name": "needs:qa"},
                        ],
                    },
                ]
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(items), stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

        self.proj = ProjectConfig(
            project_id="pilot",
            tg_chat_id=-1001,
            repo="haigeerlab/pilot",
            local_path=str(self.repo_dir),
            worktree_root=str(self.root / "wt"),
            owner_tg_ids=frozenset({1}),
            collaborator_tg_ids=frozenset({2}),
        )
        self.agy = _SecurityFakeAgy(self._valid_output("GRANT"))
        self.regression = RegressionCoordinator(self.store, debounce_sec=0.01)
        self.dispatcher = RoleHubDispatcher(
            store=self.store,
            projects={"pilot": self.proj},
            telegram=TelegramAdapter("mock-token", http_post=fake_post),
            github=GitHubAdapter(runner=fake_gh),
            agy_runner=self.agy,
            roles_dir=REPO_ROOT / "roles",
            sandbox_root=self.root / "sandbox",
            schema_path=REPO_ROOT / "schemas" / "role_result.schema.json",
            regression=self.regression,
        )

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    @staticmethod
    def _valid_output(action: str) -> dict[str, Any]:
        return {
            "schemaVersion": 1,
            "role": "security",
            "status": "PASS",
            "summary": "security audit passed",
            "artifacts": ["docs/SECURITY.md"],
            "checklistItems": [{"id": "SEC-1", "checked": True, "text": "auth verified"}],
            "signoffAction": action,
            "headSha": SHA1,
            "needsOwner": False,
            "ownerReason": None,
        }

    def test_doctor_schema_and_projects_config_security_globs(self) -> None:
        self.assertIn("security", STATIC_ROLES)
        doc = run_doctor(repo_root=REPO_ROOT, offline=True)
        self.assertTrue(doc["data"]["ok"])
        self.assertEqual(doc["data"]["checks"]["roles"]["status"], "PASS")

        disk_schema = json.loads((REPO_ROOT / "schemas" / "role_result.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(disk_schema, ROLE_RESULT_JSON_SCHEMA)

        cfg = self.root / "projects.yaml"
        cfg.write_text(
            "schemaVersion: 1\nprojects:\n"
            "  - project_id: dflt\n    tg_chat_id: -1001\n    repo: a/b\n"
            f"    local_path: {self.repo_dir}\n    worktree_root: {self.root / 'wt'}\n"
            "  - project_id: custom\n    tg_chat_id: -1002\n    repo: a/c\n"
            f"    local_path: {self.repo_dir}\n    worktree_root: {self.root / 'wt'}\n"
            '    security_globs: ["infra/**/*.tf"]\n',
            encoding="utf-8",
        )
        loaded = load_projects_config(cfg)
        self.assertEqual(loaded["dflt"].security_globs, DEFAULT_SECURITY_GLOBS)
        self.assertEqual(loaded["custom"].security_globs, ("infra/**/*.tf",))

    async def test_execute_security_signoff_changed_files_and_invalidation(self) -> None:
        t_ok = self.store.create_task(
            project_id="pilot",
            issue_id=7,
            from_role="owner",
            to_role="security",
            mode="tg_mention",
            payload={},
        )
        res_ok = await self.dispatcher.execute_task(
            self.proj,
            t_ok,
            "security",
            7,
            "audit auth changes",
            mode="accept-edits",
            generation=1,
            deploy_sha=SHA1,
            issue_labels=frozenset({"needs:security", "stage:in-staging"}),
            changed_files=["docs/SECURITY.md"],
        )
        self.assertTrue(res_ok["ok"])
        self.assertEqual(self.agy.last_mode, "plan")
        sigs = self.store.get_signoffs("pilot", 7)
        self.assertIn("security", sigs)
        self.assertEqual(sigs["security"].status, SignoffStatus.PASS)
        self.assertEqual(sigs["security"].deploy_sha, SHA1)

        outbox_before = self.store.fetch_due_outbox()
        self.assertTrue(
            any(
                ev["action"] == "add_label" and ev["payload"].get("labels") == ["signoff:security"]
                for ev in outbox_before
            )
        )

        # Forbidden business-code edit must be rejected by real roles/security/check.py
        t_bad = self.store.create_task(
            project_id="pilot",
            issue_id=8,
            from_role="owner",
            to_role="security",
            mode="tg_mention",
            payload={},
        )
        res_bad = await self.dispatcher.execute_task(
            self.proj,
            t_bad,
            "security",
            8,
            "audit auth changes",
            generation=1,
            deploy_sha=SHA1,
            changed_files=["src/role_hub/core/models.py"],
        )
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["error_code"], ErrorCode.ERR_CONTRACT_INVALID.value)
        self.assertNotIn("security", self.store.get_signoffs("pilot", 8))

        # Non-security file does not invalidate signoff:security
        with patch("role_hub.orchestrator.dispatcher.get_changed_files", return_value=["README.md"]):
            inv_none = self.dispatcher.sync_signoff_invalidation(self.proj, 7, SHA1, SHA2)
        self.assertEqual(inv_none, [])
        self.assertEqual(self.store.get_signoffs("pilot", 7)["security"].status, SignoffStatus.PASS)

        # Security-glob file marks signoff:security STALE and enqueues remove_label
        with patch(
            "role_hub.orchestrator.dispatcher.get_changed_files",
            return_value=["src/app/auth_guard.py"],
        ):
            inv_sec = self.dispatcher.sync_signoff_invalidation(self.proj, 7, SHA1, SHA2)
        self.assertEqual(inv_sec, ["security"])
        self.assertEqual(self.store.get_signoffs("pilot", 7)["security"].status, SignoffStatus.STALE)
        flushed = await self.dispatcher.flush_outbox_once()
        self.assertGreaterEqual(flushed["sent"], 1)
        self.assertTrue(any("--remove-label" in argv and "signoff:security" in argv for argv in self.gh_calls))

    async def test_override_close_approve_deploy_card_and_patrol(self) -> None:
        self.store.save_circuit("pilot", 7, "security:developer", 2, True, "sec blocked")
        approve = await self.dispatcher.handle_tg_update(
            {
                "update_id": 1,
                "message": {"message_id": 1, "chat": {"id": -1001}, "from": {"id": 1}, "text": "/approve #7"},
            }
        )
        self.assertTrue(approve["ok"])
        self.assertFalse(self.store.get_circuit("pilot", 7, "security:developer")["is_open"])

        ov = await self.dispatcher.handle_tg_update(
            {
                "update_id": 2,
                "message": {
                    "message_id": 2,
                    "chat": {"id": -1001},
                    "from": {"id": 1},
                    "text": "/override-close #7 urgent P0 patch",
                },
            }
        )
        self.assertTrue(ov["ok"])
        self.assertIn("needs:security", ov["data"]["followupLabels"])
        create_events = [ev for ev in self.store.fetch_due_outbox() if ev["action"] == "create_issue"]
        self.assertEqual(len(create_events), 1)
        self.assertIn("needs:security", create_events[0]["payload"]["body"])

        card_sec = format_deploy_card(SHA1[:7], [1], [7], ["needs:qa", "needs:security", "ui-change"])
        self.assertIn("@designer @security @qa", card_sec)
        card_plain = format_deploy_card(SHA1[:7], [1], [7], ["needs:qa"])
        self.assertNotIn("@security", card_plain)

        patrol_text = format_daily_patrol_card(
            design_pending=[],
            security_pending=[21],
            qa_pending=[21, 22],
            changes_requested=[],
            owner_pending=[],
        )
        self.assertIn("待安全审计：#21", patrol_text)

        sched = RoleHubScheduler(self.dispatcher, self.regression)
        self.assertTrue(await sched.tick_daily_patrol(self.proj, today_str="2026-12-21"))
        await self.dispatcher.flush_outbox_once()
        patrol_msgs = [m for m in self.tg_sent if "每日工单巡检" in m]
        self.assertEqual(len(patrol_msgs), 1)
        self.assertIn("待安全审计：#21", patrol_msgs[0])
        self.assertNotIn("待安全审计：#21, #22", patrol_msgs[0])

    def test_default_security_globs_match_directory_paths(self) -> None:
        example_cfg = load_projects_config(REPO_ROOT / "templates" / "projects.example.yaml")
        self.assertEqual(example_cfg["pilot-app"].security_globs, DEFAULT_SECURITY_GLOBS)

        for path in (
            "src/auth/login.py",
            "auth/session.py",
            "src/security/guard.py",
            "src/secrets/vault.py",
            "src/app/auth_guard.py",
            "CONSTRAINTS.md",
            ".github/workflows/ci.yml",
        ):
            self.assertEqual(match_glob_patterns([path], DEFAULT_SECURITY_GLOBS), [path], path)

        for path in ("README.md", "src/core/models.py"):
            self.assertEqual(match_glob_patterns([path], DEFAULT_SECURITY_GLOBS), [], path)

        task_id = self.store.create_task(
            project_id="pilot",
            issue_id=9,
            from_role="owner",
            to_role="security",
            mode="tg_mention",
            payload={},
        )
        self.store.upsert_signoff(
            SignoffRecord(
                project_id="pilot",
                issue_id=9,
                role_id="security",
                task_id=task_id,
                deploy_sha=SHA1,
                status=SignoffStatus.PASS,
                generation=1,
            )
        )
        with patch(
            "role_hub.orchestrator.dispatcher.get_changed_files",
            return_value=["src/auth/login.py"],
        ):
            invalidated = self.dispatcher.sync_signoff_invalidation(self.proj, 9, SHA1, SHA2)
        self.assertEqual(invalidated, ["security"])
        self.assertEqual(self.store.get_signoffs("pilot", 9)["security"].status, SignoffStatus.STALE)
