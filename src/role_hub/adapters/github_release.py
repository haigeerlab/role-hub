"""Read-only evidence for release-linked issue closure."""

from __future__ import annotations

import json
from typing import Any, Callable
from urllib.parse import quote

from role_hub.core.parsers import is_valid_sha40


def list_merged_prs(run: Callable[..., Any], repo: str) -> list[dict[str, Any]]:
    fields = "number,body,baseRefName,headRefOid,mergeCommit,mergedAt,state,isCrossRepository,statusCheckRollup"
    result = run(["pr", "list", "--repo", repo, "--state", "merged", "--limit", "100", "--json", fields])
    raw = json.loads(result.stdout)
    if not isinstance(raw, list):
        raise RuntimeError("invalid merged PR response")
    return [item for item in raw if isinstance(item, dict)]


def resolve_release_commit(run: Callable[..., Any], repo: str, tag: str) -> str:
    result = run(["api", f"repos/{repo}/commits/{quote(tag, safe='')}"])
    sha = str(json.loads(result.stdout).get("sha") or "")
    if not is_valid_sha40(sha):
        raise RuntimeError("release tag did not resolve to an immutable commit")
    return sha


def includes_commit(run: Callable[..., Any], repo: str, ancestor: str, target: str) -> bool:
    if not is_valid_sha40(ancestor) or not is_valid_sha40(target):
        return False
    if ancestor == target:
        return True
    result = run(["api", f"repos/{repo}/compare/{ancestor}...{target}"])
    raw = json.loads(result.stdout)
    return raw.get("status") in {"ahead", "identical"} and raw.get("merge_base_commit", {}).get("sha") == ancestor
