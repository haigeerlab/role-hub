"""T4 callback errors must leave a clear receipt and never enqueue approval."""

from __future__ import annotations

import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from role_hub.orchestrator.t4_approval import handle_approve_t4


class TestT4ApprovalFailure(unittest.IsolatedAsyncioTestCase):
    async def test_unavailable_targets_and_lookup_errors_leave_terminal_markup(self) -> None:
        passed_pr = {
            "number": 175,
            "headRefOid": "a" * 40,
            "baseRefName": "main",
            "statusCheckRollup": [{"context": "autopilot/t4-guard", "state": "SUCCESS"}],
        }
        cases = (
            ([], None, "PR 已关闭或不可见", "已关闭或不可见"),
            ([passed_pr], None, "当前无待处理 T4 审批", "当前没有待处理 T4 审批"),
            ([], RuntimeError("network error"), "查询失败 · 未提交", "审批未提交"),
            ([], subprocess.TimeoutExpired("gh", 30), "查询失败 · 未提交", "审批未提交"),
        )
        for prs, error, label, toast in cases:
            with self.subTest(label=label, error=error):
                dispatcher = SimpleNamespace(
                    github=SimpleNamespace(alist_open_prs_with_status=AsyncMock(return_value=prs, side_effect=error)),
                    store=Mock(),
                    _answer_cb_safe=AsyncMock(),
                )
                proj = SimpleNamespace(project_id="role-hub", repo="haigeerlab/role-hub")
                result = await handle_approve_t4(
                    dispatcher, proj, -100999, 1, "callback",
                    {"pr_number": 175, "head_sha": "a" * 40, "base_ref": "main"},
                )
                self.assertFalse(result["ok"])
                dispatcher.store.enqueue_outbox.assert_called_once()
                target, action, payload = dispatcher.store.enqueue_outbox.call_args.args
                self.assertEqual((target, action), ("telegram", "edit_reply_markup"))
                self.assertIn(label, payload["reply_markup"]["inline_keyboard"][0][0]["text"])
                self.assertIn(toast, dispatcher._answer_cb_safe.call_args.args[1])
                self.assertTrue(dispatcher._answer_cb_safe.call_args.kwargs["show_alert"])
