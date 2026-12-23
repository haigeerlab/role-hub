"""Git worktree manager, sandbox directories, and 3-check destructive path guard (C04, AB-03/04)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

from role_hub.core.parsers import redact_secrets
from role_hub.core.tickets import normalize_git_remote_slug

OWNER_MARKER_FILE = ".role-hub-owner.json"
_ALLOWED_SYSTEM_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})
_STRIPPED_GIT_ENV_KEYS = frozenset({"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"})


def allocate_free_port() -> int:
    """Bind an ephemeral loopback port to discover a free port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run_git(
    cwd: Path,
    args: list[str],
    *,
    timeout_sec: float = 10.0,
    clean_git_env: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = (
        {k: v for k, v in os.environ.items() if k not in _STRIPPED_GIT_ENV_KEYS}
        if clean_git_env
        else None
    )
    return subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
        check=False,
        timeout=timeout_sec,
        env=env,
    )


def resolve_configured_local_path(local_path: str | Path) -> str:
    """Normalize a configured projects.yaml local_path (expands '~' and resolves OS prefixes)."""
    raw = str(local_path or "").strip()
    if not raw:
        return ""
    return str(Path(raw).expanduser().resolve(strict=False))


def inspect_git_repo_identity(
    repo_path: str | Path,
    *,
    allow_tilde: bool = False,
    timeout_sec: float = 10.0,
) -> tuple[dict[str, str | None] | None, str | None]:
    """Read-only git repository identity lookup with symlink-escape rejection and linked-worktree support."""
    raw = str(repo_path or "")
    if not raw.strip():
        return None, "repo_path must be a non-empty string"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return None, "repo_path must not contain control characters"
    stripped = raw.strip()
    raw_path = Path(stripped).expanduser() if allow_tilde else Path(stripped)
    if not raw_path.is_absolute():
        return None, "repo_path must be an absolute path"
    if ".." in raw_path.parts:
        return None, "repo_path must not contain '..' segments"

    if raw_path.is_symlink():
        return None, "rejected symlink repo_path"
    for anc in raw_path.parents:
        if str(anc) == "/":
            break
        if anc.is_symlink() and str(anc) not in _ALLOWED_SYSTEM_SYMLINKS:
            return None, "rejected symlink component in repo_path"

    if not raw_path.exists():
        return None, "repo_path does not exist"
    if not raw_path.is_dir():
        return None, "repo_path is not a directory"

    try:
        resolved_dir = raw_path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        return None, f"failed to resolve repo_path: {redact_secrets(str(exc))[:160]}"

    if (resolved_dir / ".git").is_symlink():
        return None, "rejected symlink .git entry"

    try:
        inside = _run_git(
            resolved_dir, ["rev-parse", "--is-inside-work-tree"], timeout_sec=timeout_sec, clean_git_env=True
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return None, f"git probe failed: {redact_secrets(str(exc))[:160]}"
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return None, "repo_path is not inside a git work tree"

    try:
        meta = _run_git(
            resolved_dir,
            ["rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", "--show-toplevel"],
            timeout_sec=timeout_sec,
            clean_git_env=True,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return None, f"git common-dir lookup failed: {redact_secrets(str(exc))[:160]}"
    lines = [line.strip() for line in meta.stdout.splitlines() if line.strip()]
    if meta.returncode != 0 or len(lines) != 3:
        return None, "failed to resolve git common directory"

    try:
        git_dir = Path(lines[0]).resolve(strict=True)
        common_path = Path(lines[1]).resolve(strict=True)
        toplevel_path = Path(lines[2]).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        return None, f"failed to resolve git paths: {redact_secrets(str(exc))[:160]}"
    if common_path.name != ".git":
        return None, "unsupported non-standard git common directory"
    dot_git = toplevel_path / ".git"
    if dot_git.is_symlink():
        return None, "rejected symlink .git entry"
    if git_dir == common_path:
        if not dot_git.is_dir():
            return None, "rejected fake .git pointer file for main repository"
    else:
        if git_dir.parent != common_path / "worktrees" or not dot_git.is_file():
            return None, "unregistered linked worktree git directory"
        backref = git_dir / "gitdir"
        if not backref.exists() or backref.is_symlink() or not backref.is_file():
            return None, "linked worktree missing gitdir back-reference"
        try:
            recorded_dot_git = Path(backref.read_text(encoding="utf-8").strip()).resolve(strict=True)
        except (OSError, RuntimeError):
            return None, "linked worktree gitdir back-reference unreadable"
        if recorded_dot_git != dot_git:
            return None, "linked worktree gitdir back-reference mismatch"
    main_repo_root = str(common_path.parent)

    origin_slug: str | None = None
    try:
        remote = _run_git(resolved_dir, ["remote", "get-url", "origin"], timeout_sec=timeout_sec, clean_git_env=True)
        if remote.returncode == 0 and remote.stdout.strip():
            origin_slug = normalize_git_remote_slug(remote.stdout.strip())
    except (subprocess.TimeoutExpired, OSError) as exc:
        return None, f"git remote lookup failed: {redact_secrets(str(exc))[:160]}"

    return (
        {
            "main_repo_root": main_repo_root,
            "toplevel": str(toplevel_path),
            "origin_slug": origin_slug,
        },
        None,
    )


async def ainspect_git_repo_identity(
    repo_path: str | Path,
    *,
    allow_tilde: bool = False,
    timeout_sec: float = 10.0,
) -> tuple[dict[str, str | None] | None, str | None]:
    return await asyncio.to_thread(
        inspect_git_repo_identity, repo_path, allow_tilde=allow_tilde, timeout_sec=timeout_sec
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


def managed_worktree_head(
    repo_path: str | Path, worktree_path: str | Path, root: str | Path, branch: str,
    registered_check: Callable[[str], bool],
) -> str:
    ok, resolved, _ = verify_safe_delete_target(
        worktree_path, root, require_git_worktree=True, registered_check=registered_check,
    )
    if not ok or resolved is None or not branch.startswith("rolehub/issue-"):
        return ""
    actual = _run_git(resolved, ["symbolic-ref", "--short", "HEAD"])
    local_git = _run_git(Path(repo_path), ["rev-parse", "--path-format=absolute", "--git-common-dir"])
    linked_git = _run_git(resolved, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
    if (actual.returncode or actual.stdout.strip() != branch or local_git.returncode or linked_git.returncode
            or local_git.stdout.strip() != linked_git.stdout.strip()):
        return ""
    sha = _run_git(resolved, ["rev-parse", "HEAD"])
    return sha.stdout.strip() if sha.returncode == 0 else ""


def remove_managed_worktree(
    repo_path: str | Path,
    worktree_path: str | Path,
    worktree_root: str | Path,
    *,
    branch_name: str,
    discard: bool,
    registered_check: Callable[[str], bool],
    released_head: str = "",
    expected_head: str = "",
) -> tuple[bool, str]:
    """Remove a registered issue worktree and its exact local branch, retaining unexpected data."""
    from role_hub.core.parsers import is_valid_sha40

    path = Path(worktree_path)
    repo = Path(repo_path)
    branch_ref = f"refs/heads/{branch_name}"
    if not branch_name.startswith("rolehub/issue-") or path.is_symlink():
        return False, "invalid managed issue branch or path"
    if path.exists():
        head = managed_worktree_head(repo, path, worktree_root, branch_name, registered_check)
        if not is_valid_sha40(head) or (expected_head and head != expected_head):
            return False, "registered worktree HEAD changed"
        if not discard:
            if get_dirty_files(path):
                return False, "released worktree has uncommitted changes"
            merged = _run_git(repo, ["merge-base", "--is-ancestor", head, "HEAD"])
            if merged.returncode != 0 and head != released_head:
                return False, "local branch contains commits not present in the primary checkout"
        args = ["worktree", "remove"] + (["--force"] if discard else []) + [str(path.resolve())]
        if _run_git(repo, args).returncode != 0:
            return False, "worktree remove failed"
    else:
        resolved = path.resolve()
        root = Path(worktree_root).resolve()
        if (not is_valid_sha40(expected_head) or not resolved.is_relative_to(root) or resolved == root
                or not registered_check(str(resolved))):
            return False, "missing worktree without verified cleanup evidence"
        head = expected_head
    branch = _run_git(repo, ["rev-parse", "--verify", branch_ref])
    if branch.returncode != 0:
        return True, ""
    if branch.stdout.strip() != head:
        return False, "local branch changed during cleanup"
    approved_delete = discard or head == released_head
    deleted = _run_git(repo, ["branch", "-D" if approved_delete else "-d", "--", branch_name])
    if deleted.returncode != 0:
        return False, "local branch cleanup failed"
    return True, ""


def remote_issue_branch_head(repo_path: str | Path, branch: str, expected_head: str) -> str | None:
    """Return the remote tip only when it is accounted for locally, or an empty string if absent."""
    from role_hub.core.parsers import is_valid_sha40

    if not branch.startswith("rolehub/issue-") or not is_valid_sha40(expected_head):
        return None
    repo = Path(repo_path)
    ref = f"refs/heads/{branch}"
    remote = _run_git(repo, ["ls-remote", "--heads", "origin", ref])
    if remote.returncode != 0:
        return None
    if not remote.stdout.strip():
        return ""
    fields = remote.stdout.strip().split()
    if len(fields) != 2 or fields[1] != ref or not is_valid_sha40(fields[0]):
        return None
    remote_sha = fields[0]
    if _run_git(repo, ["merge-base", "--is-ancestor", remote_sha, expected_head]).returncode:
        return None
    return remote_sha


def discard_remote_issue_branch(repo_path: str | Path, branch: str, expected_head: str, remote_head: str) -> bool:
    """Delete only the already verified remote tip using an explicit lease."""
    live = remote_issue_branch_head(repo_path, branch, expected_head)
    if live == "":
        return True
    if live is None or live != remote_head:
        return False
    ref = f"refs/heads/{branch}"
    return _run_git(Path(repo_path), ["push", f"--force-with-lease={ref}:{live}", "origin", f":{ref}"]).returncode == 0


def push_managed_development_head(
    repo_path: str | Path, worktree_path: str | Path, root: str | Path, repo_slug: str,
    base_branch: str, branch: str, head: str, registered_check: Callable[[str], bool],
) -> str:
    """Push a clean, verified issue commit to its own branch, without force or credentials in the role."""
    from role_hub.core.parsers import is_valid_sha40

    repo = Path(repo_path)
    path = Path(worktree_path)
    identity, _ = inspect_git_repo_identity(repo)
    if (not is_valid_sha40(head) or not re.fullmatch(r"rolehub/issue-[1-9][0-9]*", branch)
            or not identity or identity.get("origin_slug") != repo_slug):
        raise RuntimeError("development repository identity mismatch")
    allowed_urls = {f"https://github.com/{repo_slug}.git", f"https://github.com/{repo_slug}",
                    f"git@github.com:{repo_slug}.git", f"git@github.com:{repo_slug}"}
    for args in (["remote", "get-url", "origin"], ["remote", "get-url", "--push", "--all", "origin"]):
        remote = _run_git(repo, args, clean_git_env=True)
        if remote.returncode or remote.stdout.strip() not in allowed_urls:
            raise RuntimeError("development remote is not the configured GitHub repository")
    if managed_worktree_head(repo, path, root, branch, registered_check) != head or get_dirty_files(path):
        raise RuntimeError("development worktree has changed or is not clean")
    base_ref = f"refs/heads/{base_branch}"
    live = _run_git(repo, ["ls-remote", "--heads", "origin", base_ref], clean_git_env=True)
    fields = live.stdout.strip().split()
    if live.returncode or len(fields) != 2 or fields[1] != base_ref or not is_valid_sha40(fields[0]):
        raise RuntimeError("development target branch could not be verified")
    base = fields[0]
    if _run_git(repo, ["cat-file", "-e", f"{base}^{{commit}}"], clean_git_env=True).returncode:
        fetched = _run_git(repo, ["fetch", "--no-tags", "--no-write-fetch-head", "origin", base_ref],
                           timeout_sec=90.0, clean_git_env=True)
        if (fetched.returncode or _run_git(repo, ["cat-file", "-e", f"{base}^{{commit}}"],
                                           clean_git_env=True).returncode):
            raise RuntimeError("development target commit unavailable")
    common = _run_git(repo, ["merge-base", base, head], clean_git_env=True)
    if common.returncode or not is_valid_sha40(common.stdout.strip()) or common.stdout.strip() == head:
        raise RuntimeError("development branch has no verified implementation commit")
    commits = _run_git(repo, ["log", "--format=%B", f"{base}..{head}"], clean_git_env=True)
    forbidden = (r"(?i)\b(?:closes|closed|close|fixes|fixed|fix|resolves|resolved|resolve)"
                 r"(?:\s*:\s*|\s+)(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#[0-9]+\b")
    if commits.returncode or re.search(forbidden, commits.stdout):
        raise RuntimeError("development commit contains automatic issue-closing language")
    if remote_issue_branch_head(repo, branch, head) is None:
        raise RuntimeError("development remote branch has unexpected commits")
    outcome = _run_git(repo, ["push", "origin", f"{head}:refs/heads/{branch}"],
                       timeout_sec=90.0, clean_git_env=True)
    if outcome.returncode or remote_issue_branch_head(repo, branch, head) != head:
        raise RuntimeError("development branch push could not be verified")
    return head
