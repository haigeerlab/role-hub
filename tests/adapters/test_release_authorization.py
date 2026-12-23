"""Immutable release candidate evidence for the owner authorization card."""

from __future__ import annotations

import base64
import json
import subprocess
import unittest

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
