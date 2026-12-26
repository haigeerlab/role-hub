"""Run the local gateway's full Delegate review before opening a PR."""

from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import yaml

from role_hub.adapters.architecture_review import VENDORS
from role_hub.adapters.store import RoleHubStore
from role_hub.orchestrator.architecture_review import pre_review
from role_hub.orchestrator.project_config import load_projects_config


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="role-hub pre-review", allow_abbrev=False,
                                     description="Run Delegate on a fixed diff for the configured staging branch.")
    parser.add_argument("--project", required=True)
    parser.add_argument("--base", required=True, help="target branch commit (40 hex)")
    parser.add_argument("--head", required=True, help="proposed commit (40 hex)")
    parser.add_argument("--author-host", choices=sorted(VENDORS), required=True)
    args = parser.parse_args(argv)
    root = Path.home() / ".role-hub"
    try:
        proj = load_projects_config(root / "projects.yaml")[args.project]
        with closing(RoleHubStore(root / "state.db")) as store:
            result = pre_review(store, proj, args.base, args.head, args.author_host)
    except (OSError, KeyError, ValueError, TypeError, sqlite3.Error, yaml.YAMLError):
        result = {"state": "failed", "reason": "project or local state unavailable"}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["state"] == "passed" else 1
