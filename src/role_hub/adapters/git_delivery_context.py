"""Fingerprint trusted Git delivery settings and active hooks without exposing their contents."""

from __future__ import annotations

import hashlib
import stat
from pathlib import Path

from role_hub.adapters.git_worktree import _run_git


def delivery_context(repo_path: str | Path) -> str:
    repo = Path(repo_path).expanduser().resolve()
    config = _run_git(repo, ["config", "--list", "--show-origin", "--null"], clean_git_env=True)
    configured_hooks = _run_git(repo, ["config", "--path", "--get", "core.hooksPath"], clean_git_env=True)
    if config.returncode or configured_hooks.returncode not in (0, 1):
        raise RuntimeError("unable to verify trusted repository delivery settings")
    entries = config.stdout.rstrip("\0").split("\0")
    if len(entries) % 2:
        raise RuntimeError("invalid Git configuration records")
    digest = hashlib.sha256()
    for origin, setting in zip(entries[::2], entries[1::2]):
        if not setting.partition("\n")[0].lower().startswith("branch."):
            digest.update(f"{origin}\0{setting}\0".encode())
    if configured_hooks.returncode == 0:
        configured_path = configured_hooks.stdout.strip()
        if not configured_path:
            raise RuntimeError("empty Git hooks path")
        hooks = repo / configured_path
    else:
        default = _run_git(repo, ["rev-parse", "--git-path", "hooks"], clean_git_env=True)
        if default.returncode or not default.stdout.strip():
            raise RuntimeError("unable to locate trusted Git hooks")
        hooks = repo / default.stdout.strip()
    digest.update(str(hooks.resolve()).encode())
    if hooks.exists():
        nodes = [hooks, *sorted(hooks.rglob("*"))] if hooks.is_dir() else [hooks]
        for entry in nodes:
            mode = entry.lstat().st_mode
            digest.update(f"{entry.relative_to(hooks)}\0{mode}\0".encode())
            if stat.S_ISLNK(mode):
                raise RuntimeError("unsupported symlink in trusted Git hooks")
            if stat.S_ISREG(mode):
                digest.update(hashlib.sha256(entry.read_bytes()).digest())
            elif not stat.S_ISDIR(mode) and entry.resolve() != Path("/dev/null"):
                raise RuntimeError("unsupported file in trusted Git hooks")
    return digest.hexdigest()
