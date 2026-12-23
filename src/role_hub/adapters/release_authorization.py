"""Read immutable release candidates and invoke the existing authorized release driver."""

from __future__ import annotations

import base64
import datetime
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, Callable
from urllib.parse import quote

from role_hub.adapters.git_delivery_context import delivery_context
from role_hub.adapters.git_worktree import _run_git, inspect_git_repo_identity
from role_hub.core.parsers import is_valid_sha40
from role_hub.core.pr_approvals import evaluate_ci_green

_VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")


def version_number(value: Any) -> tuple[int, int, int] | None:
    raw = str(value or "").removeprefix("v")
    match = _VERSION.fullmatch(raw)
    return tuple(map(int, match.groups())) if match else None


def _autopilot(repo: str, args: list[str], *, timeout: float = 30) -> dict[str, Any]:
    cli = Path.home() / ".gemini/config/plugins/autopilot/scripts/cli.py"
    if not cli.is_file():
        raise RuntimeError("autopilot release driver unavailable")
    proc = subprocess.run(["python3", "-B", str(cli), *args, "--repo", repo, "--json"],
                          capture_output=True, text=True, check=False, timeout=timeout)
    if proc.returncode:
        raise RuntimeError("autopilot release driver rejected operation")
    result = json.loads(proc.stdout)
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise RuntimeError("autopilot returned an invalid release status")
    return result


def release_profile(repo: str) -> dict[str, str] | None:
    repo = str(Path(repo).expanduser().resolve())
    status = _autopilot(repo, ["status"])
    if status.get("enabled") is not True or status.get("forge") != "github":
        return None
    release = status.get("release") or {}
    takeover = (status.get("takeover") or {}).get("release")
    if takeover not in {"human", "auto-confirm", "auto"}:
        return None
    if release.get("mode") == "solo" and release.get("driver") == "plugin":
        candidates = [p for p in release.get("manifests", []) if isinstance(p, str) and p.endswith("/plugin.json")]
        if not candidates:
            return None
        path = candidates[0]
        driver = "plugin"
    elif release.get("driver") == "custom" and (Path(repo) / "pyproject.toml").is_file():
        path, driver = "pyproject.toml", "human"
    else:
        return None
    if PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts or not path:
        return None
    return {"version_file": path, "driver": driver, "policy": takeover}


def _version(text: str, path: str) -> str:
    if path == "pyproject.toml":
        section = re.search(r"(?ms)^\[project\]\s*\n(.*?)(?=^\[|\Z)", text)
        match = re.search(r'(?m)^version\s*=\s*"([^"\n]+)"', section[1]) if section else None
        return match[1] if match else ""
    data = json.loads(text)
    return str(data.get("version") or "") if isinstance(data, dict) else ""


def version_at(run: Callable[..., Any], repo: str, path: str, head: str) -> str:
    if not is_valid_sha40(head):
        return ""
    data = json.loads(run(["api", f"repos/{repo}/contents/{quote(path, safe='/')}?ref={head}"]).stdout)
    if data.get("encoding") != "base64" or type(data.get("size")) is not int or not 0 < data["size"] <= 65536:
        return ""
    return _version(base64.b64decode(data["content"]).decode("utf-8"), path)


def release_snapshot(run: Callable[..., Any], repo: str, base: str, profile: dict[str, str]) -> dict[str, Any] | None:
    branch = json.loads(run(["api", f"repos/{repo}/git/ref/heads/{quote(base, safe='')}"]).stdout)
    head = (branch.get("object") or {}).get("sha")
    if not is_valid_sha40(head):
        return None
    version = version_at(run, repo, profile["version_file"], head)
    parsed_version = version_number(version)
    if parsed_version is None:
        return None
    releases = json.loads(run(["release", "list", "--repo", repo, "--limit", "50", "--json",
                               "tagName,isDraft,isPrerelease"]).stdout)
    if not isinstance(releases, list):
        return None
    published = [version_number(r.get("tagName")) for r in releases
                 if not r.get("isDraft") and not r.get("isPrerelease")]
    if any(v is not None and v >= parsed_version for v in published):
        return None
    prs = json.loads(run(["pr", "list", "--repo", repo, "--state", "merged", "--limit", "50", "--json",
                         "number,state,baseRefName,isCrossRepository,mergeCommit,statusCheckRollup"]).stdout)
    matching = [pr for pr in prs if pr.get("state") == "MERGED" and pr.get("isCrossRepository") is False
                and pr.get("baseRefName") == base and (pr.get("mergeCommit") or {}).get("oid") == head]
    if len(matching) != 1 or not evaluate_ci_green(tuple(matching[0].get("statusCheckRollup") or ()))[0]:
        return None
    runs = json.loads(run(["run", "list", "--repo", repo, "--commit", head, "--branch", base, "--limit", "30",
                           "--json", "headSha,status,conclusion"]).stdout)
    if not isinstance(runs, list):
        return None
    green = bool(runs) and all(r.get("headSha") == head and r.get("status") == "completed"
                               and r.get("conclusion") == "success" for r in runs)
    return {**profile, "head": head, "base": base, "version": version.removeprefix("v"),
            "pr_number": matching[0]["number"], "ci_green": green}


