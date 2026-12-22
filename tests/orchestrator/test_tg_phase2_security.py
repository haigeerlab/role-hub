"""Regression tests for Phase 2 redline review blocking findings."""

from __future__ import annotations

import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from role_hub.adapters.agy_runner import AgyRunner
from role_hub.adapters.github import GitHubAdapter
from role_hub.adapters.store import RoleHubStore
from role_hub.adapters.telegram import TelegramAdapter
from role_hub.core.models import ErrorCode
from role_hub.orchestrator.dispatcher import ProjectConfig, RoleHubDispatcher
from role_hub.orchestrator.regression import RegressionCoordinator


class _StubAgy(AgyRunner):
    def __init__(self) -> None:
        super().__init__(agy_bin="agy")
        self.calls = 0

    async def arun_role(self, *args: object, **kwargs: object) -> dict[str, object]:
        self.calls += 1
        return {
            "ok": True,
            "error_code": None,
            "structured_output": {
                "mode": "plan",
                "plan": {
                    "title": "跨仓安全回归",
                    "summary": "s",
                    "main_project": "repo-a",
                    "kind": "cross_repo",
                    "first_handoff_roles": ["developer"],
                    "acceptance_criteria": [],
                    "sub_tasks": [
                        {"key": "a", "project_id": "repo-a", "title": "A", "labels": [], "blocked_by_keys": []},
                        {"key": "b", "project_id": "repo-b", "title": "B", "labels": [], "blocked_by_keys": ["a"]},
                    ],
                },
            },
            "conversation_id": "c",
            "usage": {},
        }


