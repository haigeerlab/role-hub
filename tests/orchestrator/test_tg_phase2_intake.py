"""L2/L3 tests for TG Phase 2 intake, multi-repo --add-dir, resumable issues, and Topic lifecycle."""

from __future__ import annotations

import asyncio
import json
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from role_hub.adapters.agy_runner import AgyRunner, build_agy_command
from role_hub.adapters.github import GitHubAdapter, parse_issue_number_from_url
from role_hub.adapters.store import RoleHubStore
from role_hub.adapters.telegram import TelegramAdapter
from role_hub.orchestrator.dispatcher import ProjectConfig, RoleHubDispatcher
from role_hub.orchestrator.regression import RegressionCoordinator
from role_hub.orchestrator.scheduler import RoleHubScheduler


class TestPhase2Adapters(unittest.TestCase):
    def test_agy_build_command_add_dirs_and_project(self) -> None:
        argv = build_agy_command(
            "analyze",
            "schema.json",
            add_dirs=["/repo/b", "/repo/c", "/repo/b", "  "],
            project="AI 协作",
        )
        self.assertEqual(argv.count("--add-dir"), 2)
        idx = argv.index("--project")
        self.assertEqual(argv[idx + 1], "AI 协作")

    def test_agy_runner_cancelled_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ev = threading.Event()
            ev.set()

            class _FakeProc:
                pid = 12345
                returncode = -15

                def communicate(self, timeout: float | None = None) -> tuple[str, str]:
                    return "", "terminated"

                def poll(self) -> int:
                    return -15

            with (
                patch("role_hub.adapters.agy_runner.subprocess.Popen", return_value=_FakeProc()),
                patch("role_hub.adapters.agy_runner.os.getpgid", return_value=12345),
                patch("role_hub.adapters.agy_runner.inspect_live_process", return_value=None),
            ):
                runner = AgyRunner(agy_bin="agy")
                res = runner.run_role("hi", "s.json", cwd=td, empty_gh_config_dir=td, cancel_event=ev)
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("cancelled"))
            self.assertEqual(res["error_code"], "CANCELLED")

    def test_github_relations_and_url_parser(self) -> None:
        self.assertEqual(parse_issue_number_from_url("https://github.com/o/r/issues/42"), 42)
        self.assertIsNone(parse_issue_number_from_url("https://github.com/o/r/pull/42"))
        calls: list[list[str]] = []

        def fake_runner(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="https://github.com/o/r/issues/9\n", stderr="")

        gh = GitHubAdapter(runner=fake_runner)
        url = gh.create_issue(
            "o/r",
            "title",
            "body",
            ["type:feature"],
            parent="https://github.com/o/m/issues/1",
            blocked_by=["https://github.com/o/m/issues/2"],
            project="AI 协作",
        )
        self.assertIn("/issues/9", url)
        self.assertIn("--parent", calls[0])
        self.assertIn("--blocked-by", calls[0])
        self.assertIn("--project", calls[0])
        gh.edit_issue_relations(
            "o/r",
            9,
            body="updated",
            add_blocked_by=["https://github.com/o/m/issues/3"],
            add_project="AI 协作",
        )
        self.assertEqual(calls[1][1:4], ["issue", "edit", "9"])
        self.assertIn("--body-file", calls[1])
        self.assertIn("--add-blocked-by", calls[1])
        self.assertIn("--add-project", calls[1])

    def test_telegram_topics_and_safe_download(self) -> None:
        posts: list[tuple[str, dict[str, object]]] = []

        def fake_post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
            posts.append((url.rsplit("/", 1)[-1], payload))
            if url.endswith("/createForumTopic"):
                return {"ok": True, "result": {"message_thread_id": 77, "name": payload["name"]}}
            if url.endswith("/getFile"):
                fid = str(payload["file_id"])
                if fid == "escape":
                    return {"ok": True, "result": {"file_path": "../secret/passwd"}}
                return {"ok": True, "result": {"file_path": "photos/ui.png"}}
            return {"ok": True, "result": True}

        def fake_get(url: str, timeout: float, max_bytes: int) -> bytes:
            if "fail" in url:
                raise OSError(f"boom {url}")
            return b"png-bytes"

        tg = TelegramAdapter("SUPER_SECRET_BOT_TOK", http_post=fake_post, http_get=fake_get)
        topic = tg.create_forum_topic(-1001, "🧩 repo#1 demo")
        self.assertEqual(topic["message_thread_id"], 77)
        self.assertTrue(tg.edit_forum_topic(-1001, 77, "✅ repo#1 demo"))
        self.assertTrue(tg.close_forum_topic(-1001, 77))

        with tempfile.TemporaryDirectory() as td:
            saved = tg.download_file("f1", Path(td))
            self.assertEqual(saved.read_bytes(), b"png-bytes")
            self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
            with self.assertRaises(RuntimeError):
                tg.download_file("escape", Path(td))
            with self.assertRaises(RuntimeError):
                tg.download_file("f1", Path(td), max_bytes=2)

        tg_err = TelegramAdapter(
            "SUPER_SECRET_BOT_TOK",
            http_post=lambda u, p, t: {"ok": True, "result": {"file_path": "photos/fail.png"}},
            http_get=fake_get,
        )
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(RuntimeError) as ctx:
                tg_err.download_file("f2", Path(td))
            self.assertNotIn("SUPER_SECRET_BOT_TOK", str(ctx.exception))


