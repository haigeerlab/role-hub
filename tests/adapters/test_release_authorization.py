"""Immutable release candidate evidence for the owner authorization card."""

from __future__ import annotations

import base64
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from role_hub.adapters import release_authorization
from role_hub.adapters.release_authorization import release_snapshot


class TestReleaseCandidate(unittest.TestCase):
    def test_version_main_ci_and_merge_pr_are_required(self) -> None:
        head = "a" * 40
        profile = {"version_file": "pyproject.toml", "driver": "human", "policy": "human"}
        contents = b'[project]\nname = "fixture"\nversion = "1.2.1"\n'
        published = [{"tagName": "v1.2.0", "isDraft": False, "isPrerelease": False}]
        prs = [{"number": 7, "state": "MERGED", "baseRefName": "main", "isCrossRepository": False,
                "mergeCommit": {"oid": head}, "statusCheckRollup": [{"context": "CI", "state": "SUCCESS"}]}]
        runs = [{"headSha": head, "status": "completed", "conclusion": "success"}]

        def run(args):
            if args[0] == "api" and "git/ref/" in args[1]:
                data = {"object": {"sha": head}}
            elif args[0] == "api":
                data = {"encoding": "base64", "size": len(contents), "content": base64.b64encode(contents).decode()}
            elif args[0] == "release":
                data = published
            elif args[0] == "pr":
                data = prs
            else:
                data = runs
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(data))

        first = release_snapshot(run, "owner/plugin", "main", profile)
        self.assertTrue(first["ci_green"])
        self.assertEqual((first["version"], first["head"], first["pr_number"]), ("1.2.1", head, 7))
        runs[0]["conclusion"] = "failure"
        self.assertFalse(release_snapshot(run, "owner/plugin", "main", profile)["ci_green"])
        prs[0]["isCrossRepository"] = True
        self.assertIsNone(release_snapshot(run, "owner/plugin", "main", profile))
        prs[0]["isCrossRepository"] = False
        published.append({"tagName": "v1.2.1", "isDraft": False, "isPrerelease": False})
        self.assertIsNone(release_snapshot(run, "owner/plugin", "main", profile))


    def test_release_sync_fast_forwards_only_exact_clean_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, bare, other = root / "repo", root / "remote.git", root / "other"
            repo.mkdir()

            def git(path, *args):
                return subprocess.run(["git", "-C", str(path), *args], check=True,
                                      capture_output=True, text=True).stdout.strip()

            git(repo, "init", "-b", "main")
            git(repo, "-c", "user.name=Tester", "-c", "user.email=tester@example.invalid",
                "commit", "--allow-empty", "-m", "initial")
            git(root, "init", "--bare", str(bare))
            git(repo, "push", str(bare), "main")
            git(repo, "remote", "add", "origin", "https://github.com/owner/plugin.git")
            git(root, "clone", "--branch", "main", str(bare), str(other))
            git(other, "-c", "user.name=Tester", "-c", "user.email=tester@example.invalid",
                "commit", "--allow-empty", "-m", "release")
            git(other, "push", "origin", "main")
            head = git(other, "rev-parse", "HEAD")
            actual = release_authorization._run_git

            def redirect(path, args, **kwargs):
                if args[0] in {"ls-remote", "fetch"}:
                    args = [str(bare) if arg == "origin" else arg for arg in args]
                return actual(path, args, **kwargs)

            with patch.object(release_authorization, "_run_git", side_effect=redirect):
                with self.assertRaises(RuntimeError):
                    release_authorization.synchronize_release_head(str(repo), "owner/plugin", "main", "a" * 40)
                (repo / "dirty").write_text("fixture")
                with self.assertRaises(RuntimeError):
                    release_authorization.synchronize_release_head(str(repo), "owner/plugin", "main", head)
                (repo / "dirty").unlink()
                release_authorization.synchronize_release_head(str(repo), "owner/plugin", "main", head)
                self.assertEqual(git(repo, "rev-parse", "HEAD"), head)


    def test_release_policy_is_rechecked_after_sync(self) -> None:
        profile = {"driver": "plugin", "policy": "auto-confirm", "version_file": "plugin.json"}
        plan = {**profile, "version": "1.2.1", "head": "a" * 40, "base": "main", "ci_green": True}
        with (patch.object(release_authorization, "inspect_git_repo_identity",
                           return_value=({"origin_slug": "owner/plugin"}, None)),
              patch.object(release_authorization, "release_profile",
                           side_effect=[profile, {**profile, "policy": "human"}]),
              patch.object(release_authorization, "synchronize_release_head") as sync,
              patch.object(release_authorization, "_autopilot") as execute):
            with self.assertRaisesRegex(RuntimeError, "changed after synchronization"):
                release_authorization.execute_plugin_release("/tmp/repo", "owner/plugin", plan, 10)
        sync.assert_called_once()
        execute.assert_not_called()
