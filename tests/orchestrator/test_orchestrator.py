"""L3 orchestrator simulation tests: concurrency, debounce, outbox, dual-lane, IPC wait, health."""

from __future__ import annotations

import asyncio
import subprocess
import tempfile
import unittest
from pathlib import Path

from role_hub.adapters.agy_runner import AgyRunner
from role_hub.adapters.github import GitHubAdapter
from role_hub.adapters.store import RoleHubStore
from role_hub.adapters.telegram import TelegramAdapter
from role_hub.core.models import CloseReason, ErrorCode, ResultStatus, SignoffRecord, SignoffStatus
from role_hub.orchestrator.dispatcher import ProjectConfig, RoleHubDispatcher
from role_hub.orchestrator.regression import RegressionCoordinator
from role_hub.orchestrator.scheduler import RoleHubScheduler

SHA1 = "1" * 40
SHA2 = "2" * 40


class _FakeAgy(AgyRunner):
    def __init__(self, *, delay: float = 0.01, fail_code: str | None = None) -> None:
        super().__init__(agy_bin="agy")
        self.delay = delay
        self.fail_code = fail_code
        self.calls = 0
        self.max_inflight = 0
        self._inflight = 0

    async def acheck_health(self, *, timeout_sec: float = 15.0) -> dict[str, object]:
        if self.fail_code:
            return {"ok": False, "error_code": self.fail_code, "detail": "offline"}
        return {"ok": True, "error_code": None, "detail": "ok"}

    async def arun_role(self, *args: object, **kwargs: object) -> dict[str, object]:
        self.calls += 1
        self._inflight += 1
        self.max_inflight = max(self.max_inflight, self._inflight)
        try:
            await asyncio.sleep(self.delay)
            if self.fail_code:
                return {"ok": False, "error_code": self.fail_code, "message": "failed"}
            return {
                "ok": True,
                "error_code": None,
                "structured_output": {
                    "schemaVersion": 1,
                    "role": "designer",
                    "status": "PASS",
                    "summary": "checked",
                    "artifacts": ["docs/reqs/1/03-design.md"],
                    "checklistItems": [],
                    "signoffAction": "NONE",
                    "headSha": SHA1,
                    "needsOwner": False,
                    "ownerReason": None,
                },
                "conversation_id": "conv-fake",
                "usage": {"total_tokens": 5},
            }
        finally:
            self._inflight -= 1


