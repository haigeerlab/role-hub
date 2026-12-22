"""Only matching, complete AGY review evidence may enable a plugin approval."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from role_hub.adapters.architecture_review import _review_summary
from role_hub.orchestrator.architecture_review import approval_review_passed
from role_hub.orchestrator.dispatcher import ProjectConfig


class TestArchitectureReview(unittest.TestCase):
    def test_summary_rejects_incomplete_blocking_or_stale_evidence(self) -> None:
        base, head = "a" * 40, "b" * 40
        with tempfile.TemporaryDirectory() as tmp:
            reports = Path(tmp) / "delegate-review"
            reports.mkdir()
            report_path = reports / "test.report.json"
            report = {
                "backend": "agy", "execution_status": "completed", "review_outcome": "no_findings_in_scope",
                "scope": {"baseline": {"from": base, "to": head}, "fingerprint": {"paths": ["a.py"]}},
                "reviewed": ["a.py"], "unreviewed": [], "findings": [],
            }
            summary = {"backend": "agy", "execution_status": "completed", "review_outcome": "no_findings_in_scope",
                       "report_path": str(report_path), "counts": {"blocking": 0, "other": 0}}
            with patch("role_hub.adapters.architecture_review.tempfile.gettempdir", return_value=tmp):
                report_path.write_text(json.dumps(report), encoding="utf-8")
                self.assertEqual(_review_summary(summary, base, head)["state"], "passed")
                self.assertEqual(_review_summary(summary, base, "c" * 40)["state"], "failed")
                report_path.write_text(json.dumps({**report, "unreviewed": ["b.py"]}), encoding="utf-8")
                self.assertEqual(_review_summary(summary, base, head)["state"], "failed")
                report_path.write_text(json.dumps({**report, "review_outcome": "findings",
                                                   "findings": [{"severity": "blocking"}]}), encoding="utf-8")
                blocked = {**summary, "review_outcome": "findings", "counts": {"blocking": 1, "other": 0}}
                self.assertEqual(_review_summary(blocked, base, head)["state"], "blocked")

    def test_live_base_or_head_change_invalidates_approval(self) -> None:
        base, head = "a" * 40, "b" * 40
        proj = ProjectConfig("plugin", -100, "owner/plugin", "/tmp", "/tmp", release_flow=True)
        evidence = {"state": "passed", "base": base, "head": head, "branch": "main"}
        store = Mock()
        store.get_poll_watermark.return_value = evidence
        dispatcher = SimpleNamespace(store=store)
        raw = {"number": 1, "baseRefOid": base, "headRefOid": head, "baseRefName": "main"}
        self.assertTrue(approval_review_passed(dispatcher, proj, raw))
        for change in ({"baseRefOid": "c" * 40}, {"headRefOid": "c" * 40}, {"baseRefName": "dev"}):
            self.assertFalse(approval_review_passed(dispatcher, proj, {**raw, **change}))
        store.get_poll_watermark.return_value = {**evidence, "state": "blocked"}
        self.assertFalse(approval_review_passed(dispatcher, proj, raw))
