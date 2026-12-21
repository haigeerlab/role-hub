"""Adapter for appending deferred conflict entries to ~/.agent-memos/<project>.md."""

from __future__ import annotations

from pathlib import Path

from role_hub.core.parsers import is_valid_project_id, redact_secrets


def append_conflict_memo(
    project_id: str,
    *,
    issue_id: int,
    overlapping_files: list[str],
    source: str = "dev-hotfix",
    memos_root: str | Path | None = None,
) -> Path:
    """Append a structured deferred conflict item without overwriting existing memo entries."""
    if not is_valid_project_id(project_id):
        raise ValueError(f"invalid project_id for memo path: {project_id!r}")
    root = Path(memos_root).resolve() if memos_root else (Path.home() / ".agent-memos")
    root.mkdir(parents=True, exist_ok=True)
    memo_path = (root / f"{project_id}.md").resolve()
    if not memo_path.is_relative_to(root):
        raise ValueError("memo path escapes memos_root")
    files_str = ", ".join(redact_secrets(f) for f in overlapping_files)
    line = (
        f"- [ ] [ERR_WORKTREE_CONFLICT] #{issue_id} (source: {source}) — "
        f"conflicts with dev-feature dirty files: {files_str}; defer until main lane finishes.\n"
    )
    with memo_path.open("a", encoding="utf-8") as fh:
        fh.write(line)
    return memo_path