class TestOrchestrator(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = RoleHubStore(self.root / "state.db")
        self.tg_sent: list[str] = []
        self.gh_calls: list[list[str]] = []

        def fake_post(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            self.tg_sent.append(str(payload.get("text", "")))
            return {"ok": True, "result": {"message_id": len(self.tg_sent)}}

        def fake_gh(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            self.gh_calls.append(argv)
            if "list" in argv and "issue" in argv:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=(
                        '[{"number": 10, "labels": ['
                        '{"name": "stage:in-staging"}, {"name": "ui-change"}, {"name": "needs:qa"}]}]'
                    ),
                    stderr="",
                )
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

        self.proj = ProjectConfig(
            project_id="pilot-app",
            tg_chat_id=-1001,
            repo="haigeerlab/pilot-app",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt"),
            owner_tg_ids=frozenset({1}),
            collaborator_tg_ids=frozenset({2}),
            feature_topic_ids=frozenset({50}),
        )
        self.agy = _FakeAgy()
        self.dispatcher = RoleHubDispatcher(
            store=self.store,
            projects={"pilot-app": self.proj},
            telegram=TelegramAdapter("mock-fake-token", http_post=fake_post),
            github=GitHubAdapter(runner=fake_gh),
            agy_runner=self.agy,
            roles_dir=self.root / "roles",
            sandbox_root=self.root / "sandbox",
            schema_path=self.root / "schema.json",
            max_concurrency=2,
            memos_root=self.root / "memos",
        )

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    async def test_pause_resume_and_unauthorized_closure_reopen(self) -> None:
        r_pause = await self.dispatcher.handle_tg_update(
            {"update_id": 1, "message": {"message_id": 1, "chat": {"id": -1001}, "from": {"id": 1}, "text": "/pause"}}
        )
        self.assertTrue(r_pause["ok"])
        self.assertTrue(self.dispatcher.paused)
        r_queued = await self.dispatcher.handle_tg_update(
            {
                "update_id": 2,
                "message": {"message_id": 2, "chat": {"id": -1001}, "from": {"id": 1}, "text": "@designer hi"},
            }
        )
        self.assertEqual(r_queued["data"]["action"], "queued_paused")
        self.assertEqual(self.agy.calls, 0)
        await self.dispatcher.handle_tg_update(
            {"update_id": 3, "message": {"message_id": 3, "chat": {"id": -1001}, "from": {"id": 1}, "text": "/resume"}}
        )
        self.assertFalse(self.dispatcher.paused)

        # Unauthorized closure reopened; authorized closure stays closed
        self.assertTrue(await self.dispatcher.audit_and_reopen_unauthorized_closure(self.proj, 99))
        self.assertTrue(any("reopen" in c for c in self.gh_calls))
        self.store.record_issue_closure("pilot-app", 100, CloseReason.QA_PASS)
        self.assertFalse(await self.dispatcher.audit_and_reopen_unauthorized_closure(self.proj, 100))

    async def test_dual_lane_conflict_and_bridge_wait_timeout(self) -> None:
        defer = self.dispatcher.check_hotfix_conflict(
            self.proj, 12, ["a.py"], is_p0=False, dirty_files_override=["a.py", "b.py"]
        )
        self.assertEqual(defer["decision"], "defer_memo")
        self.assertTrue(Path(defer["memo_path"]).exists())
        p0 = self.dispatcher.check_hotfix_conflict(self.proj, 13, ["a.py"], is_p0=True, dirty_files_override=["a.py"])
        self.assertEqual(p0["decision"], "proceed_with_rebase_notice")

        # Slow agy task: bridge WAIT_TIMEOUT must NOT cancel background execution
        self.agy.delay = 1.25
        send_res = await self.dispatcher.handle_bridge_request(
            {
                "schemaVersion": 1,
                "action": "send",
                "project": "pilot-app",
                "issue": 12,
                "to": "designer",
                "mode": "sync_wait",
                "message": "check pad",
                "artifacts": [],
                "idempotencyKey": "bridge:pilot-app:12:slow",
            }
        )
        tid = send_res["data"]["taskId"]
        wait_res = await self.dispatcher.handle_bridge_request(
            {"schemaVersion": 1, "action": "wait", "taskId": tid, "timeout": 1}
        )
        self.assertFalse(wait_res["ok"])
        self.assertEqual(wait_res["error"]["code"], ErrorCode.ERR_TIMEOUT.value)
        self.assertEqual(wait_res["error"]["details"]["timeoutKind"], "WAIT_TIMEOUT")
        await asyncio.sleep(0.45)
        inbox = await self.dispatcher.handle_bridge_request(
            {"schemaVersion": 1, "action": "inbox", "project": "pilot-app", "unreadOnly": True}
        )
        self.assertEqual(len(inbox["data"]["items"]), 1)
        self.assertEqual(inbox["data"]["items"][0]["status"], "PASS")

    async def test_deploy_debounce_preemption_and_outbox_secondary_verify(self) -> None:
        started: list[tuple[str, int]] = []

        def on_start(proj: ProjectConfig, sha: str, gen: int, issues: list[int]) -> None:
            started.append((sha, gen))

        reg = RegressionCoordinator(self.store, debounce_sec=0.05, on_start_batch=on_start)
        b1 = await reg.register_deploy_event(self.proj, SHA1, [10, 11])
        b2 = await reg.register_deploy_event(self.proj, SHA2, [10, 11])
        await asyncio.sleep(0.12)
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0], (SHA2, b2["generation"]))

        # Old generation verdict rejected
        stale = reg.record_issue_verdict(self.proj, SHA1, b1["generation"], 10, ResultStatus.PASS)
        self.assertFalse(stale["accepted"])

        # Single issue PASS does not advance last_green_sha; both PASS advances
        v1 = reg.record_issue_verdict(self.proj, SHA2, b2["generation"], 10, ResultStatus.PASS)
        self.assertFalse(v1["advanced"])
        v2 = reg.record_issue_verdict(self.proj, SHA2, b2["generation"], 11, ResultStatus.PASS)
        self.assertTrue(v2["advanced"])

        # Outbox secondary verification skips invalidated signoff event
        self.store.upsert_signoff(
            SignoffRecord("pilot-app", 10, "designer", "t1", SHA2, SignoffStatus.STALE, b2["generation"])
        )
        self.store.enqueue_outbox(
            "github",
            "comment",
            {
                "project_id": "pilot-app",
                "repo": "haigeerlab/pilot-app",
                "issue_id": 10,
                "role_id": "designer",
                "generation": b2["generation"],
                "body": "stale marker",
            },
        )
        res = await self.dispatcher.flush_outbox_once()
        self.assertEqual(res["skipped"], 1)

    async def test_scheduler_health_alert_and_daily_patrol(self) -> None:
        self.agy.fail_code = ErrorCode.ERR_QUOTA_EXCEEDED.value
        reg = RegressionCoordinator(self.store, debounce_sec=0.01)
        sched = RoleHubScheduler(self.dispatcher, reg)
        health = await sched.tick_health_probe()
        self.assertFalse(health["ok"])
        self.assertTrue(await sched.tick_daily_patrol(self.proj, today_str="2026-12-21"))
        self.assertFalse(await sched.tick_daily_patrol(self.proj, today_str="2026-12-21"))
        await self.dispatcher.flush_outbox_once()
        self.assertTrue(any("ERR_QUOTA_EXCEEDED" in m for m in self.tg_sent))
        self.assertTrue(any("每日工单巡检" in m for m in self.tg_sent))
