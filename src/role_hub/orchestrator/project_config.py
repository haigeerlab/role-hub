"""Validated project configuration and project-specific delivery profile."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from role_hub.core.pr_approvals import (
    ApprovalExecutionMode,
    PrApprovalPolicy,
    parse_pr_approval_policy,
)

DEFAULT_SECURITY_GLOBS = (
    "CONSTRAINTS.md",
    "**/*auth*",
    "**/*auth*/**",
    "**/*security*",
    "**/*security*/**",
    "**/*secret*",
    "**/*secret*/**",
    ".github/workflows/**",
)


@dataclass(frozen=True)
class ProjectConfig:
    project_id: str
    tg_chat_id: int
    repo: str
    local_path: str
    worktree_root: str
    staging_branch: str = "main"
    staging_url: str = ""
    deploy_workflow: str = "deploy-staging.yml"
    ui_globs: tuple[str, ...] = ("**/*.tsx", "**/*.css", "**/tokens.json", "DESIGN.md")
    arch_globs: tuple[str, ...] = ("package.json", "pyproject.toml", "**/openapi.yaml", "CONSTRAINTS.md")
    security_globs: tuple[str, ...] = DEFAULT_SECURITY_GLOBS
    owner_tg_ids: frozenset[int] = field(default_factory=frozenset)
    collaborator_tg_ids: frozenset[int] = field(default_factory=frozenset)
    feature_topic_ids: frozenset[int] = field(default_factory=frozenset)
    default_thread_id: int | None = None
    topic_ids: frozenset[int] = field(default_factory=frozenset)
    announce_thread_id: int | None = None
    ops_thread_id: int | None = None
    watch_releases: bool = True
    release_flow: bool = False
    watch_new_issues: bool = True
    pr_approvals: PrApprovalPolicy = field(default_factory=PrApprovalPolicy)
    description: str = ""
    project_board_url: str = ""
    tg_ui_mode: str = "html"
    enable_pinned_dashboards: bool = True
    enable_reactions: bool = False
    project_board_name: str = ""
    enable_intake_flow: bool = False
    enable_auto_topics: bool = False

    def enables_role(self, role: str) -> bool:
        return not self.release_flow or role in {"product", "architect", "developer", "dev-feature", "dev-hotfix"}

    @property
    def requires_arch_review(self) -> bool:
        return bool(self.release_flow or self.pr_approvals.require_arch_review)


def load_projects_config(config_path: str | Path) -> dict[str, ProjectConfig]:
    raw = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schemaVersion") != 1:
        raise ValueError("projects.yaml must have schemaVersion: 1")
    items = raw.get("projects")
    if not isinstance(items, list):
        raise ValueError("projects.yaml missing 'projects' list")
    out: dict[str, ProjectConfig] = {}
    seen_chat_topics: dict[tuple[int, int], str] = {}
    for entry in items:
        if not isinstance(entry, dict):
            continue
        pid = str(entry["project_id"])
        chat_id = int(entry["tg_chat_id"])
        raw_default_tid = entry.get("default_thread_id")
        default_tid = int(raw_default_tid) if raw_default_tid is not None else None
        topic_ids = frozenset(int(x) for x in entry.get("topic_ids", ()))
        for tid in topic_ids | ({default_tid} if default_tid is not None else set()):
            prev = seen_chat_topics.get((chat_id, tid))
            if prev is not None and prev != pid:
                raise ValueError(
                    f"duplicate static topic_id {tid} in chat {chat_id} claimed by '{prev}' and '{pid}'"
                )
            seen_chat_topics[(chat_id, tid)] = pid
        raw_announce_tid = entry.get("announce_thread_id")
        announce_tid = int(raw_announce_tid) if raw_announce_tid is not None else None
        raw_ops_tid = entry.get("ops_thread_id")
        ops_tid = int(raw_ops_tid) if raw_ops_tid is not None else None
        if "deploy_workflow" in entry:
            raw_dw = entry["deploy_workflow"]
            deploy_workflow = "" if raw_dw is None else str(raw_dw)
        else:
            deploy_workflow = "deploy-staging.yml"
        staging_branch = str(entry.get("staging_branch", "main"))
        pr_approvals = parse_pr_approval_policy(entry, staging_branch=staging_branch)
        release_flow = entry.get("release_flow", False)
        if type(release_flow) is not bool:
            raise ValueError("release_flow must be a boolean")
        if pr_approvals.enabled and any(
            r.enabled and r.execution_mode == ApprovalExecutionMode.AUTO_ON_ARCH_PASS
            for r in pr_approvals.rules
        ) and not (release_flow or pr_approvals.require_arch_review):
            raise ValueError(
                "pr_approvals auto_on_arch_pass requires release_flow or pr_approvals.require_arch_review"
            )
        out[pid] = ProjectConfig(
            project_id=pid,
            tg_chat_id=chat_id,
            repo=str(entry["repo"]),
            local_path=str(entry["local_path"]),
            worktree_root=str(entry["worktree_root"]),
            staging_branch=staging_branch,
            staging_url=str(entry.get("staging_url", "")),
            deploy_workflow=deploy_workflow,
            ui_globs=tuple(entry.get("ui_globs", ("**/*.tsx", "**/*.css", "**/tokens.json", "DESIGN.md"))),
            arch_globs=tuple(
                entry.get("arch_globs", ("package.json", "pyproject.toml", "**/openapi.yaml", "CONSTRAINTS.md"))
            ),
            security_globs=tuple(entry.get("security_globs", DEFAULT_SECURITY_GLOBS)),
            owner_tg_ids=frozenset(int(x) for x in entry.get("owner_tg_ids", ())),
            collaborator_tg_ids=frozenset(int(x) for x in entry.get("collaborator_tg_ids", ())),
            feature_topic_ids=frozenset(int(x) for x in entry.get("feature_topic_ids", ())),
            default_thread_id=default_tid,
            topic_ids=topic_ids,
            announce_thread_id=announce_tid,
            ops_thread_id=ops_tid,
            watch_releases=bool(entry.get("watch_releases", True)),
            release_flow=release_flow,
            watch_new_issues=bool(entry.get("watch_new_issues", True)),
            pr_approvals=pr_approvals,
            description=str(entry.get("description", "")),
            project_board_url=str(entry.get("project_board_url", "")),
            tg_ui_mode="plain" if str(entry.get("tg_ui_mode", "html")).lower() == "plain" else "html",
            enable_pinned_dashboards=bool(entry.get("enable_pinned_dashboards", True)),
            enable_reactions=bool(entry.get("enable_reactions", False)),
            project_board_name=str(entry.get("project_board_name", "")),
            enable_intake_flow=bool(entry.get("enable_intake_flow", False)),
            enable_auto_topics=bool(entry.get("enable_auto_topics", False)),
        )
    return out


