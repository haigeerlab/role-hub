"""L2/L3 tests for TG Phase 3 photo/media-group delivery, graceful degrade, and setMyCommands."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from role_hub.adapters.agy_runner import AgyRunner
from role_hub.adapters.github import GitHubAdapter
from role_hub.adapters.store import RoleHubStore
from role_hub.adapters.telegram import TelegramAdapter
from role_hub.adapters.tg_media import build_multipart_body, validate_local_image
from role_hub.core.media_cards import DEFAULT_TG_BOT_COMMANDS
from role_hub.orchestrator.dispatcher import ProjectConfig, RoleHubDispatcher
from role_hub.orchestrator.regression import RegressionCoordinator


class TestPhase3MediaAdapter(unittest.TestCase):
    def test_multipart_and_image_validation(self) -> None:
        body, ct = build_multipart_body(
            {'chat_id"\r\nX-Inject: 1': "-1001"},
            [('photo"\r\n\\x', 'a"\\b\r\n.png', "image/png\r\nX-Bad: 1", b"PNGDATA")],
        )
        self.assertIn("multipart/form-data; boundary=", ct)
        self.assertIn(b"PNGDATA", body)
        self.assertNotIn(b"\r\nX-Inject:", body)
        self.assertNotIn(b"\r\nX-Bad:", body)
        self.assertIn(b'name="chat_id_X-Inject: 1"', body)
        self.assertIn(b'name="photo__x"', body)
        self.assertIn(b'Content-Type: image/pngX-Bad: 1\r\n', body)
        self.assertNotIn(b'filename="a"\\b\r\n.png"', body)
        self.assertIn(b'filename="a__b.png"', body)

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as outside:
            root = Path(td)
            img = root / "ok.png"
            img.write_bytes(b"png")
            _, name, mime, raw = validate_local_image("ok.png", root)
            self.assertEqual(name, "ok.png")
            self.assertEqual(mime, "image/png")
            self.assertEqual(raw, b"png")

            bad_ext = root / "doc.txt"
            bad_ext.write_text("hi", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                validate_local_image(bad_ext, root)

            out_img = Path(outside) / "secret.png"
            out_img.write_bytes(b"x")
            with self.assertRaises(RuntimeError):
                validate_local_image(out_img, root)

            sym = root / "sym.png"
            sym.symlink_to(out_img)
            with self.assertRaises(RuntimeError):
                validate_local_image(sym, root)

            with self.assertRaises(RuntimeError):
                validate_local_image(img, root, max_bytes=1)

    def test_telegram_commands_photo_and_media_group(self) -> None:
        api_calls: list[tuple[str, dict[str, Any]]] = []
        raw_calls: list[tuple[str, bytes, str]] = []

        def fake_post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
            api_calls.append((url.rsplit("/", 1)[-1], payload))
            return {"ok": True, "result": True}

        def fake_raw(url: str, body: bytes, ct: str, timeout: float) -> dict[str, Any]:
            raw_calls.append((url, body, ct))
            if "fail" in body.decode("latin-1"):
                raise OSError(f"net error {url}")
            if url.endswith("/sendMediaGroup"):
                return {"ok": True, "result": [{"message_id": 1}, {"message_id": 2}]}
            return {"ok": True, "result": {"message_id": 1}}

        tg = TelegramAdapter("TOP_SECRET_TOK", http_post=fake_post, http_post_raw=fake_raw)
        self.assertTrue(tg.set_my_commands(DEFAULT_TG_BOT_COMMANDS))
        self.assertEqual(api_calls[0][0], "setMyCommands")
        self.assertEqual(len(api_calls[0][1]["commands"]), len(DEFAULT_TG_BOT_COMMANDS))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p1 = root / "pc.png"
            p2 = root / "h5.png"
            p1.write_bytes(b"PCIMG")
            p2.write_bytes(b"H5IMG")
            res1 = tg.send_photo(-1001, p1, root, caption="single", thread_id=5)
            self.assertEqual(res1["message_id"], 1)
            res2 = tg.send_media_group(-1001, [p1, p2], root, caption="pair", thread_id=5)
            self.assertEqual(len(res2), 2)
            self.assertIn(b"attach://photo0", raw_calls[1][1])
            self.assertIn(b"attach://photo1", raw_calls[1][1])
            with self.assertRaises(RuntimeError):
                tg.send_media_group(-1001, [p1], root)

            bad = root / "bad.png"
            bad.write_bytes(b"fail-marker")
            with self.assertRaises(RuntimeError) as ctx:
                tg.send_photo(-1001, bad, root)
            self.assertNotIn("TOP_SECRET_TOK", str(ctx.exception))


class _VisualAgy(AgyRunner):
    def __init__(self, artifacts: list[str], status: str = "PASS") -> None:
        super().__init__(agy_bin="agy")
        self.artifacts = artifacts
        self.status = status

    async def arun_role(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "error_code": None,
            "structured_output": {
                "schemaVersion": 1,
                "role": "designer",
                "status": self.status,
                "summary": "PC/H5 走查完成",
                "artifacts": self.artifacts,
                "checklistItems": [{"id": "UI-1", "checked": True, "text": "对比度达标"}],
                "signoffAction": "NONE",
                "headSha": "a" * 40,
                "needsOwner": False,
                "ownerReason": None,
            },
            "conversation_id": "conv-vis",
            "usage": {},
        }


class TestPhase3VisualDelivery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "shots").mkdir()
        (self.root / "shots" / "pc.png").write_bytes(b"PC")
        (self.root / "shots" / "h5.png").write_bytes(b"H5")
        self.store = RoleHubStore(self.root / "state.db")
        self.tg_msgs: list[dict[str, Any]] = []
        self.media_calls: list[str] = []
        self.fail_media = False

        def fake_post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
            self.tg_msgs.append(payload)
            return {"ok": True, "result": {"message_id": len(self.tg_msgs)}}

        def fake_raw(url: str, body: bytes, ct: str, timeout: float) -> dict[str, Any]:
            method = url.rsplit("/", 1)[-1]
            self.media_calls.append(method)
            if self.fail_media:
                return {"ok": False, "description": "upload failed"}
            if method == "sendMediaGroup":
                return {"ok": True, "result": [{"message_id": 10}, {"message_id": 11}]}
            return {"ok": True, "result": {"message_id": 12}}

        def fake_gh(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

        self.proj = ProjectConfig(
            project_id="role-hub",
            tg_chat_id=-1009,
            repo="haigeerlab/role-hub",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt"),
            owner_tg_ids=frozenset({1}),
            announce_thread_id=26,
            tg_ui_mode="html",
        )
        self.dispatcher = RoleHubDispatcher(
            store=self.store,
            projects={"role-hub": self.proj},
            telegram=TelegramAdapter("tok", http_post=fake_post, http_post_raw=fake_raw),
            github=GitHubAdapter(runner=fake_gh),
            agy_runner=_VisualAgy(["shots/pc.png", "shots/h5.png"]),
            roles_dir=self.root / "roles",
            sandbox_root=self.root / "sbx",
            schema_path=self.root / "schema.json",
            regression=RegressionCoordinator(self.store),
        )

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _new_task(self, tid: str) -> None:
        self.store.create_task(
            task_id=tid,
            project_id="role-hub",
            issue_id=41,
            from_role="owner",
            to_role="designer",
            mode="tg_mention",
            payload={},
        )

    async def test_media_group_single_event_and_conclusion_card(self) -> None:
        self._new_task("t1")
        res = await self.dispatcher.execute_task(
            self.proj, "t1", "designer", 41, "check ui", mirror_to_tg=True, reply_thread_id=26
        )
        self.assertTrue(res["ok"])
        due = self.store.fetch_due_outbox()
        self.assertEqual(len(due), 1)
        self.assertEqual(due[0]["action"], "deliver_visual_review")
        flushed = await self.dispatcher.flush_outbox_once()
        self.assertEqual(flushed["sent"], 1)
        self.assertEqual(self.media_calls, ["sendMediaGroup"])
        self.assertEqual(len(self.tg_msgs), 1)
        self.assertIn("视觉走查", str(self.tg_msgs[0]["text"]))
        self.assertIn("reply_markup", self.tg_msgs[0])

    async def test_single_photo_and_graceful_degrade(self) -> None:
        self.dispatcher.agy_runner = _VisualAgy(["shots/pc.png"])
        self._new_task("t2")
        await self.dispatcher.execute_task(self.proj, "t2", "designer", 41, "one shot", mirror_to_tg=True)
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.media_calls, ["sendPhoto"])
        self.assertEqual(len(self.tg_msgs), 1)

        # Upload failure degrades gracefully to HTML conclusion card
        self.fail_media = True
        self._new_task("t3")
        await self.dispatcher.execute_task(self.proj, "t3", "designer", 41, "fail upload", mirror_to_tg=True)
        flushed = await self.dispatcher.flush_outbox_once()
        self.assertEqual(flushed["sent"], 1)
        self.assertEqual(len(self.tg_msgs), 2)

    async def test_plain_mode_keeps_text_fallback(self) -> None:
        plain_proj = ProjectConfig(
            project_id="role-hub",
            tg_chat_id=-1009,
            repo="haigeerlab/role-hub",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt"),
            owner_tg_ids=frozenset({1}),
            announce_thread_id=26,
            tg_ui_mode="plain",
        )
        self._new_task("t4")
        await self.dispatcher.execute_task(plain_proj, "t4", "designer", 41, "plain", mirror_to_tg=True)
        due = self.store.fetch_due_outbox()
        self.assertEqual(due[0]["action"], "send_message")
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.media_calls, [])

    async def test_empty_workdir_and_symlink_escape_skipped(self) -> None:
        from role_hub.orchestrator.visual_delivery import flush_deliver_visual_review

        with tempfile.TemporaryDirectory() as outside:
            secret = Path(outside) / "out.png"
            secret.write_bytes(b"SECRET")
            sym = self.root / "shots" / "sym.png"
            sym.symlink_to(secret)
            eid1 = self.store.enqueue_outbox(
                "telegram",
                "deliver_visual_review",
                {
                    "chat_id": -1009,
                    "thread_id": 26,
                    "text": "<b>ok</b>",
                    "parse_mode": "HTML",
                    "workdir": "",
                    "image_paths": ["shots/pc.png"],
                },
            )
            await flush_deliver_visual_review(
                self.dispatcher, eid1, self.store.fetch_due_outbox()[0]["payload"]
            )
            self.assertEqual(self.media_calls, [])
            eid2 = self.store.enqueue_outbox(
                "telegram",
                "deliver_visual_review",
                {
                    "chat_id": -1009,
                    "thread_id": 26,
                    "text": "<b>ok2</b>",
                    "parse_mode": "HTML",
                    "workdir": str(self.root),
                    "image_paths": ["shots/sym.png", "shots/pc.png"],
                },
            )
            await flush_deliver_visual_review(
                self.dispatcher, eid2, self.store.fetch_due_outbox()[0]["payload"]
            )
            self.assertEqual(self.media_calls, ["sendPhoto"])
