"""Offline regression tests for Stage B live wiring (doctor, commands, signoff invalidation)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from role_hub.adapters.agy_runner import AgyRunner
from role_hub.adapters.git_worktree import create_worktree
from role_hub.adapters.github import GitHubAdapter
from role_hub.adapters.store import RoleHubStore
from role_hub.adapters.telegram import TelegramAdapter
from role_hub.cli.doctor import run_doctor
from role_hub.core.models import CloseReason, ErrorCode, SignoffRecord, SignoffStatus
from role_hub.orchestrator.dispatcher import ProjectConfig, RoleHubDispatcher
from role_hub.orchestrator.regression import RegressionCoordinator

SHA1 = "a" * 40
SHA2 = "b" * 40


class _FakeTelegram:
    def __init__(self, can_read: bool = True) -> None:
        self.can_read = can_read

    def get_me(self) -> dict[str, object]:
        return {"username": "pilot_bot", "can_read_all_group_messages": self.can_read}


class _FakeGhDoctor:
    def check_auth(self) -> dict[str, object]:
        return {"ok": True, "summary": "logged in"}


class _FakeAgyDoctor(AgyRunner):
    def check_health(self, *, timeout_sec: float = 15.0) -> dict[str, object]:
        return {"ok": True, "error_code": None, "detail": "ok"}


class TestStageBWiring(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo_dir = self.root / "repo"
        self.repo_dir.mkdir()
        self.wt_root = self.root / "wt"
        self.wt_root.mkdir()
        self.store = RoleHubStore(self.root / "state.db")
        self.gh_calls: list[list[str]] = []
        self.issue_labels: dict[int, list[str]] = {
            3: ["type:bug", "needs:qa", "ui-change", "stage:in-staging"],
            4: ["type:bug", "needs:qa", "ui-change", "stage:in-staging", "priority:p0"],
        }

        def fake_gh(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            self.gh_calls.append(argv)
            if len(argv) >= 4 and argv[1] == "issue" and argv[2] == "view":
                iid = int(argv[3])
                labels = [{"name": lbl} for lbl in self.issue_labels.get(iid, [])]
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps({"number": iid, "state": "OPEN", "labels": labels}),
                    stderr="",
                )
            return subprocess.CompletedProcess(argv, 0, stdout="https://github.com/test/repo/issues/99\n", stderr="")

        def fake_post(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            return {"ok": True, "result": {"message_id": 1}}

        self.proj = ProjectConfig(
            project_id="pilot",
            tg_chat_id=-1001,
            repo="haigeerlab/pilot",
            local_path=str(self.repo_dir),
            worktree_root=str(self.wt_root),
            ui_globs=("styles/**/*", "src/**/*"),
            arch_globs=("package.json",),
            owner_tg_ids=frozenset({1}),
        )
        self.regression = RegressionCoordinator(self.store, debounce_sec=0.01)
        self.dispatcher = RoleHubDispatcher(
            store=self.store,
            projects={"pilot": self.proj},
            telegram=TelegramAdapter("fake-tok", http_post=fake_post),
            github=GitHubAdapter(runner=fake_gh),
            agy_runner=_FakeAgyDoctor(),
            roles_dir=self.root / "roles",
            sandbox_root=self.root / "sandbox",
            schema_path=self.root / "schema.json",
            regression=self.regression,
        )

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_doctor_online_injected(self) -> None:
        subprocess.run(["git", "-C", str(self.repo_dir), "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "remote", "add", "origin", "https://github.com/a/b.git"],
            check=True,
            capture_output=True,
        )
        repo = self.root / "role-hub-repo"
        repo.mkdir()
        (repo / "CONSTRAINTS.md").write_text("# rules\n", encoding="utf-8")
        roles_dir = repo / "roles"
        for role in ("product", "designer", "architect", "dev-hotfix", "qa", "security"):
            rdir = roles_dir / role
            rdir.mkdir(parents=True)
            (rdir / "persona.md").write_text("p\n", encoding="utf-8")
            (rdir / "contract.yaml").write_text("schemaVersion: 1\n", encoding="utf-8")
            (rdir / "tools.yaml").write_text("schemaVersion: 1\n", encoding="utf-8")
            (rdir / "check.py").write_text("# check\n", encoding="utf-8")

        state = self.root / "state"
        state.mkdir()
        tok = state / "tg.token"
        tok.write_text("dummy-secret-token\n", encoding="utf-8")
        os.chmod(tok, 0o600)
        cfg = state / "projects.yaml"
        cfg.write_text(
            "schemaVersion: 1\nprojects:\n"
            "  - project_id: p\n    tg_chat_id: -1001\n    repo: a/b\n"
            f"    local_path: {self.repo_dir}\n    worktree_root: {self.wt_root}\n",
            encoding="utf-8",
        )

        res = run_doctor(
            repo_root=repo,
            offline=False,
            state_dir=state,
            telegram_factory=lambda _t: _FakeTelegram(True),
            github_adapter=_FakeGhDoctor(),
            agy_runner=_FakeAgyDoctor(),
        )
        self.assertTrue(res["data"]["ok"])
        self.assertEqual(res["data"]["checks"]["telegram"]["status"], "PASS")
        self.assertNotIn("dummy-secret-token", json.dumps(res))

        bad_tg = run_doctor(
            repo_root=repo,
            offline=False,
            state_dir=state,
            telegram_factory=lambda _t: _FakeTelegram(False),
            github_adapter=_FakeGhDoctor(),
            agy_runner=_FakeAgyDoctor(),
        )
        self.assertFalse(bad_tg["data"]["ok"])
        self.assertEqual(bad_tg["data"]["checks"]["telegram"]["status"], "FAIL")

    async def test_deployed_and_override_close_commands(self) -> None:
        bad_dep = await self.dispatcher.handle_tg_update(
            {
                "update_id": 1,
                "message": {"message_id": 1, "chat": {"id": -1001}, "from": {"id": 1}, "text": "/deployed #1 notasha"},
            }
        )
        self.assertFalse(bad_dep["ok"])
        self.assertEqual(bad_dep["error"]["code"], ErrorCode.ERR_CONTRACT_INVALID.value)

        ok_dep = await self.dispatcher.handle_tg_update(
            {
                "update_id": 2,
                "message": {"message_id": 2, "chat": {"id": -1001}, "from": {"id": 1}, "text": f"/deployed #1 {SHA1}"},
            }
        )
        self.assertTrue(ok_dep["ok"])
        self.assertEqual(ok_dep["data"]["issue_ids"], [1])

        denied_ov = await self.dispatcher.handle_tg_update(
            {
                "update_id": 3,
                "message": {
                    "message_id": 3,
                    "chat": {"id": -1001},
                    "from": {"id": 1},
                    "text": "/override-close #3 urgent",
                },
            }
        )
        self.assertFalse(denied_ov["ok"])
        self.assertEqual(denied_ov["error"]["code"], ErrorCode.ERR_CONTRACT_INVALID.value)

        ok_ov = await self.dispatcher.handle_tg_update(
            {
                "update_id": 4,
                "message": {
                    "message_id": 4,
                    "chat": {"id": -1001},
                    "from": {"id": 1},
                    "text": "/override-close #4 P0 urgent hotfix",
                },
            }
        )
        self.assertTrue(ok_ov["ok"])
        self.assertTrue(self.store.has_issue_closure("pilot", 4))
        self.assertIn("type:followup", ok_ov["data"]["followupLabels"])
        self.assertIn("ui-change", ok_ov["data"]["followupLabels"])
        flushed = await self.dispatcher.flush_outbox_once()
        self.assertGreaterEqual(flushed["sent"], 3)
        self.assertTrue(any(argv[1:3] == ["issue", "create"] for argv in self.gh_calls))

    async def test_cancel_cleans_registered_worktree_and_signoff_invalidation(self) -> None:
        subprocess.run(["git", "-C", str(self.repo_dir), "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "config", "user.email", "test@example.invalid"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(self.repo_dir), "config", "user.name", "Tester"],
            check=True,
            capture_output=True,
        )
        (self.repo_dir / "README.md").write_text("init\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo_dir), "add", "."], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo_dir), "commit", "-m", "init"], check=True, capture_output=True)

        wt = create_worktree(self.repo_dir, self.wt_root, "wt-cancel-5")
        self.store.register_worktree("pilot", 5, "dev-hotfix", str(wt), "wt-cancel-5")
        res = await self.dispatcher.handle_tg_update(
            {
                "update_id": 10,
                "message": {"message_id": 10, "chat": {"id": -1001}, "from": {"id": 1}, "text": "/cancel #5"},
            }
        )
        self.assertTrue(res["ok"])
        self.assertFalse(wt.exists())
        self.assertFalse(self.store.is_worktree_registered("pilot", str(wt)))
        self.assertEqual(self.store.has_issue_closure("pilot", 5), True)

        self.store.upsert_signoff(
            SignoffRecord("pilot", 2, "designer", "tsk_1", SHA1, SignoffStatus.PASS, generation=1)
        )
        with patch(
            "role_hub.orchestrator.dispatcher.get_changed_files",
            return_value=["styles/app.css"],
        ):
            inv = self.dispatcher.sync_signoff_invalidation(self.proj, 2, SHA1, SHA2)
        self.assertEqual(inv, ["designer"])
        self.assertEqual(self.store.get_signoffs("pilot", 2)["designer"].status, SignoffStatus.STALE)
        flushed = await self.dispatcher.flush_outbox_once()
        self.assertGreaterEqual(flushed["sent"], 2)
        self.assertTrue(any("--remove-label" in argv and "signoff:design" in argv for argv in self.gh_calls))
        _ = CloseReason.CANCELLED

    def test_github_check_auth_uses_active_hostname(self) -> None:
        seen: list[list[str]] = []

        def fake_gh(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="Logged in\n", stderr="")

        gh = GitHubAdapter(runner=fake_gh)
        res = gh.check_auth()
        self.assertTrue(res["ok"])
        self.assertEqual(seen[0], ["gh", "auth", "status", "--active", "--hostname", "github.com"])

    async def test_poison_pill_unbound_advance_cursor_and_failed_terminal_replay(self) -> None:
        poison = await self.dispatcher.handle_tg_update(
            {
                "update_id": 9001,
                "message": {"message_id": 1, "chat": {"id": -1001}, "forum_topic_created": {"name": "New"}},
            }
        )
        self.assertFalse(poison["ok"])
        self.assertEqual(self.store.get_tg_cursor("main-bot"), 9001)

        unbound = await self.dispatcher.handle_tg_update(
            {
                "update_id": 9002,
                "message": {"message_id": 2, "chat": {"id": -9999}, "from": {"id": 1}, "text": "hello"},
            }
        )
        self.assertEqual(unbound["data"]["action"], "ignore")
        self.assertEqual(self.store.get_tg_cursor("main-bot"), 9002)

        from role_hub.core.models import IdemState
        from role_hub.core.parsers import compute_request_hash

        idem_key = "tg:-1001:55"
        req_hash = compute_request_hash({"chat_id": -1001, "message_id": 55, "text": "/status"})
        self.store.claim_idempotency_key(idem_key, req_hash)
        self.store.complete_idempotency_key(idem_key, IdemState.FAILED_TERMINAL, response=None)
        replay = await self.dispatcher.handle_tg_update(
            {
                "update_id": 9003,
                "message": {"message_id": 55, "chat": {"id": -1001}, "from": {"id": 1}, "text": "/status"},
            }
        )
        self.assertFalse(replay["ok"])
        self.assertEqual(replay["error"]["code"], ErrorCode.ERR_CONTRACT_INVALID.value)

    def test_doctor_accepts_optional_doctor_subcommand(self) -> None:
        import io
        from contextlib import redirect_stdout

        from role_hub.cli import doctor

        repo = self.root / "doc-repo"
        repo.mkdir()
        (repo / "CONSTRAINTS.md").write_text("# rules\n", encoding="utf-8")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = doctor.main(["doctor", "--offline", "--repo", str(repo), "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["data"]["ok"])

    def test_bridge_wait_timeout_and_truncated_response_redaction(self) -> None:
        import io
        from contextlib import redirect_stdout

        from role_hub.cli import bridge
        from role_hub.core.models import ok_envelope

        tok_file = self.root / "bridge.token"
        tok_file.write_text("tok-secret", encoding="utf-8")
        buf = io.StringIO()
        with patch("role_hub.cli.bridge.send_ipc_request") as mock_send, redirect_stdout(buf):
            mock_send.return_value = ok_envelope({"taskId": "tsk_1", "status": "PASS"}).to_dict()
            rc = bridge.main(
                ["--token-file", str(tok_file), "wait", "--task-id", "tsk_1", "--timeout", "180"]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(mock_send.call_args.kwargs["timeout"], 185.0)

        err_buf = io.StringIO()
        with (
            patch(
                "role_hub.cli.bridge.send_ipc_request",
                side_effect=json.JSONDecodeError("bad tok-secret", "", 0),
            ),
            redirect_stdout(err_buf),
        ):
            rc2 = bridge.main(["--token-file", str(tok_file), "status", "--project", "pilot"])
        self.assertEqual(rc2, 1)
        out = err_buf.getvalue()
        self.assertNotIn("tok-secret", out)
        self.assertEqual(json.loads(out)["error"]["code"], ErrorCode.ERR_AGY_OFFLINE.value)

    async def test_failed_terminal_replay_blocks_guard3_and_bridge_send(self) -> None:
        from role_hub.core.models import IdemState
        from role_hub.core.parsers import compute_request_hash

        # Guard 3: @qa mention
        tg_key = "tg:-1001:88"
        tg_hash = compute_request_hash({"chat_id": -1001, "message_id": 88, "text": "@qa check"})
        self.store.claim_idempotency_key(tg_key, tg_hash)
        self.store.complete_idempotency_key(tg_key, IdemState.FAILED_TERMINAL, response=None)
        res_tg = await self.dispatcher.handle_tg_update(
            {
                "update_id": 9010,
                "message": {"message_id": 88, "chat": {"id": -1001}, "from": {"id": 1}, "text": "@qa check"},
            }
        )
        self.assertFalse(res_tg["ok"])
        self.assertEqual(res_tg["error"]["code"], ErrorCode.ERR_CONTRACT_INVALID.value)
        self.assertEqual(self.store.count_active_tasks(), 0)

        # Bridge send
        br_key = "bridge:pilot:1:k88"
        br_hash = compute_request_hash(
            {
                "project": "pilot",
                "issue": 1,
                "to": "qa",
                "mode": "async_fire",
                "message": "check",
                "artifacts": [],
            }
        )
        self.store.claim_idempotency_key(br_key, br_hash)
        self.store.complete_idempotency_key(br_key, IdemState.FAILED_TERMINAL, response=None)
        res_br = await self.dispatcher.handle_bridge_request(
            {
                "action": "send",
                "project": "pilot",
                "issue": 1,
                "to": "qa",
                "mode": "async_fire",
                "message": "check",
                "artifacts": [],
                "idempotencyKey": br_key,
            }
        )
        self.assertFalse(res_br["ok"])
        self.assertEqual(res_br["error"]["code"], ErrorCode.ERR_CONTRACT_INVALID.value)
        self.assertEqual(self.store.count_active_tasks(), 0)