def synchronize_release_head(local_path: str, repo: str, base: str, head: str) -> None:
    """Fast-forward only the clean, verified primary checkout to the owner-approved target."""
    root = Path(local_path)
    allowed_urls = {f"https://github.com/{repo}.git", f"https://github.com/{repo}",
                    f"git@github.com:{repo}.git", f"git@github.com:{repo}"}
    for args in (["remote", "get-url", "origin"], ["remote", "get-url", "--push", "--all", "origin"]):
        remote = _run_git(root, args, clean_git_env=True)
        if remote.returncode or remote.stdout.strip() not in allowed_urls:
            raise RuntimeError("release remote identity mismatch")
    if not is_valid_sha40(head) or not base or base.startswith("-"):
        raise RuntimeError("invalid release branch or commit")
    branch = _run_git(root, ["symbolic-ref", "--short", "HEAD"], clean_git_env=True)
    dirty = _run_git(root, ["status", "--porcelain"], clean_git_env=True)
    if branch.returncode or branch.stdout.strip() != base or dirty.returncode or dirty.stdout.strip():
        raise RuntimeError("release requires the clean primary target branch")
    ref = f"refs/heads/{base}"
    remote = _run_git(root, ["ls-remote", "--heads", "origin", ref], clean_git_env=True)
    if remote.returncode or remote.stdout.strip().split() != [head, ref]:
        raise RuntimeError("remote release target changed")
    current = _run_git(root, ["rev-parse", "HEAD"], clean_git_env=True)
    if current.returncode or not is_valid_sha40(current.stdout.strip()):
        raise RuntimeError("local release target unavailable")
    if current.stdout.strip() == head:
        return
    fingerprint = delivery_context(root)
    fetched = _run_git(root, ["fetch", "--no-tags", "--no-write-fetch-head", "origin", ref],
                       timeout_sec=90, clean_git_env=True)
    if fetched.returncode or _run_git(root, ["merge-base", "--is-ancestor", current.stdout.strip(), head],
                                      clean_git_env=True).returncode:
        raise RuntimeError("release target cannot be fast-forwarded")
    live = _run_git(root, ["ls-remote", "--heads", "origin", ref], clean_git_env=True)
    if live.returncode or live.stdout.strip().split() != [head, ref]:
        raise RuntimeError("remote release target changed during synchronization")
    merged = _run_git(root, ["merge", "--ff-only", head], clean_git_env=True)
    if merged.returncode or delivery_context(root) != fingerprint:
        raise RuntimeError("release checkout or trusted Git settings changed during synchronization")
    actual = _run_git(root, ["rev-parse", "HEAD"], clean_git_env=True)
    if actual.returncode or actual.stdout.strip() != head:
        raise RuntimeError("release checkout does not match authorization")


def execute_plugin_release(local_path: str, repo: str, snapshot: dict[str, Any], owner_id: int) -> None:
    """Run only the existing auto-confirm driver for the exact owner-authorized local HEAD."""
    local_path = str(Path(local_path).expanduser().resolve())
    if snapshot.get("driver") != "plugin" or snapshot.get("ci_green") is not True:
        raise RuntimeError("release driver or CI evidence does not permit execution")
    identity, _ = inspect_git_repo_identity(local_path, allow_tilde=True)
    if not identity or identity.get("origin_slug") != repo or snapshot.get("policy") != "auto-confirm":
        raise RuntimeError("release identity or existing takeover policy does not allow execution")
    if type(owner_id) is not int or owner_id <= 0 or not is_valid_sha40(snapshot.get("head")):
        raise RuntimeError("invalid release authorization")
    expected_profile = {k: snapshot[k] for k in ("driver", "policy", "version_file")}
    if version_number(snapshot.get("version")) is None or release_profile(local_path) != expected_profile:
        raise RuntimeError("release configuration has changed")
    synchronize_release_head(local_path, repo, snapshot["base"], snapshot["head"])
    if release_profile(local_path) != expected_profile:
        raise RuntimeError("release configuration changed after synchronization")
    dry = _autopilot(local_path, ["release", "--version", snapshot["version"], "--repo-slug", repo])
    if dry.get("target") != snapshot["head"] or dry.get("release_mode") != "auto-confirm":
        raise RuntimeError("local release target is not the owner-authorized commit; synchronize main first")
    fd, name = tempfile.mkstemp(prefix="role-hub-release-approval-", suffix=".json")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"repo": repo, "version": snapshot["version"], "head_sha": snapshot["head"],
                       "confirmed_by": f"telegram-owner:{owner_id}",
                       "confirmed_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}, fh)
        _autopilot(local_path, ["release", "--version", snapshot["version"], "--repo-slug", repo,
                                "--execute", "--confirm-file", name, "--resume"], timeout=1200)
    finally:
        Path(name).unlink(missing_ok=True)