class TestPhase2SecurityRegressions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "a").mkdir()
        (self.root / "b").mkdir()
        self.store = RoleHubStore(self.root / "state.db")
        self.tg_calls: list[tuple[str, dict[str, object]]] = []
        self.fail_topic_create_once = False
        self.fail_topic_close_once = False
        self.issue_seq = 10

        def fake_post(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            method = url.rsplit("/", 1)[-1]
            self.tg_calls.append((method, payload))
            if method == "createForumTopic":
                if self.fail_topic_create_once:
                    self.fail_topic_create_once = False
                    return {"ok": False, "description": "Too Many Requests"}
                return {"ok": True, "result": {"message_thread_id": 777}}
            if method == "closeForumTopic" and self.fail_topic_close_once:
                self.fail_topic_close_once = False
                return {"ok": False, "description": "temporary error"}
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": len(self.tg_calls)}}
            return {"ok": True, "result": True}

        def fake_gh(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            if argv[1:3] == ["issue", "create"]:
                self.issue_seq += 1
                repo = argv[argv.index("--repo") + 1]
                return subprocess.CompletedProcess(
                    argv, 0, stdout=f"https://github.com/{repo}/issues/{self.issue_seq}\n", stderr=""
                )
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

        # Owner 1 owns both A & B; Owner 2 owns only A
        self.proj_a = ProjectConfig(
            project_id="repo-a",
            tg_chat_id=-1005,
            repo="o/a",
            local_path=str(self.root / "a"),
            worktree_root=str(self.root / "wt-a"),
            owner_tg_ids=frozenset({1, 2}),
            default_thread_id=10,
            enable_intake_flow=True,
            enable_auto_topics=True,
        )
        self.proj_b = ProjectConfig(
            project_id="repo-b",
            tg_chat_id=-1005,
            repo="o/b",
            local_path=str(self.root / "b"),
            worktree_root=str(self.root / "wt-b"),
            owner_tg_ids=frozenset({1}),
            default_thread_id=20,
            enable_intake_flow=True,
            enable_auto_topics=True,
        )
        self.agy = _StubAgy()
        self.dispatcher = RoleHubDispatcher(
            store=self.store,
            projects={"repo-a": self.proj_a, "repo-b": self.proj_b},
            telegram=TelegramAdapter("tok", http_post=fake_post),
            github=GitHubAdapter(runner=fake_gh),
            agy_runner=self.agy,
            roles_dir=self.root / "roles",
            sandbox_root=self.root / "sbx",
            schema_path=self.root / "schema.json",
            regression=RegressionCoordinator(self.store),
        )
        self.dispatcher.intake.debounce_sec = 0.0

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    async def test_cross_owner_confirm_and_cancel_denied(self) -> None:
        plan = {
            "title": "跨仓任务",
            "summary": "s",
            "main_project": "repo-a",
            "kind": "cross_repo",
            "first_handoff_roles": ["developer"],
            "acceptance_criteria": [],
            "sub_tasks": [
                {"key": "a", "project_id": "repo-a", "title": "A", "labels": [], "blocked_by_keys": []},
                {"key": "b", "project_id": "repo-b", "title": "B", "labels": [], "blocked_by_keys": ["a"]},
            ],
            "ordered_sub_keys": ["a", "b"],
        }
        self.store.upsert_intake_draft("r1", -1005, 10, 1, "repo-a", 1, "x", status="PREVIEW", plan=plan)
        c_aid = self.store.create_callback_action(-1005, "repo-a", "intake_confirm", {"req_key": "r1"})
        # Owner 2 owns repo-a but NOT repo-b -> MUST be denied
        denied = await self.dispatcher.handle_tg_update(
            {
                "update_id": 1,
                "callback_query": {
                    "id": "cb1",
                    "from": {"id": 2},
                    "data": f"act:{c_aid}",
                    "message": {"message_id": 1, "chat": {"id": -1005}, "message_thread_id": 10},
                },
            }
        )
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error"]["code"], ErrorCode.ERR_AUTH_DENIED.value)
        d1 = self.store.get_intake_draft("r1")
        assert d1 is not None
        self.assertEqual(d1["status"], "PREVIEW")

        x_aid = self.store.create_callback_action(-1005, "repo-a", "intake_cancel", {"req_key": "r1"})
        denied_cancel = await self.dispatcher.handle_tg_update(
            {
                "update_id": 2,
                "callback_query": {
                    "id": "cb2",
                    "from": {"id": 2},
                    "data": f"act:{x_aid}",
                    "message": {"message_id": 1, "chat": {"id": -1005}, "message_thread_id": 10},
                },
            }
        )
        self.assertEqual(denied_cancel["error"]["code"], ErrorCode.ERR_AUTH_DENIED.value)

    async def test_topic_create_failure_enters_partial_and_recovers(self) -> None:
        plan = {
            "title": "开楼失败恢复",
            "summary": "s",
            "main_project": "repo-a",
            "kind": "cross_repo",
            "first_handoff_roles": ["developer"],
            "acceptance_criteria": [],
            "sub_tasks": [
                {"key": "a", "project_id": "repo-a", "title": "A", "labels": [], "blocked_by_keys": []},
                {"key": "b", "project_id": "repo-b", "title": "B", "labels": [], "blocked_by_keys": ["a"]},
            ],
            "ordered_sub_keys": ["a", "b"],
        }
        self.store.upsert_intake_draft("r2", -1005, 10, 1, "repo-a", 1, "x", status="PREVIEW", plan=plan)
        self.fail_topic_create_once = True
        r1 = await self.dispatcher.intake.confirm_and_create_issues(
            "r2", chat_id=-1005, msg_id=2, callback_id="c1", from_id=1
        )
        self.assertFalse(r1["ok"])
        d2 = self.store.get_intake_draft("r2")
        assert d2 is not None
        self.assertEqual(d2["status"], "PARTIAL")
        # Retry succeeds without recreating any issues
        r2 = await self.dispatcher.intake.confirm_and_create_issues(
            "r2", chat_id=-1005, msg_id=2, callback_id="c2", from_id=1
        )
        self.assertTrue(r2["ok"])
        self.assertEqual(self.issue_seq, 13)  # exactly 3 issues created (11,12,13)
        self.assertEqual(r2["data"]["topicThreadId"], 777)

        # Cancelled draft MUST be rejected
        self.store.upsert_intake_draft("r3", -1005, 10, 1, "repo-a", 1, "x", status="CANCELLED", plan=plan)
        r3 = await self.dispatcher.intake.confirm_and_create_issues(
            "r3", chat_id=-1005, msg_id=3, callback_id="c3", from_id=1
        )
        self.assertFalse(r3["ok"])

    async def test_topic_close_half_failure_never_exceeds_two_renames(self) -> None:
        self.store.upsert_issue_topic("repo-a", 11, -1005, 777, "🧩 repo-a#11 demo", is_cross_repo=True, rename_count=1)
        self.fail_topic_close_once = True
        first = await self.dispatcher.intake.close_issue_topic_if_any("repo-a", 11)
        self.assertFalse(first)
        row = self.store.get_issue_topic("repo-a", 11)
        assert row is not None
        self.assertEqual(row["rename_count"], 2)
        second = await self.dispatcher.intake.close_issue_topic_if_any("repo-a", 11)
        self.assertTrue(second)
        # Renamed ONLY ONCE during close lifecycle (total rename_count=2)
        self.assertEqual(sum(1 for m, _ in self.tg_calls if m == "editForumTopic"), 1)
        self.assertEqual(sum(1 for m, _ in self.tg_calls if m == "closeForumTopic"), 2)

    async def test_bound_topic_and_voice_replay_dedup(self) -> None:
        upd = {
            "update_id": 100,
            "message": {
                "message_id": 100,
                "chat": {"id": -1005},
                "from": {"id": 1},
                "message_thread_id": 10,
                "text": "@产品 做个需求",
            },
        }
        await self.dispatcher.handle_tg_update(upd)
        replay = await self.dispatcher.handle_tg_update(upd)
        self.assertEqual(replay["data"]["action"], "intake_queued")
        # Wait for the single background task to finish
        for t in list(self.dispatcher._background_tasks):
            await t
        self.assertEqual(self.agy.calls, 1)

        vupd = {
            "update_id": 101,
            "message": {
                "message_id": 101,
                "chat": {"id": -1005},
                "from": {"id": 1},
                "message_thread_id": 10,
                "caption": "@产品",
                "voice": {"file_id": "v1"},
            },
        }
        await self.dispatcher.handle_tg_update(vupd)
        await self.dispatcher.handle_tg_update(vupd)
        await self.dispatcher.flush_outbox_once()
        voice_replies = [p for m, p in self.tg_calls if m == "sendMessage" and "语音转文字" in str(p.get("text", ""))]
        self.assertEqual(len(voice_replies), 1)

    def test_agy_pre_popen_cancel_skips_spawn(self) -> None:
        ev = threading.Event()
        ev.set()
        with (
            tempfile.TemporaryDirectory() as td,
            patch("role_hub.adapters.agy_runner.subprocess.Popen") as mock_popen,
        ):
            res = AgyRunner(agy_bin="agy").run_role("hi", "s.json", cwd=td, empty_gh_config_dir=td, cancel_event=ev)
            self.assertTrue(res.get("cancelled"))
            mock_popen.assert_not_called()

    async def test_answer_mode_skips_issue_creation_and_schema_resolver(self) -> None:
        from role_hub.orchestrator.intake_issues import resolve_intake_schema_path

        with tempfile.TemporaryDirectory() as sd:
            role_schema = Path(sd) / "role_result.schema.json"
            role_schema.write_text("{}", encoding="utf-8")
            self.assertEqual(resolve_intake_schema_path(role_schema), role_schema)
            intake_schema = Path(sd) / "intake_analysis.schema.json"
            intake_schema.write_text("{}", encoding="utf-8")
            self.assertEqual(resolve_intake_schema_path(role_schema), intake_schema)

        class _AnswerAgy(AgyRunner):
            def __init__(self) -> None:
                super().__init__(agy_bin="agy")

            async def arun_role(self, *args: object, **kwargs: object) -> dict[str, object]:
                return {
                    "ok": True,
                    "error_code": None,
                    "structured_output": {
                        "mode": "answer",
                        "title": "版本汇总",
                        "answer": "role-hub: main\narch-harness: v0.4.0",
                    },
                    "conversation_id": "c-ans",
                    "usage": {},
                }

        self.dispatcher.agy_runner = _AnswerAgy()
        res = await self.dispatcher.handle_tg_update(
            {
                "update_id": 200,
                "message": {
                    "message_id": 200,
                    "chat": {"id": -1005},
                    "from": {"id": 1},
                    "message_thread_id": 10,
                    "text": "@产品 统计各仓库最新版本",
                },
            }
        )
        self.assertEqual(res["data"]["action"], "intake_queued")
        req_key = str(res["data"]["reqKey"])
        for t in list(self.dispatcher._background_tasks):
            await t
        draft = self.store.get_intake_draft(req_key)
        assert draft is not None
        self.assertEqual(draft["status"], "ANSWERED")
        self.assertEqual(self.issue_seq, 10)  # zero issues created
        ans_msg = next(p for m, p in self.tg_calls if m == "sendMessage" and "只读答复" in str(p.get("text", "")))
        self.assertNotIn("reply_markup", ans_msg)
