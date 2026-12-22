"""Adapter tests for TG Phase 2 intake."""

from __future__ import annotations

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
from role_hub.adapters.telegram import TelegramAdapter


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
