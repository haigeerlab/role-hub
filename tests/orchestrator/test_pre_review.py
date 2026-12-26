"""Exercise the local pre-PR entry and the real poll/SQLite handoff without a model."""

import asyncio
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from role_hub.adapters import architecture_review as adapter
from role_hub.adapters.store import RoleHubStore
from role_hub.cli import doctor
from role_hub.orchestrator import architecture_review as reviews
from role_hub.orchestrator.project_config import load_projects_config

BASE, HEAD = "a" * 40, "b" * 40
PAIR = f"100644 100644 {'c' * 40} {'d' * 40}"
# Independent vector from Delegate's blob-pairs-v1, which interleaves each mode with its object ID.
DIGEST = "1b7f7bf2ec000e0d7dbf312753f5ea295eacf638dccd0e5608a07fc690953813"


class PreReviewTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        root = home / ".role-hub"
        root.mkdir()
        runner = home / ".gemini/config/plugins/delegate/scripts/delegate-exec.sh"
        runner.parent.mkdir(parents=True)
        runner.touch()
        config = root / "projects.yaml"
        config.write_text(json.dumps({"schemaVersion": 1, "projects": [
            {"project_id": "test", "tg_chat_id": -100, "repo": "org/test", "release_flow": True,
             "local_path": str(home), "worktree_root": str(home)}]}))
        self.proj = load_projects_config(config)["test"]
        self.store = RoleHubStore(root / "state.db")
        stack.callback(self.store.close)
        self.dispatcher = SimpleNamespace(store=self.store, _architecture_review_lock=asyncio.Lock(),
                                          _architecture_review_inflight=set(), _background_tasks=set(),
                                          _enqueue_tg_alert=Mock())
        self.pr = dict(number=7, state="OPEN", isCrossRepository=False, baseRefOid=BASE,
                       headRefOid=HEAD, baseRefName="main")
        self.path = home / "delegate-review/test.report.json"
        self.path.parent.mkdir()
        self.report = dict(
            schema_version=1, backend="agy", criteria="delivery-v2", execution_status="completed",
            backend_started=True, cleanup="confirmed", findings=[], recheck=None, reviewed=["src/a.py"], unreviewed=[],
            review_outcome="no_findings_in_scope", reviewer=dict(backend="agy", vendor="google", same_vendor=False),
            scope=dict(baseline={"mode": "commits", "from": BASE, "to": HEAD},
                       fingerprint=dict(algorithm="blob-pairs-v1", sha256=DIGEST, paths=["src/a.py"])),
        )
        stack.enter_context(patch.object(Path, "home", return_value=home))
        stack.enter_context(patch.object(adapter.tempfile, "gettempdir", return_value=str(home)))
        identity = {"origin_slug": "org/test", "main_repo_root": str(home)}
        stack.enter_context(patch.object(adapter, "inspect_git_repo_identity", return_value=(identity, None)))
        stack.enter_context(patch.object(adapter, "_git", side_effect=self.git))
        self.delegate = stack.enter_context(patch.object(adapter.subprocess, "run", side_effect=self.run_delegate))

    def git(self, repo, args):
        if args[0] == "diff":
            return f":{PAIR} M\0src/a.py\0" if "--raw" in args else "src/a.py\0"
        return {"merge-base": BASE, "ls-tree": "src\0", "cat-file": ""}[args[0]]

    def run_delegate(self, args, **kwargs):
        self.assertIn("review", args)
        self.path.write_text(json.dumps(self.report))
        summary = {k: self.report[k] for k in ("backend", "criteria", "execution_status", "review_outcome")}
        summary.update(report_path=str(self.path), counts={"blocking": len(self.report["findings"])})
        return subprocess.CompletedProcess(args, 0, json.dumps(summary), "")

    def register(self, *extra):
        argv = ["pre-review", "--project", "test", "--author-host", "codex", "--base", BASE, "--head", HEAD]
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            try:
                code = doctor.main(argv + list(extra))
            except SystemExit as exc:
                return exc.code
        self.output = out.getvalue()
        return code

    async def poll(self, **fields):
        raw = {**self.pr, **fields}
        for _ in range(3):
            reviews.request_review(self.dispatcher, self.proj, raw)
        await asyncio.gather(*self.dispatcher._background_tasks)
        return reviews.get_passed_review_evidence(self.dispatcher, self.proj, raw)

    async def test_registered_full_review_replaces_second_call_but_cannot_grant_t4(self):
        self.assertEqual(self.register(), 0)
        self.assertIn("--author-host", self.delegate.call_args.args[0])
        self.assertIsNone(self.store.get_poll_watermark("test", "pr_arch_review:7"))
        proof = await self.poll()
        self.assertTrue(proof["reused"])
        self.assertIsNone(proof["author_host"])
        self.assertFalse(proof["cross_vendor_verified"])
        self.assertEqual(proof["changed_paths"], ["src/a.py"])
        self.assertNotIn(str(self.path), reviews._receipt(proof))
        self.assertEqual(await self.poll(), proof)
        self.delegate.assert_called_once()

    async def test_missing_tampered_and_drifted_proof_fall_back_once(self):
        self.assertEqual(self.register(), 0)
        for number, change in enumerate(({"baseRefName": "other"}, {"baseRefOid": "e" * 40},
                                         {"headRefOid": "e" * 40}, {}, {}), 1):
            if number == 4:
                self.path.write_text(self.path.read_text() + " ")
            if number == 5:
                self.path.unlink()
            await self.poll(number=number, **change)
            self.assertEqual(self.delegate.call_count, number + 1)
        self.assertIsNone(await self.poll(isCrossRepository=True))
        self.assertEqual(self.delegate.call_count, 6)

    async def test_previous_block_always_takes_precedence(self):
        self.assertEqual(self.register(), 0)
        self.store.set_poll_watermark("test", "pr_arch_review:7", dict(
            state="blocked", base=BASE, head="e" * 40, branch="main", report_path="old.report.json"))
        with patch.object(reviews, "review_pr", return_value={"state": "failed"}) as review:
            self.assertIsNone(await self.poll())
            self.assertEqual(review.call_args.args[4]["state"], "blocked")

    async def test_author_mismatch_requires_fresh_review(self):
        self.assertEqual(self.register(), 0)
        with patch.object(reviews, "_author_host", return_value="claude-code"):
            await self.poll()
        self.assertEqual(self.delegate.call_count, 2)

    async def test_same_author_requires_trusted_delivery_and_matching_receipt(self):
        self.assertEqual(self.register(), 0)
        key = f"pre_review:{HEAD}"
        original = self.store.get_poll_watermark("test", key)
        with patch.object(reviews, "_author_host", return_value="codex"):
            proof = await self.poll()
            self.assertTrue(proof["reused"])
            self.assertTrue(proof["cross_vendor_verified"])
            self.delegate.assert_called_once()
            for number, change in enumerate(({"repo": "other/test"}, {"mode": "recheck"}, {"blocking": 1},
                                             {"report_sha256": "0" * 64}, {"state": "blocked"}), 2):
                self.store.set_poll_watermark("test", key, {**original, **change})
                proof = await self.poll(number=number)
                self.assertFalse(proof.get("reused"))
                self.assertEqual(self.delegate.call_count, number)

    async def test_a_failed_new_review_invalidates_an_old_pass(self):
        self.assertEqual(self.register(), 0)
        self.report.update(unreviewed=["missing"])
        self.assertEqual(self.register(), 1)
        self.assertFalse(self.store.get_poll_watermark("test", f"pre_review:{HEAD}"))
        self.assertIsNone(await self.poll())
        self.assertEqual(self.delegate.call_count, 3)

    def test_reject_imports_and_incomplete_evidence(self):
        self.assertEqual(self.register("--report", "arbitrary.json"), 2)
        self.delegate.assert_not_called()
        baseline = self.report
        for change in (
            {"findings": [{"severity": "blocking"}], "review_outcome": "findings"},
            {"criteria": "design-v1"}, {"unreviewed": ["missing"]}, {"recheck": {"items": []}},
            {"cleanup": "unverified"}, {"reviewer": {**baseline["reviewer"], "same_vendor": True}},
            {"scope": {**baseline["scope"], "fingerprint": {**baseline["scope"]["fingerprint"], "sha256": "0" * 64}}},
        ):
            with self.subTest(change=change):
                self.report = {**baseline, **change}
                self.assertEqual(self.register(), 1)
                self.assertFalse(self.store.get_poll_watermark("test", f"pre_review:{HEAD}"))
