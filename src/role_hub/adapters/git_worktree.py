"""Git worktree manager, sandbox directories, and 3-check destructive path guard (C04, AB-03/04)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

from role_hub.core.parsers import redact_secrets

OWNER_MARKER_FILE = ".role-hub-owner.json"


def allocate_free_port() -> int:
    """Bind an ephemeral loopback port to discover a free port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run_git(cwd: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        check=False,
    )


def verify_safe_delete_target(
    target: str | Path,
    allowlist_root: str | Path,
    *,
    expected_task_id: str | None = None,
    require_git_worktree: bool = False,
    registered_check: Callable[[str], bool] | None = None,
) -> tuple[bool, Path | None, str]:
    """Enforce C04 three-step safety check before any delete/remove operation.

    1. Reject symlink target itself; resolve both target and root; ensure target sits inside root.
    2. Require target to be strictly at least one directory level below allowlist_root.
    3. Verify ownership evidence (owner marker task_id OR .git file + registered_check).
    """
    raw_target = Path(target)
    if raw_target.is_symlink():
        return False, None, f"rejected symlink target: {redact_secrets(str(raw_target))}"
    try:
        resolved_root = Path(allowlist_root).resolve(strict=True)
        resolved_target = raw_target.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        return False, None, f"path resolution failed: {redact_secrets(str(exc))}"

    if not resolved_target.is_relative_to(resolved_root):
        return False, None, f"target escapes allowlist root: {redact_secrets(str(resolved_target))}"
    if resolved_target == resolved_root:
        return False, None, "target equals allowlist root (minimum depth 1 required)"

    rel = resolved_target.relative_to(resolved_root)
    if len(rel.parts) < 1:
        return False, None, "target must be at least one level below allowlist root"

    if require_git_worktree:
        git_marker = resolved_target / ".git"
        if not git_marker.exists() or git_marker.is_symlink() or not git_marker.is_file():
            return False, None, "target lacks linked-worktree .git file ownership evidence"
        if registered_check is not None and not registered_check(str(resolved_target)):
            return False, None, "target worktree is not registered in SQLite managed_worktrees"
        return True, resolved_target, ""

    marker_path = resolved_target / OWNER_MARKER_FILE
    if not marker_path.exists() or marker_path.is_symlink() or not marker_path.is_file():
        return False, None, f"target lacks {OWNER_MARKER_FILE} ownership evidence"
    try:
        meta = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, None, f"invalid ownership marker: {exc}"
    if not isinstance(meta, dict) or not meta.get("task_id"):
        return False, None, "ownership marker missing task_id"
    if expected_task_id is not None and meta.get("task_id") != expected_task_id:
        return False, None, "ownership marker task_id mismatch"
    return True, resolved_target, ""


def create_sandbox_dir(sandbox_root: str | Path, task_id: str) -> Path:
    """Create an isolated temp directory under sandbox_root tagged with task_id ownership."""
    root = Path(sandbox_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    created = Path(tempfile.mkdtemp(dir=str(root), prefix="role-hub-"))
    os.chmod(created, 0o700)
    marker = created / OWNER_MARKER_FILE
    marker.write_text(json.dumps({"task_id": task_id}, ensure_ascii=False), encoding="utf-8")
    os.chmod(marker, 0o600)
    return created


def cleanup_sandbox_dir(target: str | Path, sandbox_root: str | Path, task_id: str) -> tuple[bool, str]:
    ok, resolved, reason = verify_safe_delete_target(
        target,
        sandbox_root,
        expected_task_id=task_id,
        require_git_worktree=False,
    )
    if not ok or resolved is None:
        return False, reason
    shutil.rmtree(resolved)
    return True, ""


def get_dirty_files(repo_path: str | Path) -> list[str]:
    """Read modified/untracked file paths via git status --porcelain."""
    proc = _run_git(Path(repo_path), ["status", "--porcelain"])
    if proc.returncode != 0:
        raise RuntimeError(f"git status failed: {redact_secrets(proc.stderr.strip())}")
    dirty: list[str] = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        entry = line[3:].strip()
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1].strip()
        if entry:
            dirty.append(entry)
    return sorted(set(dirty))


async def aget_dirty_files(repo_path: str | Path) -> list[str]:
    return await asyncio.to_thread(get_dirty_files, repo_path)


def get_changed_files(repo_path: str | Path, base_sha: str, target_sha: str) -> list[str]:
    from role_hub.core.parsers import is_valid_sha40

    if not is_valid_sha40(base_sha) or not is_valid_sha40(target_sha):
        raise ValueError("base_sha and target_sha must be valid 40-char hex SHAs")
    proc = _run_git(Path(repo_path), ["diff", "--name-only", f"{base_sha}..{target_sha}", "--"])
    if proc.returncode != 0:
        raise RuntimeError(f"git diff --name-only failed: {redact_secrets(proc.stderr.strip())}")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


async def aget_changed_files(repo_path: str | Path, base_sha: str, target_sha: str) -> list[str]:
    return await asyncio.to_thread(get_changed_files, repo_path, base_sha, target_sha)


def create_worktree(
    repo_path: str | Path,
    worktree_root: str | Path,
    branch_name: str,
    *,
    base_ref: str = "HEAD",
) -> Path:
    if not branch_name or branch_name.startswith("-"):
        raise ValueError("invalid branch_name")
    if not base_ref or base_ref.startswith("-"):
        raise ValueError("invalid base_ref")
    root = Path(worktree_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    wt_path = (root / branch_name).resolve()
    if not wt_path.is_relative_to(root) or wt_path == root:
        raise ValueError("branch_name escapes worktree_root")
    proc = _run_git(Path(repo_path), ["worktree", "add", "-b", branch_name, str(wt_path), base_ref])
    if proc.returncode != 0:
        raise RuntimeError(f"git worktree add failed: {redact_secrets(proc.stderr.strip())}")
    return wt_path


def remove_worktree(
    repo_path: str | Path,
    worktree_path: str | Path,
    worktree_root: str | Path,
    *,
    registered_check: Callable[[str], bool],
) -> tuple[bool, str]:
    ok, resolved, reason = verify_safe_delete_target(
        worktree_path,
        worktree_root,
        require_git_worktree=True,
        registered_check=registered_check,
    )
    if not ok or resolved is None:
        return False, reason
    proc = _run_git(Path(repo_path), ["worktree", "remove", "--force", str(resolved)])
    if proc.returncode != 0:
        return False, f"git worktree remove failed: {redact_secrets(proc.stderr.strip())}"
    _run_git(Path(repo_path), ["worktree", "prune"])
    return True, ""