class _FakeIntakeAgy(AgyRunner):
    def __init__(self) -> None:
        super().__init__(agy_bin="agy")
        self.calls: list[dict[str, Any]] = []
        self.delay_sec = 0.0
        self.response_payload: dict[str, object] = {
            "mode": "plan",
            "plan": {
                "title": "统一门禁错误码",
                "summary": "跨仓统一错误码",
                "main_project": "arch-harness",
                "kind": "cross_repo",
                "first_handoff_roles": ["architect"],
                "acceptance_criteria": ["双仓单测全绿"],
                "sub_tasks": [
                    {
                        "key": "core",
                        "project_id": "arch-harness",
                        "title": "定义枚举",
                        "body": "主仓执行子单",
                        "labels": ["type:feature"],
                        "blocked_by_keys": [],
                    },
                    {
                        "key": "consume",
                        "project_id": "role-hub",
                        "title": "适配新错误码",
                        "body": "消费仓适配",
                        "labels": ["type:feature"],
                        "blocked_by_keys": ["core"],
                    },
                ],
            },
        }

    async def arun_role(self, prompt: str, schema_path: object, **kwargs: object) -> dict[str, object]:
        self.calls.append({"prompt": prompt, "kwargs": kwargs})
        on_start = kwargs.get("on_start")
        if callable(on_start):
            from role_hub.core.models import ProcessFingerprint

            on_start(ProcessFingerprint(pgid=55555, proc_start_time=1, cmd_fingerprint="fp"))
        cancel_event = kwargs.get("cancel_event")
        if self.delay_sec > 0:
            deadline = asyncio.get_running_loop().time() + self.delay_sec
            while asyncio.get_running_loop().time() < deadline:
                if isinstance(cancel_event, threading.Event) and cancel_event.is_set():
                    return {"ok": False, "error_code": "CANCELLED", "cancelled": True}
                await asyncio.sleep(0.02)
        return {
            "ok": True,
            "error_code": None,
            "structured_output": self.response_payload,
            "conversation_id": "c-1",
            "usage": {},
        }


