"""Adapter tests for GitHub label listing, idempotent creation, and project scope detection."""

from __future__ import annotations

import json
import subprocess
import unittest

from role_hub.adapters.github import GitHubAdapter


class TestGitHubLabels(unittest.TestCase):
    def test_check_auth_detects_project_scope(self) -> None:
        def runner_with(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                argv, 0, stdout="Token scopes: 'gist', 'project', 'repo'\n", stderr=""
            )

        def runner_without(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                argv, 0, stdout="Logged in as project-bot\nToken scopes: 'gist', 'repo'\n", stderr="missing project"
            )

        self.assertTrue(GitHubAdapter(runner=runner_with).check_auth()["has_project_scope"])
        self.assertFalse(GitHubAdapter(runner=runner_without).check_auth()["has_project_scope"])

    def test_ensure_labels_dry_run_and_create_only_missing(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            if argv[1:3] == ["label", "list"]:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps([{"name": "type:feature", "color": "000000", "description": "existing"}]),
                    stderr="",
                )
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        gh = GitHubAdapter(runner=fake_runner)
        specs = (
            {"name": "type:feature", "color": "1d76db", "description": "new"},
            {"name": "stage:prep", "color": "c5def5", "description": "prep"},
        )
        dry = gh.ensure_labels("org/repo", specs, dry_run=True)
        self.assertEqual(dry["missing"], ["stage:prep"])
        self.assertEqual(dry["created"], [])
        self.assertEqual(len(calls), 1)

        applied = gh.ensure_labels("org/repo", specs, dry_run=False)
        self.assertEqual(applied["created"], ["stage:prep"])
        create_calls = [c for c in calls if c[1:3] == ["label", "create"]]
        self.assertEqual(len(create_calls), 1)
        self.assertNotIn("--force", create_calls[0])
        self.assertEqual(create_calls[0][3], "stage:prep")
