"""Fingerprint trusted Git delivery settings without exposing their contents."""

from __future__ import annotations

import hashlib
from pathlib import Path

from role_hub.adapters.git_worktree import _run_git


def delivery_context(repo_path: str | Path) -> str:
    repo = Path(repo_path)
    config = _run_git(repo, ["config", "--list", "--show-origin", "--null"], clean_git_env=True)
    hooks = _run_git(repo, ["rev-parse", "--git-path", "hooks/pre-push"], clean_git_env=True)
    if config.returncode or hooks.returncode or not hooks.stdout.strip():
        raise RuntimeError("unable to verify trusted repository delivery settings")
    hook = repo / hooks.stdout.strip()
    digest = hashlib.sha256(config.stdout.encode())
    if hook.exists():
        if not hook.is_file():
            raise RuntimeError("invalid trusted Git pre-push hook")
        digest.update(str(hook.resolve()).encode())
        digest.update(hook.read_bytes())
    return digest.hexdigest()
