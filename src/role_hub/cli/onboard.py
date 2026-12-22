"""role-hub onboard CLI: idempotent repo onboarding and GitHub label synchronization."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

import yaml

from role_hub.adapters.github import GitHubAdapter
from role_hub.core.models import STANDARD_GITHUB_LABELS, ErrorCode, error_envelope, ok_envelope
from role_hub.core.parsers import is_valid_project_id, redact_secrets

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")


def _default_project_id(repo_slug: str) -> str:
    return repo_slug.split("/", 1)[-1].strip()


def _default_worktree_root(local_path: str, project_id: str) -> str:
    p = Path(local_path)
    return str(p.parent / ".worktrees" / project_id)


def _load_raw_config(config_path: Path) -> dict[str, Any]:
    if not config_path.is_file():
        return {"schemaVersion": 1, "projects": []}
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("projects.yaml root must be a mapping")
    raw.setdefault("schemaVersion", 1)
    projects = raw.get("projects")
    if not isinstance(projects, list):
        raise ValueError("projects.yaml 'projects' must be a list")
    return raw


def _build_project_entry(
    *,
    existing_projects: list[dict[str, Any]],
    repo: str,
    local_path: str,
    project_id: str,
    worktree_root: str | None,
    description: str,
    deploy_workflow: str,
    default_thread_id: int | None,
    template_from: str | None,
) -> dict[str, Any]:
    template: dict[str, Any] | None = None
    if template_from:
        template = next((p for p in existing_projects if p.get("project_id") == template_from), None)
        if template is None:
            raise ValueError(f"template project '{template_from}' not found in config")
    elif existing_projects:
        template = existing_projects[0]

    entry: dict[str, Any] = {
        "project_id": project_id,
        "tg_chat_id": int(template["tg_chat_id"]) if template and template.get("tg_chat_id") is not None else 0,
        "repo": repo,
        "local_path": local_path,
        "worktree_root": worktree_root or _default_worktree_root(local_path, project_id),
        "deploy_workflow": deploy_workflow,
        "owner_tg_ids": list(template.get("owner_tg_ids", [])) if template else [],
        "collaborator_tg_ids": list(template.get("collaborator_tg_ids", [])) if template else [],
        "default_thread_id": default_thread_id,
        "announce_thread_id": template.get("announce_thread_id") if template else None,
        "ops_thread_id": template.get("ops_thread_id") if template else None,
        "watch_releases": bool(template.get("watch_releases", True)) if template else True,
        "watch_new_issues": bool(template.get("watch_new_issues", True)) if template else True,
        "pr_approvals": (
            dict(template["pr_approvals"])
            if template and isinstance(template.get("pr_approvals"), dict)
            else {
                "enabled": True,
                "rules": [
                    {"id": "t4_guard_pending", "actions": ["approve_t4"]},
                    {"id": "manual_merge_ready", "actions": ["merge_squash"]},
                ],
            }
        ),
        "description": description,
        "project_board_url": str(template.get("project_board_url", "")) if template else "",
        "tg_ui_mode": str(template.get("tg_ui_mode", "html")) if template else "html",
        "enable_pinned_dashboards": bool(template.get("enable_pinned_dashboards", True)) if template else True,
        "enable_reactions": bool(template.get("enable_reactions", True)) if template else True,
        "project_board_name": str(template.get("project_board_name", "")) if template else "",
        "enable_intake_flow": bool(template.get("enable_intake_flow", True)) if template else True,
        "enable_auto_topics": bool(template.get("enable_auto_topics", True)) if template else True,
    }
    return entry


def _write_config_safely(config_path: Path, data: dict[str, Any]) -> str | None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path: str | None = None
    if config_path.is_file():
        bak = config_path.with_suffix(config_path.suffix + ".bak")
        shutil.copy2(config_path, bak)
        backup_path = str(bak)
    rendered = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    fd, tmp_name = tempfile.mkstemp(prefix=".projects-", suffix=".tmp", dir=str(config_path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
        os.replace(tmp_path, config_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return backup_path


def run_onboard(
    *,
    config_path: Path,
    repo: str | None = None,
    local_path: str | None = None,
    project_id: str | None = None,
    worktree_root: str | None = None,
    description: str = "",
    deploy_workflow: str = "",
    default_thread_id: int | None = None,
    template_from: str | None = None,
    sync_labels: bool = False,
    skip_labels: bool = False,
    confirm: bool = False,
    github_adapter: Any | None = None,
) -> dict[str, Any]:
    """Preview or apply repository onboarding and idempotent GitHub label syncing."""
    dry_run = not confirm
    if not sync_labels and (not repo or not local_path):
        return error_envelope(
            ErrorCode.ERR_CONTRACT_INVALID,
            "provide --repo and --local-path, or pass --sync-labels",
        ).to_dict()

    try:
        raw = _load_raw_config(config_path)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, redact_secrets(str(exc))[:200]).to_dict()

    projects: list[dict[str, Any]] = [p for p in raw["projects"] if isinstance(p, dict)]
    raw["projects"] = projects
    projects_updated: list[str] = []
    target_repos: list[str] = []
    backup_path: str | None = None

    if sync_labels:
        target_repos = [str(p["repo"]).strip() for p in projects if str(p.get("repo") or "").strip()]
    else:
        assert repo is not None and local_path is not None
        repo_clean = repo.strip()
        if not _REPO_SLUG_RE.fullmatch(repo_clean):
            return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "repo must be in owner/name format").to_dict()
        pid = (project_id or _default_project_id(repo_clean)).strip()
        if not is_valid_project_id(pid):
            return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, "invalid project_id").to_dict()

        existing = next((p for p in projects if p.get("project_id") == pid), None)
        if existing is not None:
            existing["repo"] = repo_clean
            existing["local_path"] = local_path
            if worktree_root:
                existing["worktree_root"] = worktree_root
            if description:
                existing["description"] = description
            if deploy_workflow != "":
                existing["deploy_workflow"] = deploy_workflow
            if default_thread_id is not None:
                existing["default_thread_id"] = default_thread_id
            action_taken = "updated"
        else:
            try:
                entry = _build_project_entry(
                    existing_projects=projects,
                    repo=repo_clean,
                    local_path=local_path,
                    project_id=pid,
                    worktree_root=worktree_root,
                    description=description,
                    deploy_workflow=deploy_workflow,
                    default_thread_id=default_thread_id,
                    template_from=template_from,
                )
            except ValueError as exc:
                return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, str(exc)).to_dict()
            projects.append(entry)
            action_taken = "added"
        projects_updated.append(f"{pid} ({action_taken})")
        target_repos = [repo_clean]

        if confirm:
            try:
                backup_path = _write_config_safely(config_path, raw)
            except OSError as exc:
                return error_envelope(ErrorCode.ERR_CONTRACT_INVALID, redact_secrets(str(exc))[:200]).to_dict()

    gh = github_adapter if github_adapter is not None else GitHubAdapter()
    labels_report: list[dict[str, Any]] = []
    if not skip_labels:
        for slug in target_repos:
            try:
                rep = gh.ensure_labels(slug, STANDARD_GITHUB_LABELS, dry_run=dry_run)
                labels_report.append(rep)
            except Exception as exc:
                labels_report.append({"repo": slug, "error": redact_secrets(str(exc))[:200]})

    has_project_scope: bool | None = None
    try:
        auth = gh.check_auth()
        if isinstance(auth, dict) and "has_project_scope" in auth:
            has_project_scope = bool(auth["has_project_scope"])
    except Exception:
        has_project_scope = None

    label_errors = [entry for entry in labels_report if isinstance(entry, dict) and entry.get("error")]
    payload = {
        "dryRun": dry_run,
        "configPath": str(config_path),
        "backupPath": backup_path,
        "projectsUpdated": projects_updated,
        "labelsReport": labels_report,
        "hasProjectScope": has_project_scope,
        "reloadHint": (
            "launchctl kickstart -k gui/<uid>/io.haigeerlab.role-hub" if (confirm and projects_updated) else ""
        ),
    }
    if label_errors:
        return error_envelope(
            ErrorCode.ERR_CONTRACT_INVALID,
            f"failed to sync labels for {len(label_errors)} repo(s)",
            retryable=True,
            details=payload,
        ).to_dict()
    return ok_envelope(payload).to_dict()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Onboard a repository into role-hub and sync standard labels")
    parser.add_argument("--config", required=True, help="Path to projects.yaml")
    parser.add_argument("--repo", default=None, help="GitHub repo slug (owner/name)")
    parser.add_argument("--local-path", default=None, help="Local repository checkout path")
    parser.add_argument("--project-id", default=None, help="Project id (defaults to repo name)")
    parser.add_argument("--worktree-root", default=None, help="Managed worktree root directory")
    parser.add_argument("--description", default="", help="Short one-line description for TG asset card")
    parser.add_argument("--deploy-workflow", default="", help="Staging deploy workflow filename (empty to skip)")
    parser.add_argument("--default-thread-id", type=int, default=None, help="Optional static TG Forum Topic id")
    parser.add_argument("--template-from", default=None, help="Existing project_id to inherit TG group settings from")
    parser.add_argument("--sync-labels", action="store_true", help="Sync missing standard labels for all projects")
    parser.add_argument("--skip-labels", action="store_true", help="Do not touch GitHub labels")
    parser.add_argument("--confirm", action="store_true", help="Apply changes (default is read-only dry-run)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    result = run_onboard(
        config_path=Path(args.config),
        repo=args.repo,
        local_path=args.local_path,
        project_id=args.project_id,
        worktree_root=args.worktree_root,
        description=args.description,
        deploy_workflow=args.deploy_workflow,
        default_thread_id=args.default_thread_id,
        template_from=args.template_from,
        sync_labels=args.sync_labels,
        skip_labels=args.skip_labels,
        confirm=args.confirm,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "OK" if result.get("ok") else "FAIL"
        print(f"role-hub onboard: {status}")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
