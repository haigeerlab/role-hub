"""Tests for active PR fast polling and verified transient AGY preflight retry."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from role_hub.adapters.architecture_review import _is_verified_transient_preflight
from role_hub.adapters.store import RoleHubStore
from role_hub.cli.daemon import PrPollCoordinator
from role_hub.orchestrator import architecture_review


class TestTransientPreflightDetection(unittest.TestCase):
    def _write_report(self, root: Path, name: str, payload: dict[str, object]) -> Path:
        reports = root / "delegate-review"
        reports.mkdir(parents=True, exist_ok=True)
        path = reports / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_accepts_verified_probe_timeout_report(self) -> None:
        base, head = "a" * 40, "b" * 40
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_report(
                Path(tmp),
                "ok.report.json",
                {
                    "backend": "agy",
                    "execution_status": "conditions_missing",
                    "backend_started": False,
                    "scope": {"baseline": {"from": base, "to": head}},
                    "diagnostics": ["agy_preflight_failed", "agy_version_probe_timeout"],
                },
            )
            stdout = json.dumps({"execution_status": "conditions_missing", "report_path": str(path)})
            with patch("role_hub.adapters.architecture_review.tempfile.gettempdir", return_value=tmp):
                self.assertTrue(_is_verified_transient_preflight(stdout, base, head))

    def test_rejects_unverified_or_non_timeout_reports(self) -> None:
        base, head = "a" * 40, "b" * 40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            valid = {
                "backend": "agy",
                "execution_status": "conditions_missing",
                "backend_started": False,
                "scope": {"baseline": {"from": base, "to": head}},
                "diagnostics": ["agy_preflight_failed", "agy_help_probe_timeout"],
            }
            cases = [
                ("missing_report_path", json.dumps({"execution_status": "conditions_missing"})),
                ("non_json", "not json"),
                (
                    "backend_started_true",
                    json.dumps(
                        {
                            "report_path": str(
                                self._write_report(
                                    root,
                                    "started.report.json",
                                    {**valid, "backend_started": True},
                                )
                            )
                        }
                    ),
                ),
                (
                    "baseline_mismatch",
                    json.dumps(
                        {
                            "report_path": str(
                                self._write_report(
                                    root,
                                    "base.report.json",
                                    {**valid, "scope": {"baseline": {"from": "c" * 40, "to": head}}},
                                )
                            )
                        }
                    ),
                ),
                (
                    "wrong_diagnostic",
                    json.dumps(
                        {
                            "report_path": str(
                                self._write_report(
                                    root,
                                    "diag.report.json",
                                    {**valid, "diagnostics": ["agy_cli_missing"]},
                                )
                            )
                        }
                    ),
                ),
            ]
            target = self._write_report(root, "real.report.json", valid)
            link = root / "delegate-review" / "link.report.json"
            link.symlink_to(target)
            cases.append(("symlink", json.dumps({"report_path": str(link)})))
            with patch("role_hub.adapters.architecture_review.tempfile.gettempdir", return_value=tmp):
                for label, stdout in cases:
                    with self.subTest(case=label):
                        self.assertFalse(_is_verified_transient_preflight(stdout, base, head))


class TestArchitectureReviewRetryPolicy(unittest.IsolatedAsyncioTestCase):
    def _make_dispatcher(self, store: RoleHubStore, *, with_wakeup: bool = True) -> SimpleNamespace:
        ns = SimpleNamespace(
            store=store,
            _architecture_review_lock=asyncio.Lock(),
            _architecture_review_inflight=set(),
            _background_tasks=set(),
            _enqueue_tg_alert=Mock(),
        )
        if with_wakeup:
            ns._pr_poll_wakeup_projects = set()
        return ns

    async def test_transient_backoff_silent_until_exhausted_and_branch_reset(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RoleHubStore(Path(tmp.name) / "state.db")
        self.addCleanup(store.close)
        d = self._make_dispatcher(store, with_wakeup=True)
        proj = SimpleNamespace(project_id="demo", repo="owner/demo", local_path=tmp.name)
        base, head = "a" * 40, "b" * 40
        raw = {
            "number": 10,
            "state": "OPEN",
            "isCrossRepository": False,
            "baseRefOid": base,
            "headRefOid": head,
            "baseRefName": "main",
        }
        now = [1000.0]
        transient_res = {"state": "failed", "reason": "AGY preflight probe timeout", "transient": True}
        with (
            patch.object(architecture_review, "review_pr", return_value=transient_res) as review,
            patch("role_hub.orchestrator.architecture_review.time.time", side_effect=lambda: now[0]),
        ):
            for idx, expected_cooldown in enumerate((30, 60, 120), start=1):
                architecture_review.request_review(d, proj, raw)
                await asyncio.gather(*d._background_tasks)
                self.assertEqual(review.call_count, idx)
                self.assertEqual(d._enqueue_tg_alert.call_count, 0)
                now[0] += expected_cooldown - 1
                architecture_review.request_review(d, proj, raw)
                self.assertFalse(d._background_tasks)
                now[0] += 1
            architecture_review.request_review(d, proj, raw)
            await asyncio.gather(*d._background_tasks)
            self.assertEqual(review.call_count, 4)
            self.assertEqual(d._enqueue_tg_alert.call_count, 1)
            now[0] += 600
            architecture_review.request_review(d, proj, raw)
            self.assertFalse(d._background_tasks)

            # Switching base branch resets counters for the new target.
            other_branch_raw = {**raw, "baseRefName": "release"}
            architecture_review.request_review(d, proj, other_branch_raw)
            await asyncio.gather(*d._background_tasks)
            self.assertEqual(review.call_count, 5)
            wm = store.get_poll_watermark("demo", "pr_arch_review:10")
            self.assertEqual((wm["attempts"], wm["transient_attempts"], wm["branch"]), (0, 1, "release"))

    async def test_mixed_failures_stop_when_either_cap_reached_and_wakeup_is_safe(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RoleHubStore(Path(tmp.name) / "state.db")
        self.addCleanup(store.close)
        d = self._make_dispatcher(store, with_wakeup=False)
        proj = SimpleNamespace(project_id="demo", repo="owner/demo", local_path=tmp.name)
        base, head = "a" * 40, "b" * 40
        raw = {
            "number": 11,
            "state": "OPEN",
            "isCrossRepository": False,
            "baseRefOid": base,
            "headRefOid": head,
            "baseRefName": "main",
        }
        now = [1000.0]
        seq = [
            {"state": "failed", "reason": "AGY review unavailable"},
            {"state": "failed", "reason": "AGY preflight probe timeout", "transient": True},
            {"state": "failed", "reason": "AGY review unavailable"},
        ]
        with (
            patch.object(architecture_review, "review_pr", side_effect=seq) as review,
            patch("role_hub.orchestrator.architecture_review.time.time", side_effect=lambda: now[0]),
        ):
            architecture_review.request_review(d, proj, raw)
            await asyncio.gather(*d._background_tasks)
            now[0] += 300
            architecture_review.request_review(d, proj, raw)
            await asyncio.gather(*d._background_tasks)
            now[0] += 30
            architecture_review.request_review(d, proj, raw)
            await asyncio.gather(*d._background_tasks)
            self.assertEqual(review.call_count, 3)
            now[0] += 600
            architecture_review.request_review(d, proj, raw)
            self.assertFalse(d._background_tasks)

        d_wake = self._make_dispatcher(store, with_wakeup=True)
        passed = {
            "state": "passed",
            "blocking": 0,
            "reviewed": 1,
            "suggestions": 0,
            "findings": [],
            "changed_paths": ["a.py"],
            "mode": "full",
        }
        with patch.object(architecture_review, "review_pr", return_value=passed):
            architecture_review.request_review(d_wake, proj, {**raw, "number": 12})
            await asyncio.gather(*d_wake._background_tasks)
        self.assertIn("demo", d_wake._pr_poll_wakeup_projects)


class TestPrPollCoordinator(unittest.IsolatedAsyncioTestCase):
    def _proj(self, pid: str, *, enabled: bool = True) -> SimpleNamespace:
        return SimpleNamespace(
            project_id=pid,
            repo=f"owner/{pid}",
            tg_chat_id=-100,
            pr_approvals=SimpleNamespace(enabled=enabled),
        )

    async def test_dual_cadence_error_retention_and_wakeup(self) -> None:
        now = [100.0]
        pr_map: dict[str, list[dict[str, object]] | Exception] = {
            "owner/alpha": [{"number": 1}],
            "owner/beta": [],
        }

        async def fetch(repo: str, limit: int = 50) -> list[dict[str, object]]:
            del limit
            val = pr_map[repo]
            if isinstance(val, Exception):
                raise val
            return val

        dispatcher = SimpleNamespace(github=SimpleNamespace(alist_open_prs_with_status=AsyncMock(side_effect=fetch)))
        scheduler = SimpleNamespace(
            tick_release_poll=AsyncMock(),
            tick_new_issue_poll=AsyncMock(),
            tick_daily_patrol=AsyncMock(),
            tick_pr_approval_poll=AsyncMock(),
            tick_assets_dashboard=AsyncMock(),
            tick_active_dashboard=AsyncMock(),
        )
        projects = {"alpha": self._proj("alpha"), "beta": self._proj("beta")}
        coord = PrPollCoordinator(
            dispatcher,
            scheduler,
            projects,
            slow_interval_sec=120.0,
            fast_interval_sec=20.0,
            clock=lambda: now[0],
        )

        with patch("role_hub.cli.daemon.release_authorization.tick", AsyncMock()):
            self.assertEqual(await coord.run_tick(), "slow")
            self.assertEqual(coord.active_pr_projects, {"alpha"})
            # Immediately after slow poll, fast poll does not double-fetch.
            self.assertEqual(await coord.run_tick(), "idle")

            # After 20s only active project 'alpha' is fast-polled.
            now[0] += 20.0
            scheduler.tick_pr_approval_poll.reset_mock()
            self.assertEqual(await coord.run_tick(), "fast")
            polled = [c.args[0].project_id for c in scheduler.tick_pr_approval_poll.call_args_list]
            self.assertEqual(polled, ["alpha"])

            # Wakeup triggers immediate fast poll even before 20s elapses and includes 'beta'.
            now[0] += 2.0
            dispatcher._pr_poll_wakeup_projects.add("beta")
            scheduler.tick_pr_approval_poll.reset_mock()
            self.assertEqual(await coord.run_tick(), "fast")
            polled = [c.args[0].project_id for c in scheduler.tick_pr_approval_poll.call_args_list]
            self.assertEqual(polled, ["alpha", "beta"])

            # Transient fetch error during slow poll keeps 'alpha' in active_pr_projects.
            now[0] += 130.0
            pr_map["owner/alpha"] = RuntimeError("github reset")
            self.assertEqual(await coord.run_tick(), "slow")
            self.assertIn("alpha", coord.active_pr_projects)

            # Fast poll seeing empty list removes 'alpha'; idle produces zero calls.
            pr_map["owner/alpha"] = []
            now[0] += 20.0
            self.assertEqual(await coord.run_tick(), "fast")
            self.assertEqual(coord.active_pr_projects, set())
            now[0] += 20.0
            scheduler.tick_pr_approval_poll.reset_mock()
            self.assertEqual(await coord.run_tick(), "idle")
            scheduler.tick_pr_approval_poll.assert_not_awaited()

            # Failed fast fetch on a newly woken inactive project retains it for next fast interval (no drop/hot-loop).
            pr_map["owner/beta"] = RuntimeError("transient error")
            dispatcher._pr_poll_wakeup_projects.add("beta")
            self.assertEqual(await coord.run_tick(), "fast")
            self.assertIn("beta", coord.active_pr_projects)
            self.assertEqual(await coord.run_tick(), "idle")
            pr_map["owner/beta"] = []
            now[0] += 20.0
            self.assertEqual(await coord.run_tick(), "fast")
            self.assertEqual(coord.active_pr_projects, set())
