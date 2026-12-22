"""L3 tests for single-supergroup multi-project Topic routing (/bind, /projects, Fail-Closed)."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from role_hub.adapters.agy_runner import AgyRunner
from role_hub.adapters.github import GitHubAdapter
from role_hub.adapters.store import RoleHubStore
from role_hub.adapters.telegram import TelegramAdapter
from role_hub.core.models import ErrorCode
from role_hub.orchestrator.dispatcher import ProjectConfig, RoleHubDispatcher, load_projects_config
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
                "schemaVersion": 1,
                "role": "qa",
                "status": "PASS",
                "summary": "ok",
                "artifacts": [],
                "checklistItems": [],
                "signoffAction": "NONE",
                "headSha": "a" * 40,
                "needsOwner": False,
                "ownerReason": None,
            },
            "conversation_id": "conv-mp",
            "usage": {},
        }


class TestMultiProjectChat(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = RoleHubStore(self.root / "state.db")
        self.sent: list[dict[str, object]] = []

        def fake_post(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            self.sent.append(payload)
            return {"ok": True, "result": {"message_id": len(self.sent)}}

        def fake_gh(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

        self.proj_a = ProjectConfig(
            project_id="role-hub",
            tg_chat_id=-100999,
            repo="haigeerlab/role-hub",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt-a"),
            owner_tg_ids=frozenset({100}),
            default_thread_id=10,
            topic_ids=frozenset({11}),
        )
        self.proj_b = ProjectConfig(
            project_id="live-saas-fe",
            tg_chat_id=-100999,
            repo="haigeerlab/live-saas-fe",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt-b"),
            owner_tg_ids=frozenset({200}),
            default_thread_id=20,
            topic_ids=frozenset({21}),
        )
        self.agy = _StubAgy()
        self.regression = RegressionCoordinator(self.store, debounce_sec=0.01)
        self.dispatcher = RoleHubDispatcher(
            store=self.store,
            projects={"role-hub": self.proj_a, "live-saas-fe": self.proj_b},
            telegram=TelegramAdapter("fake-tok", http_post=fake_post),
            github=GitHubAdapter(runner=fake_gh),
            agy_runner=self.agy,
            roles_dir=self.root / "roles",
            sandbox_root=self.root / "sandbox",
            schema_path=self.root / "schema.json",
            regression=self.regression,
        )

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_duplicate_static_topic_rejected(self) -> None:
        cfg = self.root / "projects.yaml"
        cfg.write_text(
            "schemaVersion: 1\n"
            "projects:\n"
            "  - project_id: a\n    tg_chat_id: -1001\n    repo: o/a\n"
            f"    local_path: {self.root}\n    worktree_root: {self.root}/wta\n    topic_ids: [7]\n"
            "  - project_id: b\n    tg_chat_id: -1001\n    repo: o/b\n"
            f"    local_path: {self.root}\n    worktree_root: {self.root}/wtb\n    default_thread_id: 7\n",
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            load_projects_config(cfg)

    async def test_unbound_security_silence_and_fail_closed_hint(self) -> None:
        # Stranger gets ERR_AUTH_DENIED with zero outbox leak
        stranger = await self.dispatcher.handle_tg_update(
            {
                "update_id": 1,
                "message": {
                    "message_id": 1,
                    "chat": {"id": -100999},
                    "from": {"id": 999},
                    "message_thread_id": 99,
                    "text": "/projects",
                },
            }
        )
        self.assertEqual(stranger["error"]["code"], ErrorCode.ERR_AUTH_DENIED.value)
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.sent, [])

        # Authorized plain chatter stays completely silent (0 Token, 0 spam)
        chatter = await self.dispatcher.handle_tg_update(
            {
                "update_id": 2,
                "message": {
                    "message_id": 2,
                    "chat": {"id": -100999},
                    "from": {"id": 100},
                    "message_thread_id": 99,
                    "text": "下午一起喝咖啡",
                },
            }
        )
        self.assertEqual(chatter["data"]["action"], "ignore")
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.sent, [])

        # Mention in unbound topic fails closed with hint in that thread
        ambig = await self.dispatcher.handle_tg_update(
            {
                "update_id": 3,
                "message": {
                    "message_id": 3,
                    "chat": {"id": -100999},
                    "from": {"id": 100},
                    "message_thread_id": 99,
                    "text": "@designer 看看",
                },
            }
        )
        self.assertEqual(ambig["error"]["code"], ErrorCode.ERR_CONTRACT_INVALID.value)
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["message_thread_id"], 99)
        self.assertIn("/bind", str(self.sent[0]["text"]))

        # /projects works in unbound topic for authorized user
        projs_res = await self.dispatcher.handle_tg_update(
            {
                "update_id": 4,
                "message": {
                    "message_id": 4,
                    "chat": {"id": -100999},
                    "from": {"id": 100},
                    "message_thread_id": 99,
                    "text": "/projects",
                },
            }
        )
        self.assertEqual(projs_res["data"]["projects"], ["role-hub", "live-saas-fe"])

    async def test_bind_cross_owner_denied_and_dynamic_routing(self) -> None:
        # Owner of proj_a (100) CANNOT bind Topic to proj_b (owned by 200)
        denied = await self.dispatcher.handle_tg_update(
            {
                "update_id": 10,
                "message": {
                    "message_id": 10,
                    "chat": {"id": -100999},
                    "from": {"id": 100},
                    "message_thread_id": 42,
                    "text": "/bind live-saas-fe feature",
                },
            }
        )
        self.assertEqual(denied["error"]["code"], ErrorCode.ERR_AUTH_DENIED.value)
        self.assertIsNone(self.store.get_topic_binding(-100999, 42))

        # Owner of proj_b (200) binds Topic 42 to live-saas-fe (feature lane)
        bound = await self.dispatcher.handle_tg_update(
            {
                "update_id": 11,
                "message": {
                    "message_id": 11,
                    "chat": {"id": -100999},
                    "from": {"id": 200},
                    "message_thread_id": 42,
                    "text": "/bind live-saas-fe feature",
                },
            }
        )
        self.assertTrue(bound["ok"])
        self.assertEqual(bound["data"]["lane"], "dev-feature")

        # Subsequent @developer in Topic 42 routes to live-saas-fe + dev-feature
        routed = await self.dispatcher.handle_tg_update(
            {
                "update_id": 12,
                "message": {
                    "message_id": 12,
                    "chat": {"id": -100999},
                    "from": {"id": 200},
                    "message_thread_id": 42,
                    "text": "@developer 改弹窗间距",
                },
            }
        )
        self.assertTrue(routed["ok"])
        self.assertEqual(routed["data"]["project"], "live-saas-fe")
        self.assertEqual(routed["data"]["lane"], "dev-feature")

        # Static topic_ids routing
        stat_res = await self.dispatcher.handle_tg_update(
            {
                "update_id": 13,
                "message": {
                    "message_id": 13,
                    "chat": {"id": -100999},
                    "from": {"id": 100},
                    "message_thread_id": 11,
                    "text": "/status",
                },
            }
        )
        self.assertEqual(stat_res["data"]["project"], "role-hub")
        await self.dispatcher.flush_outbox_once()
        status_card = next(p for p in self.sent if "网关状态：" in str(p.get("text", "")))
        self.assertEqual(status_card["message_thread_id"], 11)
        self.assertTrue(status_card["disable_notification"])

        # Shared-chat outbound alerts carry [project_id] prefix and default_thread_id
        self.dispatcher._enqueue_tg_alert(self.proj_b, "测试告警")
        await self.dispatcher.flush_outbox_once()
        last = self.sent[-1]
        self.assertEqual(last["message_thread_id"], 20)
        self.assertTrue(str(last["text"]).startswith("[live-saas-fe] "))

        # Deploy broadcast card routes to default_thread_id with project label
        await self.regression.register_deploy_event(self.proj_a, "c" * 40, [1])
        await self.dispatcher.flush_outbox_once()
        # Allow 0.01s debounce to fire
        import asyncio

        await asyncio.sleep(0.05)
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(self.sent[-1]["message_thread_id"], 10)
        self.assertIn("[role-hub]", str(self.sent[-1]["text"]))

    async def test_slot3_security_fixes_bind_pause_outbox_idempotency(self) -> None:
        # 1a. Owner A cannot overwrite static topic owned by proj_b (topic 21)
        static_hijack = await self.dispatcher.handle_tg_update(
            {
                "update_id": 20,
                "message": {
                    "message_id": 20,
                    "chat": {"id": -100999},
                    "from": {"id": 100},
                    "message_thread_id": 21,
                    "text": "/bind role-hub feature",
                },
            }
        )
        self.assertEqual(static_hijack["error"]["code"], ErrorCode.ERR_CONTRACT_INVALID.value)

        # 1b. Owner A cannot overwrite dynamic topic bound to proj_b (topic 55)
        self.store.upsert_topic_binding(-100999, 55, "live-saas-fe", "dev-hotfix")
        dyn_hijack = await self.dispatcher.handle_tg_update(
            {
                "update_id": 21,
                "message": {
                    "message_id": 21,
                    "chat": {"id": -100999},
                    "from": {"id": 100},
                    "message_thread_id": 55,
                    "text": "/bind role-hub feature",
                },
            }
        )
        self.assertEqual(dyn_hijack["error"]["code"], ErrorCode.ERR_AUTH_DENIED.value)
        self.assertEqual(self.store.get_topic_binding(-100999, 55)["project_id"], "live-saas-fe")

        # 2. Per-project /pause does not freeze sibling project
        await self.dispatcher.handle_tg_update(
            {
                "update_id": 22,
                "message": {
                    "message_id": 22,
                    "chat": {"id": -100999},
                    "from": {"id": 100},
                    "message_thread_id": 11,
                    "text": "/pause",
                },
            }
        )
        self.assertTrue(self.dispatcher.is_project_paused("role-hub"))
        self.assertFalse(self.dispatcher.is_project_paused("live-saas-fe"))

        # 3. Stale signoff add_label in outbox is skipped after generation bump / revocation
        self.store.enqueue_outbox(
            "github",
            "add_label",
            {
                "project_id": "role-hub",
                "repo": "haigeerlab/role-hub",
                "issue_id": 1,
                "labels": ["signoff:design"],
                "role_id": "designer",
                "generation": 0,
            },
        )
        self.store.enqueue_outbox(
            "github",
            "add_label",
            {
                "project_id": "role-hub",
                "repo": "haigeerlab/role-hub",
                "issue_id": 1,
                "labels": ["status:ready-for-prod"],
                "generation": 0,
                "require_closure": True,
            },
        )
        out = await self.dispatcher.flush_outbox_once()
        self.assertEqual(out["skipped"], 2)

        # 4. Duplicate command replay returns cached result instead of re-executing
        r1 = await self.dispatcher.handle_tg_update(
            {
                "update_id": 23,
                "message": {
                    "message_id": 23,
                    "chat": {"id": -100999},
                    "from": {"id": 100},
                    "message_thread_id": 11,
                    "text": "/bind role-hub hotfix",
                },
            }
        )
        self.assertTrue(r1["ok"])
        sent_before = len(self.sent)
        r2 = await self.dispatcher.handle_tg_update(
            {
                "update_id": 24,
                "message": {
                    "message_id": 23,
                    "chat": {"id": -100999},
                    "from": {"id": 100},
                    "message_thread_id": 11,
                    "text": "/bind role-hub hotfix",
                },
            }
        )
        self.assertEqual(r2, r1)
        await self.dispatcher.flush_outbox_once()
        self.assertEqual(len(self.sent), sent_before + 1)
