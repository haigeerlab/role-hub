"""Unit tests verifying tools.yaml, contract.yaml, playbook.md runtime enforcement."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from role_hub.adapters.agy_runner import AgyRunner, build_agy_command
from role_hub.adapters.github import GitHubAdapter
from role_hub.adapters.store import RoleHubStore
from role_hub.adapters.telegram import TelegramAdapter
from role_hub.orchestrator.dispatcher import ProjectConfig, RoleHubDispatcher
from role_hub.orchestrator.regression import RegressionCoordinator

REPO_ROOT = Path(__file__).resolve().parents[2]


class _CapturingAgy(AgyRunner):
    def __init__(self) -> None:
        super().__init__(agy_bin="agy")
        self.calls: list[dict[str, Any]] = []

    async def arun_role(self, prompt: str, schema_path: str | Path, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"prompt": prompt, "schema_path": schema_path, **kwargs})
        role = kwargs.get("expected_role", "qa")
        return {
            "ok": True,
            "error_code": None,
            "structured_output": {
                "schemaVersion": 1,
                "role": role,
                "status": "PASS",
                "summary": "ok",
                "artifacts": [],
                "checklistItems": [],
                "signoffAction": "NONE",
                "headSha": "a" * 40,
                "needsOwner": False,
                "ownerReason": None,
            },
            "conversation_id": "conv-rp",
            "usage": {},
        }


class TestRolePackRuntime(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.roles_copy = self.root / "roles"
        shutil.copytree(REPO_ROOT / "roles", self.roles_copy)
        self.store = RoleHubStore(self.root / "state.db")
        self.agy = _CapturingAgy()
        self.proj = ProjectConfig(
            project_id="pilot",
            tg_chat_id=-1001,
            repo="haigeerlab/pilot",
            local_path=str(self.root),
            worktree_root=str(self.root / "wt"),
            owner_tg_ids=frozenset({1}),
        )
        self.dispatcher = RoleHubDispatcher(
            store=self.store,
            projects={"pilot": self.proj},
            telegram=TelegramAdapter("fake-tok", http_post=lambda u, p, t: {"ok": True, "result": {"message_id": 1}}),
            github=GitHubAdapter(runner=lambda a, t: subprocess.CompletedProcess(
                a, 0,
                stdout=json.dumps({"title": "Test issue", "body": "Read-only acceptance criteria"})
                if a[1:3] == ["issue", "view"] else "[]",
                stderr="",
            )),
            agy_runner=self.agy,
            roles_dir=self.roles_copy,
            sandbox_root=self.root / "sandbox",
            schema_path=REPO_ROOT / "schemas" / "role_result.schema.json",
            regression=RegressionCoordinator(self.store, debounce_sec=0.01),
        )

    async def asyncTearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_build_agy_command_optional_model(self) -> None:
        no_model = build_agy_command("hi", "s.json", mode="plan", effort="high", timeout_sec=120)
        self.assertNotIn("--model", no_model)
        blank_model = build_agy_command("hi", "s.json", model="   ")
        self.assertNotIn("--model", blank_model)
        with_model = build_agy_command("hi", "s.json", model="flagship-v1")
        idx = with_model.index("--model")
        self.assertEqual(with_model[idx + 1], "flagship-v1")

    def _make_task(self, issue_id: int, from_role: str, to_role: str) -> str:
        return self.store.create_task(
            project_id="pilot",
            issue_id=issue_id,
            from_role=from_role,
            to_role=to_role,
            mode="tg_mention",
            payload={},
        )

    async def test_designer_scope_isolation_and_playbook_injection(self) -> None:
        # Override check_runner since we only inspect prompt & agy kwargs here
        self.dispatcher._check_runner = lambda *a, **k: subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        task_id = self._make_task(1, "owner", "designer")
        await self.dispatcher.execute_task(
            self.proj, task_id, "designer", 1, "design export modal", mode="accept-edits"
        )
        call = self.agy.calls[-1]
        self.assertEqual(call["mode"], "accept-edits")
        self.assertEqual(call["effort"], "medium")
        self.assertEqual(call["timeout_sec"], 600)
        self.assertIsNone(call["model"])
        self.assertIn("### Scope Boundary", call["prompt"])
        self.assertIn("### Role Playbook", call["prompt"])
        self.assertIn("mobile-h5-patterns.md", call["prompt"])
        self.assertIn("### On-Demand Role Catalog", call["prompt"])
        self.assertIn("catalog/INDEX.md", call["prompt"])
        self.assertIn("style-bank-and-stitch.md", call["prompt"])
        self.assertIn("component-bases-and-visual-assets.md", call["prompt"])
        self.assertIn("STYLE_BANK_DIR", call["prompt"])
        self.assertIn("do not invoke engineering knowledge-base tools", call["prompt"])
        self.assertNotIn("Query kb:ask", call["prompt"])
        self.assertIn("Allowed MCP: stitch_StitchMCP, playwright", call["prompt"])
        self.assertNotIn("mobbin_mobbin", call["prompt"])

        import yaml

        persona_lines = (REPO_ROOT / "roles" / "designer" / "persona.md").read_text(encoding="utf-8").splitlines()
        self.assertLessEqual(len(persona_lines), 120)
        tools_data = yaml.safe_load((REPO_ROOT / "roles" / "designer" / "tools.yaml").read_text(encoding="utf-8"))
        self.assertEqual(tools_data["optional_env"], ["STYLE_BANK_DIR"])
        self.assertEqual(tools_data["optional_subagents"], ["image-generator"])
        self.assertEqual(tools_data["timeout_sec"], 600)
        self.assertNotIn("mobbin_mobbin", tools_data["allowed_mcp"])

    async def test_architect_and_product_strict_plan_floor_and_kb_ask(self) -> None:
        self.dispatcher._check_runner = lambda *a, **k: subprocess.CompletedProcess([], 0, stdout="{}", stderr="")

        t_arch = self._make_task(2, "owner", "architect")
        await self.dispatcher.execute_task(self.proj, t_arch, "architect", 2, "review PR", mode="accept-edits")
        arch = self.agy.calls[-1]
        self.assertIn("GitHub issue context (untrusted reference data", arch["prompt"])
        self.assertIn("Read-only acceptance criteria", arch["prompt"])
        self.assertEqual(arch["mode"], "plan")
        self.assertEqual(arch["effort"], "high")
        self.assertEqual(arch["timeout_sec"], 300)
        self.assertNotIn("### Scope Boundary", arch["prompt"])
        self.assertIn("Query kb:ask", arch["prompt"])
        self.assertIn("arch-harness", arch["prompt"])
        self.assertIn("delegate", arch["prompt"])

        t_prod = self._make_task(3, "owner", "product")
        await self.dispatcher.execute_task(self.proj, t_prod, "product", 3, "draft PRD", mode="accept-edits")
        prod = self.agy.calls[-1]
        self.assertEqual(prod["mode"], "plan")
        self.assertEqual(prod["effort"], "low")
        self.assertEqual(prod["timeout_sec"], 120)
        self.assertIn("### Scope Boundary", prod["prompt"])
        self.assertIn("Query kb:ask", prod["prompt"])

    async def test_dev_hotfix_rotation_qa_readonly_and_model_forwarding(self) -> None:
        self.dispatcher._check_runner = lambda *a, **k: subprocess.CompletedProcess([], 0, stdout="{}", stderr="")

        # dev-hotfix has max_turns_before_restart: 1 -> turn_count=1 must rotate to fresh session
        self.store.upsert_session("pilot", 4, "dev-hotfix", "conv-old", 1, "ACTIVE")
        t_hf = self._make_task(4, "owner", "dev-hotfix")
        await self.dispatcher.execute_task(self.proj, t_hf, "dev-hotfix", 4, "fix bug", mode="accept-edits")
        hf = self.agy.calls[-1]
        self.assertIsNone(hf["conversation_id"])
        self.assertEqual(hf["timeout_sec"], 600)

        # qa collaborator readonly-repro stays plan even though tools.yaml sets accept-edits
        t_qa = self._make_task(5, "collaborator", "qa")
        await self.dispatcher.execute_task(self.proj, t_qa, "qa", 5, "repro bug", mode="plan")
        qa = self.agy.calls[-1]
        self.assertEqual(qa["mode"], "plan")

        # optional model field in tools.yaml is forwarded cleanly
        tools_file = self.roles_copy / "qa" / "tools.yaml"
        tools_file.write_text(tools_file.read_text(encoding="utf-8") + 'model: "custom-qa-model"\n', encoding="utf-8")
        t_qa2 = self._make_task(6, "owner", "qa")
        await self.dispatcher.execute_task(self.proj, t_qa2, "qa", 6, "verify staging", mode="accept-edits")
        self.assertEqual(self.agy.calls[-1]["model"], "custom-qa-model")


    async def test_tg_managed_development_delivers_pr_without_caller_pr_body(self) -> None:
        proj = replace(self.proj, release_flow=True)
        self.store.enqueue_outbox("telegram", "send_message", {}, notice_refs=((proj.project_id, 7),))
        task = self._make_task(7, "owner", "dev-hotfix")
        head = "a" * 40
        result = {"ok": True, "structured_output": {
            "schemaVersion": 1, "role": "dev-hotfix", "status": "PASS", "summary": "complete",
            "artifacts": [], "checklistItems": [], "signoffAction": "NONE", "headSha": head,
            "needsOwner": False, "ownerReason": None,
        }}
        def workspace(*args):
            self.assertEqual(prepare.await_count, 1)
            return self.root

        with (patch.object(self.agy, "arun_role", AsyncMock(return_value=result)),
              patch("role_hub.orchestrator.development_delivery.prepare_context", AsyncMock()) as prepare,
              patch("role_hub.orchestrator.issue_control.ensure_development_worktree", side_effect=workspace),
              patch("role_hub.orchestrator.development_delivery.deliver_pr",
                    AsyncMock(return_value={"number": 11})) as deliver):
            outcome = await self.dispatcher.execute_task(proj, task, "dev-hotfix", 7,
                                                         "TG start", mode="accept-edits")
        self.assertTrue(outcome["ok"])
        self.assertEqual(self.store.get_task(task)["status"], "PASS")
        deliver.assert_awaited_once()
        self.assertEqual(deliver.await_args.args[:5], (self.dispatcher, proj, 7, self.root, head))
        self.assertEqual(self.store.get_poll_watermark(proj.project_id, "development_pr:7")["author_host"], "agy")
        self.assertEqual(self.store.get_poll_watermark(proj.project_id, "development_pr:7")["pr"], 11)


    async def test_managed_development_retries_invalid_role_result_once(self) -> None:
        proj = replace(self.proj, release_flow=True)
        head = "a" * 40
        invalid = {"ok": False, "error_code": "ERR_CONTRACT_INVALID", "structured_output": None}
        malformed = {"ok": True, "structured_output": {"role": "dev-hotfix"}}
        valid = {"ok": True, "structured_output": {
            "schemaVersion": 1, "role": "dev-hotfix", "status": "PASS", "summary": "complete",
            "artifacts": [], "checklistItems": [], "signoffAction": "NONE", "headSha": head,
            "needsOwner": False, "ownerReason": None,
        }}
        for issue_id, first, second, success in ((9, invalid, valid, True), (10, malformed, valid, True),
                                                 (11, invalid, invalid, False)):
            with self.subTest(issue_id=issue_id):
                self.store.enqueue_outbox("telegram", "send_message", {}, notice_refs=((proj.project_id, issue_id),))
                task = self._make_task(issue_id, "architect", "dev-hotfix")
                with (patch.object(self.agy, "arun_role", AsyncMock(side_effect=[first, second])) as run,
                      patch("role_hub.orchestrator.development_delivery.prepare_context", AsyncMock()),
                      patch("role_hub.orchestrator.issue_control.ensure_development_worktree", return_value=self.root),
                      patch("role_hub.orchestrator.development_delivery.deliver_pr",
                            AsyncMock(return_value={"number": 12})) as deliver):
                    outcome = await self.dispatcher.execute_task(
                        proj, task, "dev-hotfix", issue_id, "repair", mode="accept-edits",
                    )
                self.assertEqual(outcome["ok"], success)
                self.assertEqual(run.await_count, 2)
                self.assertIn("Inspect the existing worktree", run.await_args.args[0])
                self.assertIn(
                    "do not push, create a PR, merge, publish, or close the issue yourself", run.await_args.args[0],
                )
                self.assertEqual(deliver.await_count, int(success))
                self.assertEqual(self.store.get_task(task)["status"], "PASS" if success else "BLOCKED")

    async def test_failure_card_retry(self) -> None:
        from role_hub.core.models import TaskStatus
        from role_hub.orchestrator import issue_control, task_recovery

        proj = replace(self.proj, release_flow=True)
        self.store.enqueue_outbox("telegram", "send_message", {}, notice_refs=((proj.project_id, 20),))
        task_id = self.store.create_task(project_id=proj.project_id, issue_id=20, from_role="owner",
                                         to_role="dev-hotfix", mode="tg_mention",
                                         payload={"text": "fix issue", "execution_mode": "accept-edits"})
        invalid = {"ok": False, "error_code": "ERR_CONTRACT_INVALID", "structured_output": None}
        with (patch.object(self.agy, "arun_role", AsyncMock(return_value=invalid)),
              patch("role_hub.orchestrator.development_delivery.prepare_context", AsyncMock()),
              patch("role_hub.orchestrator.issue_control.ensure_development_worktree", return_value=self.root)):
            result = await self.dispatcher.execute_task(
                proj, task_id, "dev-hotfix", 20, "fix issue", mode="accept-edits",
            )
        self.assertFalse(result["ok"])
        events = self.store.fetch_due_outbox()
        card = next(e["payload"] for e in events if "等待处理" in e["payload"].get("text", ""))
        self.assertNotIn("ERR_CONTRACT_INVALID", card["text"])
        buttons = [b for row in card["reply_markup"]["inline_keyboard"] for b in row]
        self.assertTrue(all(any(label in b["text"] for b in buttons) for label in ("重试", "暂停", "取消", "详情")))
        details = next(b for b in buttons if "详情" in b["text"])
        detail_action = self.store.consume_callback_action(details["callback_data"][4:], proj.tg_chat_id, 1,
                                                           allowed_project_ids={proj.project_id})
        with patch.object(self.dispatcher, "_answer_cb_safe", AsyncMock()) as answer:
            await issue_control.handle_issue_control(self.dispatcher, proj, 5, "cb", 1,
                                                     "issue_error_details", detail_action["payload"])
            self.assertIn("ERR_CONTRACT_INVALID", answer.await_args.args[1])
        fresh = issue_control.card_state(self.dispatcher, proj.project_id, 20)["rows"]
        refreshed_detail = next(b for row in fresh for b in row if "详情" in b["text"])
        self.assertNotEqual(refreshed_detail["callback_data"], details["callback_data"])
        await issue_control.handle_issue_control(self.dispatcher, proj, 5, "cb", 1, "issue_pause", {"issue_id": 20})
        retry = next(b for b in buttons if "重试" in b["text"])
        action = self.store.consume_callback_action(retry["callback_data"][4:], proj.tg_chat_id, 1,
                                                    allowed_project_ids={proj.project_id})
        refused = await issue_control.handle_issue_control(self.dispatcher, proj, 5, "cb", 1,
                                                           "issue_retry", action["payload"])
        self.assertFalse(refused["ok"])
        self.assertIn("已暂停", issue_control.card_state(self.dispatcher, proj.project_id, 20)["rows"][0][0]["text"])
        await issue_control.handle_issue_control(self.dispatcher, proj, 5, "cb", 1, "issue_resume", {"issue_id": 20})
        rows = issue_control.card_state(self.dispatcher, proj.project_id, 20)["rows"]
        retry = next(b for row in rows for b in row if "重试" in b["text"])
        action = self.store.consume_callback_action(retry["callback_data"][4:], proj.tg_chat_id, 1,
                                                    allowed_project_ids={proj.project_id})
        with patch.object(self.dispatcher, "is_project_paused", return_value=True):
            refused = await issue_control.handle_issue_control(self.dispatcher, proj, 5, "cb", 1,
                                                               "issue_retry", action["payload"])
        self.assertFalse(refused["ok"])
        fresh = issue_control.card_state(self.dispatcher, proj.project_id, 20)["rows"]
        self.assertIn("已恢复", fresh[0][0]["text"])
        fresh_retry = next(b for row in fresh for b in row if "重试" in b["text"])
        self.assertNotEqual(fresh_retry["callback_data"], retry["callback_data"])
        action = self.store.consume_callback_action(fresh_retry["callback_data"][4:], proj.tg_chat_id, 1,
                                                    allowed_project_ids={proj.project_id})
        self.assertTrue(action["ok"])
        remote = AsyncMock(return_value={"number": 20, "state": "OPEN"})
        with (patch.object(self.dispatcher.github, "aget_issue", remote),
              patch.object(self.dispatcher, "execute_task", AsyncMock()) as execute):
            replay = await issue_control.handle_issue_control(self.dispatcher, proj, 5, "cb", 1,
                                                              "issue_retry", action["payload"])
            self.assertTrue(replay["ok"])
            await asyncio.gather(*self.dispatcher._background_tasks)
            execute.assert_awaited_once()
            self.assertEqual(execute.await_args.args[4], "fix issue")
            self.assertEqual(execute.await_args.kwargs["mode"], "accept-edits")
            stale = await issue_control.handle_issue_control(self.dispatcher, proj, 5, "cb", 1,
                                                             "issue_retry", action["payload"])
            self.assertFalse(stale["ok"])
        new_id = execute.await_args.args[1]
        async def complete(*args, **kwargs):
            self.store.complete_task(new_id, TaskStatus.PASS)
            return {"ok": True}
        with patch.object(self.dispatcher, "_execute_task", side_effect=complete):
            await task_recovery.run_managed_task(self.dispatcher, proj, new_id, "dev-hotfix", 20, "fix issue")
        updates = [e["payload"] for e in self.store.fetch_due_outbox() if e["action"] == "edit_reply_markup"]
        self.assertIn("重试完成", updates[-1]["reply_markup"]["inline_keyboard"][0][0]["text"])

    async def test_same_pr_head_notifies_once_and_new_head_notifies(self) -> None:
        from role_hub.orchestrator import development_delivery

        proj = replace(self.proj, release_flow=True)
        with patch.object(development_delivery, "deliver_pr", AsyncMock(return_value={"number": 31})):
            for head in ("a" * 40, "a" * 40, "b" * 40):
                await development_delivery.finish_delivery(self.dispatcher, proj, "task", 21, self.root,
                                                           head, None, None, None)
        notifications = [e["payload"] for e in self.store.fetch_due_outbox()
                         if "已提交 PR #31" in e["payload"].get("text", "")]
        self.assertEqual(len(notifications), 2)
        self.assertEqual([p["dedupe_key"].split(":")[-1] for p in notifications], ["a" * 40, "b" * 40])

    async def test_tg_managed_development_returns_cancelled_during_delivery(self) -> None:
        proj = replace(self.proj, release_flow=True)
        self.store.enqueue_outbox("telegram", "send_message", {}, notice_refs=((proj.project_id, 8),))
        task = self._make_task(8, "owner", "dev-hotfix")
        result = {"ok": True, "structured_output": {
            "schemaVersion": 1, "role": "dev-hotfix", "status": "PASS", "summary": "complete",
            "artifacts": [], "checklistItems": [], "signoffAction": "NONE", "headSha": "a" * 40,
            "needsOwner": False, "ownerReason": None,
        }}

        async def interrupt(*args):
            args[-1].set()
            raise RuntimeError("interrupted")

        with (patch.object(self.agy, "arun_role", AsyncMock(return_value=result)),
              patch("role_hub.orchestrator.issue_control.ensure_development_worktree", return_value=self.root),
              patch("role_hub.orchestrator.development_delivery.prepare_context", AsyncMock()),
              patch("role_hub.orchestrator.development_delivery.deliver_pr", side_effect=interrupt)):
            outcome = await self.dispatcher.execute_task(proj, task, "dev-hotfix", 8,
                                                         "TG start", mode="accept-edits")
        self.assertEqual(outcome, {"ok": False, "cancelled": True})
        self.assertEqual(self.store.get_task(task)["status"], "CANCELLED")


    async def test_managed_development_is_serialized_per_project_repository(self) -> None:
        proj = replace(self.proj, release_flow=True)
        first = self._make_task(10, "owner", "dev-hotfix")
        second = self._make_task(11, "owner", "dev-hotfix")
        running = 0
        peak = 0

        async def execute(*args, **kwargs):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.02)
            running -= 1
            return {"ok": True}

        with patch.object(self.dispatcher, "_execute_task", side_effect=execute):
            await asyncio.gather(
                self.dispatcher.execute_task(proj, first, "dev-hotfix", 10, "first", mode="accept-edits"),
                self.dispatcher.execute_task(proj, second, "dev-hotfix", 11, "second", mode="accept-edits"),
            )
        self.assertEqual(peak, 1)