class TestPhase2Orchestrator(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "arch").mkdir()
        (self.root / "rh").mkdir()
        self.store = RoleHubStore(self.root / "state.db")
        self.tg_calls: list[tuple[str, dict[str, Any]]] = []
        self.gh_calls: list[list[str]] = []
        self.fail_sub_once = False
        self.fail_project_scope = False
        self.issue_seq = 100
        self.created_titles: list[str] = []
        self.issue_views: dict[int, dict[str, Any]] = {}

        def fake_post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
            method = url.rsplit("/", 1)[-1]
            self.tg_calls.append((method, payload))
            if method == "createForumTopic":
                return {"ok": True, "result": {"message_thread_id": 888}}
            if method == "getFile":
                return {"ok": True, "result": {"file_path": "photos/mock.png"}}
            if method == "sendMessage":
                return {"ok": True, "result": {"message_id": len(self.tg_calls)}}
            return {"ok": True, "result": True}

        def fake_gh(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            self.gh_calls.append(argv)
            if argv[1:3] == ["issue", "create"]:
                title = argv[argv.index("--title") + 1]
                if self.fail_sub_once and "适配新错误码" in title:
                    self.fail_sub_once = False
                    return subprocess.CompletedProcess(argv, 1, stdout="", stderr="transient 502")
                self.issue_seq += 1
                self.created_titles.append(title)
                repo = argv[argv.index("--repo") + 1]
                return subprocess.CompletedProcess(
                    argv, 0, stdout=f"https://github.com/{repo}/issues/{self.issue_seq}\n", stderr=""
                )
            if argv[1:3] == ["issue", "edit"] and "--add-project" in argv and self.fail_project_scope:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="missing project scope")
            if argv[1:3] == ["issue", "view"]:
                data = self.issue_views.get(int(argv[3]), {"state": "OPEN", "labels": [{"name": "stage:prep"}]})
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(data), stderr="")
            if argv[1:3] == ["issue", "list"]:
                repo = argv[argv.index("--repo") + 1]
                if repo.endswith("arch-harness"):
                    data = [
                        {
                            "number": 29,
                            "title": "统一门禁错误码",
                            "labels": [{"name": "stage:prep"}],
                            "subIssuesSummary": {"completed": 1, "total": 2},
                        }
                    ]
                else:
                    data = [
                        {
                            "number": 44,
                            "title": "消费适配",
                            "labels": [{"name": "stage:in-progress"}],
                            "parent": {"number": 29, "repository": {"name": "arch-harness"}},
                        }
                    ]
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(data), stderr="")
            if argv[1:3] == ["pr", "list"]:
                return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

        self.proj_arch = ProjectConfig(
            project_id="arch-harness",
            tg_chat_id=-1009,
            repo="haigeerlab/arch-harness",
            local_path=str(self.root / "arch"),
            worktree_root=str(self.root / "wt-arch"),
            owner_tg_ids=frozenset({1}),
            project_board_name="AI 协作",
            enable_intake_flow=True,
            enable_auto_topics=True,
            enable_reactions=True,
        )
        self.proj_rh = ProjectConfig(
            project_id="role-hub",
            tg_chat_id=-1009,
            repo="haigeerlab/role-hub",
            local_path=str(self.root / "rh"),
            worktree_root=str(self.root / "wt-rh"),
            owner_tg_ids=frozenset({1}),
            project_board_name="AI 协作",
            enable_intake_flow=True,
            enable_auto_topics=True,
            enable_reactions=True,
        )
        self.agy = _FakeIntakeAgy()
        self.dispatcher = RoleHubDispatcher(
            store=self.store,
            projects={"arch-harness": self.proj_arch, "role-hub": self.proj_rh},
            telegram=TelegramAdapter("tok", http_post=fake_post, http_get=lambda u, t, m: b"img"),
            github=GitHubAdapter(runner=fake_gh),
            agy_runner=self.agy,
            roles_dir=self.root / "roles",
            sandbox_root=self.root / "sbx",
            schema_path=self.root / "schema.json",
            regression=RegressionCoordinator(self.store),
        )
        self.dispatcher.intake.debounce_sec = 0.05
        self.dispatcher.intake.progress_delay_sec = 0.05
        self.dispatcher.intake.progress_interval_sec = 0.2
        self.scheduler = RoleHubScheduler(self.dispatcher, RegressionCoordinator(self.store))
        self.dispatcher.scheduler = self.scheduler

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    async def test_debounce_strict_silence_voice_and_attachment(self) -> None:
        # Unmentioned voice -> silent 0 Token
        voice_res = await self.dispatcher.handle_tg_update(
            {
                "update_id": 1,
                "message": {
                    "message_id": 1,
                    "chat": {"id": -1009},
                    "from": {"id": 1},
                    "message_thread_id": 26,
                    "voice": {"file_id": "v1"},
                },
            }
        )
        self.assertEqual(voice_res["data"]["action"], "ignore")

        # Voice with @产品 caption only -> friendly reply, 0 agy calls
        voice_mention = await self.dispatcher.handle_tg_update(
            {
                "update_id": 19,
                "message": {
                    "message_id": 19,
                    "chat": {"id": -1009},
                    "from": {"id": 1},
                    "message_thread_id": 26,
                    "caption": "@产品",
                    "voice": {"file_id": "v2"},
                },
            }
        )
        self.assertEqual(voice_mention["data"]["action"], "voice_unsupported")
        self.assertEqual(len(self.agy.calls), 0)

        voice_at = await self.dispatcher.handle_tg_update(
            {
                "update_id": 2,
                "message": {
                    "message_id": 2,
                    "chat": {"id": -1009},
                    "from": {"id": 1},
                    "message_thread_id": 26,
                    "text": "",
                    "caption": "@产品",
                    "photo": None,
                },
            }
        )
        # Normal @product starts debounce
        self.assertEqual(voice_at["data"]["action"], "intake_queued")
        # Plain un-mentioned chatter during window MUST NOT coalesce
        chatter = await self.dispatcher.handle_tg_update(
            {
                "update_id": 3,
                "message": {
                    "message_id": 3,
                    "chat": {"id": -1009},
                    "from": {"id": 1},
                    "message_thread_id": 26,
                    "text": "喝水去",
                },
            }
        )
        self.assertEqual(chatter["data"]["action"], "ignore")
        # Direct reply with photo MUST coalesce
        rep = await self.dispatcher.handle_tg_update(
            {
                "update_id": 4,
                "message": {
                    "message_id": 4,
                    "chat": {"id": -1009},
                    "from": {"id": 1},
                    "message_thread_id": 26,
                    "text": "补充截图",
                    "reply_to_message": {"message_id": 2},
                    "photo": [{"file_id": "p-large"}],
                },
            }
        )
        self.assertEqual(rep["data"]["action"], "coalesced")
        with patch("role_hub.orchestrator.intake_flow.aget_dirty_files", return_value=["src/a.py"]):
            await asyncio.sleep(0.18)
        self.assertEqual(len(self.agy.calls), 1)
        prompt = str(self.agy.calls[0]["prompt"])
        self.assertIn("补充截图", prompt)
        self.assertNotIn("喝水去", prompt)
        self.assertIn("photo:", prompt)
        add_dirs = list(self.agy.calls[0]["kwargs"]["add_dirs"])
        self.assertEqual(len(add_dirs), 1)
        self.assertTrue(any("未提交改动" in str(p.get("text", "")) for m, p in self.tg_calls if m == "sendMessage"))

    async def test_resumable_cross_repo_creation_and_topic_lock(self) -> None:
        self.fail_sub_once = True
        self.fail_project_scope = True
        await self.dispatcher.handle_tg_update(
            {
                "update_id": 10,
                "message": {
                    "message_id": 10,
                    "chat": {"id": -1009},
                    "from": {"id": 1},
                    "message_thread_id": 26,
                    "text": "@产品 统一门禁错误码",
                },
            }
        )
        await asyncio.sleep(0.18)
        # Find confirm button callback_data from preview card
        preview_payload = next(
            p
            for m, p in reversed(self.tg_calls)
            if m == "sendMessage" and "需求拆解预览" in str(p.get("text", ""))
        )
        confirm_cb = preview_payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        res1 = await self.dispatcher.handle_tg_update(
            {
                "update_id": 11,
                "callback_query": {
                    "id": "cb-1",
                    "from": {"id": 1},
                    "data": confirm_cb,
                    "message": {"message_id": 50, "chat": {"id": -1009}, "message_thread_id": 26},
                },
            }
        )
        self.assertFalse(res1["ok"])
        self.assertEqual(len(self.created_titles), 2)  # mother + core sub created; consume failed

        await self.dispatcher.flush_outbox_once()
        retry_payload = next(p for m, p in reversed(self.tg_calls) if m == "editMessageReplyMarkup")
        retry_cb = retry_payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        res2 = await self.dispatcher.handle_tg_update(
            {
                "update_id": 12,
                "callback_query": {
                    "id": "cb-2",
                    "from": {"id": 1},
                    "data": retry_cb,
                    "message": {"message_id": 50, "chat": {"id": -1009}, "message_thread_id": 26},
                },
            }
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["data"]["projectSync"], "SKIPPED")
        self.assertEqual(res2["data"]["topicThreadId"], 888)
        # Exactly 3 unique issues created (no duplicate mother or core sub!)
        self.assertEqual(len(self.created_titles), 3)
        consume_call = next(
            c
            for c in self.gh_calls
            if c[1:3] == ["issue", "create"] and "适配新错误码" in c[c.index("--title") + 1]
        )
        # blocked-by MUST point to execution sub-issue #102, NOT mother #101
        blocked_val = consume_call[consume_call.index("--blocked-by") + 1]
        self.assertTrue(blocked_val.endswith("/issues/102"))
        self.assertNotIn("/issues/101", blocked_val)
        for call in self.gh_calls:
            if call[1:3] == ["issue", "create"]:
                labels = {call[i + 1] for i, arg in enumerate(call) if arg == "--label"}
                self.assertTrue({"type:feature", "needs:qa", "stage:prep"}.issubset(labels))

        # Confirmed mother/children share one durable creation notice.
        refs = [("arch-harness", 101), ("arch-harness", 102), ("role-hub", 103)]
        event_ids = {self.store.get_issue_creation_notice(pid, num)["event_id"] for pid, num in refs}
        self.assertEqual(len(event_ids), 1)
        await self.dispatcher.flush_outbox_once()
        self.assertIsNotNone(self.store.get_issue_creation_notice("arch-harness", 101)["message_id"])
        cancelled = await self.dispatcher.handle_tg_update({
            "update_id": 13,
            "message": {"message_id": 13, "chat": {"id": -1009}, "from": {"id": 1},
                        "message_thread_id": 888, "text": "/cancel #101"},
        })
        self.assertTrue(cancelled["ok"])
        self.assertEqual(set(cancelled["data"]["cancelledChildren"]), {"arch-harness#102", "role-hub#103"})
        self.assertEqual(cancelled["data"]["retainedChildren"], [])
        for pid, num in refs:
            self.assertTrue(self.store.has_issue_closure(pid, num))
        await self.dispatcher.flush_outbox_once()
        close_calls = [c for c in self.gh_calls if c[1:3] == ["issue", "close"]]
        self.assertEqual({int(c[3]) for c in close_calls}, {101, 102, 103})
        self.assertTrue(any(m == "editMessageReplyMarkup" and "已取消" in str(p) for m, p in self.tg_calls))
        closed_again = await self.dispatcher.intake.close_issue_topic_if_any("arch-harness", 101)
        self.assertFalse(closed_again)
        self.assertEqual(sum(1 for m, _ in self.tg_calls if m == "editForumTopic"), 1)
        self.assertEqual(sum(1 for m, _ in self.tg_calls if m == "closeForumTopic"), 1)

    async def test_cancel_mother_keeps_started_unknown_or_unauthorized_children(self) -> None:
        from dataclasses import replace

        self.dispatcher.projects["role-hub"] = replace(self.proj_rh, owner_tg_ids=frozenset({2}))
        tasks = [
            {"key": "safe", "project_id": "arch-harness"},
            {"key": "started", "project_id": "arch-harness"},
            {"key": "active", "project_id": "arch-harness"},
            {"key": "other-owner", "project_id": "role-hub"},
        ]
        self.store.upsert_intake_draft(
            "old-draft", -1009, 26, 1, "role-hub", 1, "old",
            status="CREATED", plan={"main_project": "arch-harness", "sub_tasks": tasks},
            created_state={"mother_number": 200, "sub_numbers": {
                "safe": 201, "started": 202, "active": 203, "other-owner": 204,
            }},
        )
        self.issue_views[202] = {"state": "OPEN", "labels": [{"name": "stage:in-dev"}]}
        self.store.create_task(project_id="arch-harness", issue_id=203, from_role="owner", to_role="qa",
                               mode="async_fire", payload={})
        result = await self.dispatcher._handle_command(self.proj_arch, "/cancel", ("#200",), from_id=1)
        self.assertEqual(result["data"]["cancelledChildren"], ["arch-harness#201"])
        self.assertEqual(len(result["data"]["retainedChildren"]), 3)
        self.assertTrue(self.store.has_issue_closure("arch-harness", 200))
        self.assertTrue(self.store.has_issue_closure("arch-harness", 201))
        for pid, issue_id in [("arch-harness", 202), ("arch-harness", 203), ("role-hub", 204)]:
            self.assertFalse(self.store.has_issue_closure(pid, issue_id))
        self.assertEqual(self.store.get_intake_draft("old-draft")["status"], "CANCELLED")
        again = await self.dispatcher._handle_command(self.proj_arch, "/cancel", ("#200",), from_id=1)
        self.assertEqual(again["data"]["cancelledChildren"], [])
        await self.dispatcher.flush_outbox_once()
        calls = [c for c in self.gh_calls if c[1:3] == ["issue", "close"]]
        self.assertEqual(len(calls), 2)

    async def test_single_small_does_not_open_topic_and_progress_stop(self) -> None:
        self.agy.response_payload = {
            "mode": "plan",
            "plan": {
                "title": "修一个小文案",
                "summary": "单仓小单",
                "main_project": "role-hub",
                "kind": "single_small",
                "first_handoff_roles": ["developer"],
                "acceptance_criteria": [],
                "sub_tasks": [],
            },
        }
        self.agy.delay_sec = 0.25
        self.dispatcher.intake.debounce_sec = 0.0
        await self.dispatcher.handle_tg_update(
            {
                "update_id": 20,
                "message": {
                    "message_id": 20,
                    "chat": {"id": -1009},
                    "from": {"id": 1},
                    "message_thread_id": 26,
                    "text": "@产品 修文案",
                },
            }
        )
        await asyncio.sleep(0.12)
        prog = next(p for m, p in reversed(self.tg_calls) if m == "sendMessage" and "分析中" in str(p.get("text", "")))
        stop_cb = prog["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        from role_hub.core.models import ProcessFingerprint

        fake_fp = ProcessFingerprint(pgid=55555, proc_start_time=1, cmd_fingerprint="fp")
        with (
            patch("role_hub.orchestrator.intake_flow.inspect_live_process", return_value=fake_fp),
            patch("role_hub.orchestrator.intake_flow.kill_process_group") as mock_kill,
        ):
            stop_res = await self.dispatcher.handle_tg_update(
                {
                    "update_id": 21,
                    "callback_query": {
                        "id": "cb-stop",
                        "from": {"id": 1},
                        "data": stop_cb,
                        "message": {"message_id": 60, "chat": {"id": -1009}, "message_thread_id": 26},
                    },
                }
            )
            self.assertTrue(stop_res["ok"])
            mock_kill.assert_called_once_with(55555)
        await asyncio.sleep(0.08)
        self.assertTrue(self.dispatcher.last_agy_health["ok"])

        # Now run single_small without stopping and confirm no createForumTopic call
        self.agy.delay_sec = 0.0
        await self.dispatcher.handle_tg_update(
            {
                "update_id": 22,
                "message": {
                    "message_id": 22,
                    "chat": {"id": -1009},
                    "from": {"id": 1},
                    "message_thread_id": 26,
                    "text": "@产品 修文案",
                },
            }
        )
        await asyncio.sleep(0.08)
        preview = next(
            p
            for m, p in reversed(self.tg_calls)
            if m == "sendMessage" and "修一个小文案" in str(p.get("text", ""))
        )
        c_cb = preview["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        c_res = await self.dispatcher.handle_tg_update(
            {
                "update_id": 23,
                "callback_query": {
                    "id": "cb-small",
                    "from": {"id": 1},
                    "data": c_cb,
                    "message": {"message_id": 61, "chat": {"id": -1009}, "message_thread_id": 26},
                },
            }
        )
        self.assertTrue(c_res["ok"])
        self.assertIsNone(c_res["data"]["topicThreadId"])
        create_call = next(c for c in self.gh_calls if c[1:3] == ["issue", "create"])
        labels = {create_call[i + 1] for i, arg in enumerate(create_call) if arg == "--label"}
        self.assertEqual(labels, {"type:feature", "needs:qa", "stage:prep"})
        self.assertEqual(sum(1 for m, _ in self.tg_calls if m == "createForumTopic"), 0)

    async def test_active_dashboard_projects_parent_and_sub_summary(self) -> None:
        await self.scheduler.tick_active_dashboard(-1009, force=True)
        await self.dispatcher.flush_outbox_once()
        dash = next(
            p
            for m, p in reversed(self.tg_calls)
            if m == "sendMessage" and "活跃需求" in str(p.get("text", ""))
        )
        body = str(dash["text"])
        self.assertIn("[1/2]", body)
        self.assertIn("arch-harness#29", body)
        self.assertNotIn("role-hub#44", body)
