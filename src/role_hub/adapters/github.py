"""GitHub CLI adapter with strict argv-list execution and --body-file safety (C06, AB-02)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from role_hub.adapters import github_pr, github_release, release_authorization
from role_hub.core.models import STANDARD_GITHUB_LABELS
from role_hub.core.parsers import redact_secrets
from role_hub.core.tickets import compute_missing_labels

RunnerFn = Callable[[list[str], float], subprocess.CompletedProcess[str]]
_ISSUE_URL_NUM_RE = re.compile(r"/issues/(\d+)(?:\D|$)")


def parse_issue_number_from_url(url: str) -> int | None:
    """Extract numeric issue id from a GitHub issue URL."""
    match = _ISSUE_URL_NUM_RE.search(url or "")
    return int(match.group(1)) if match else None


def _default_runner(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        shell=False,
        check=False,
    )


class GitHubAdapter:
    """Thin gh CLI wrapper separating read-only queries from gateway-authorized mutations."""

    def __init__(self, *, gh_bin: str = "gh", runner: RunnerFn | None = None) -> None:
        self._gh_bin = gh_bin
        self._runner = runner or _default_runner

    def _run(self, args: list[str], *, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
        argv = [self._gh_bin, *args]
        proc = self._runner(argv, timeout)
        if proc.returncode != 0:
            err = redact_secrets((proc.stderr or proc.stdout or "").strip())
            raise RuntimeError(f"gh command failed (rc={proc.returncode}): {err}")
        return proc

    def _write_temp_body(self, body: str) -> Path:
        fd, raw_path = tempfile.mkstemp(prefix="role-hub-gh-body-", suffix=".md")
        path = Path(raw_path)
        try:
            os.chmod(path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(body)
        except Exception:
            path.unlink(missing_ok=True)
            raise
        return path

    # --- Read-only operations ---
    def check_auth(self, *, hostname: str = "github.com") -> dict[str, Any]:
        proc = self._runner([self._gh_bin, "auth", "status", "--active", "--hostname", hostname], 10.0)
        raw_out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        has_project = False
        for line in raw_out.splitlines():
            match = re.search(r"Token scopes:\s*(.+)$", line, flags=re.IGNORECASE)
            if match:
                scopes = {tok.strip().strip("'\"").lower() for tok in match.group(1).split(",")}
                if "project" in scopes:
                    has_project = True
                    break
        return {
            "ok": proc.returncode == 0,
            "summary": redact_secrets(raw_out.strip()[:240]),
            "has_project_scope": has_project,
        }

    def list_labels(self, repo: str, *, limit: int = 100) -> list[dict[str, Any]]:
        proc = self._run(
            [
                "label",
                "list",
                "--repo",
                repo,
                "--limit",
                str(limit),
                "--json",
                "name,color,description",
            ]
        )
        data = json.loads(proc.stdout)
        return data if isinstance(data, list) else []

    async def alist_labels(self, repo: str, *, limit: int = 100) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_labels, repo, limit=limit)

    def ensure_labels(
        self,
        repo: str,
        labels: list[dict[str, str]] | tuple[dict[str, str], ...] = STANDARD_GITHUB_LABELS,
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        existing = self.list_labels(repo)
        existing_names = {str(item.get("name") or "") for item in existing if isinstance(item, dict)}
        missing = compute_missing_labels(existing_names, tuple(labels))
        created: list[str] = []
        if not dry_run:
            for spec in missing:
                self._run(
                    [
                        "label",
                        "create",
                        spec["name"],
                        "--repo",
                        repo,
                        "--color",
                        spec["color"],
                        "--description",
                        spec["description"],
                    ]
                )
                created.append(spec["name"])
        return {
            "repo": repo,
            "existingCount": len(existing_names),
            "missing": [spec["name"] for spec in missing],
            "created": created,
            "dryRun": dry_run,
        }

    async def aensure_labels(
        self,
        repo: str,
        labels: list[dict[str, str]] | tuple[dict[str, str], ...] = STANDARD_GITHUB_LABELS,
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self.ensure_labels, repo, labels, dry_run=dry_run)

    def get_issue(self, repo: str, issue_id: int) -> dict[str, Any]:
        proc = self._run(
            [
                "issue",
                "view",
                str(issue_id),
                "--repo",
                repo,
                "--json",
                "number,title,body,state,labels,url,parent,subIssues,subIssuesSummary,blockedBy,blocking",
            ]
        )
        return json.loads(proc.stdout)

    async def aget_issue(self, repo: str, issue_id: int) -> dict[str, Any]:
        return await asyncio.to_thread(self.get_issue, repo, issue_id)

    def list_issues(self, repo: str, *, state: str = "open", limit: int = 50) -> list[dict[str, Any]]:
        proc = self._run(
            [
                "issue",
                "list",
                "--repo",
                repo,
                "--state",
                state,
                "--limit",
                str(limit),
                "--json",
                "number,title,state,labels,url,author,createdAt,parent,subIssuesSummary",
            ]
        )
        data = json.loads(proc.stdout)
        return data if isinstance(data, list) else []

    async def alist_issues(self, repo: str, *, state: str = "open", limit: int = 50) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_issues, repo, state=state, limit=limit)

    def list_releases(self, repo: str, *, limit: int = 5) -> list[dict[str, Any]]:
        proc = self._run(
            [
                "release",
                "list",
                "--repo",
                repo,
                "--limit",
                str(limit),
                "--json",
                "tagName,name,isDraft,isPrerelease,publishedAt",
            ]
        )
        data = json.loads(proc.stdout)
        return data if isinstance(data, list) else []

    async def alist_releases(self, repo: str, *, limit: int = 5) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_releases, repo, limit=limit)

    def get_release(self, repo: str, tag: str) -> dict[str, Any]:
        proc = self._run(
            [
                "release",
                "view",
                tag,
                "--repo",
                repo,
                "--json",
                "tagName,name,body,url,publishedAt,isDraft,isPrerelease",
            ]
        )
        return json.loads(proc.stdout)

    async def aget_release(self, repo: str, tag: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.get_release, repo, tag)

    async def aclose_registered_branch_prs(self, repo: str, branch: str, head: str) -> None:
        await asyncio.to_thread(github_pr.close_registered_branch_prs, self._run, repo, branch, head)

    async def aversion_at(self, repo: str, path: str, head: str) -> str:
        return await asyncio.to_thread(release_authorization.version_at, self._run, repo, path, head)

    async def arelease_snapshot(self, repo: str, base: str, profile: dict[str, str]) -> dict[str, Any] | None:
        return await asyncio.to_thread(release_authorization.release_snapshot, self._run, repo, base, profile)

    async def alist_merged_prs(self, repo: str) -> list[dict[str, Any]]:
        return await asyncio.to_thread(github_release.list_merged_prs, self._run, repo)

    async def aresolve_release_commit(self, repo: str, tag: str) -> str:
        return await asyncio.to_thread(github_release.resolve_release_commit, self._run, repo, tag)

    async def aincludes_commit(self, repo: str, ancestor: str, target: str) -> bool:
        return await asyncio.to_thread(github_release.includes_commit, self._run, repo, ancestor, target)

    def list_open_prs_with_status(self, repo: str, *, limit: int = 50) -> list[dict[str, Any]]:
        return github_pr.list_open_prs_with_status(self._run, repo, limit=limit)

    async def alist_open_prs_with_status(self, repo: str, *, limit: int = 50) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_open_prs_with_status, repo, limit=limit)

    def get_pr_with_status(self, repo: str, pr_number: int) -> dict[str, Any]:
        return github_pr.get_pr_with_status(self._run, repo, pr_number)

    async def aget_pr_with_status(self, repo: str, pr_number: int) -> dict[str, Any]:
        return await asyncio.to_thread(self.get_pr_with_status, repo, pr_number)

    async def aensure_managed_pr(self, repo: str, base: str, branch: str, head: str, issue_id: int) -> dict[str, Any]:
        return await asyncio.to_thread(github_pr.ensure_managed_pr, self._run, self._write_temp_body,
                                       repo, base, branch, head, issue_id)

    def merge_pr(
        self,
        repo: str,
        pr_number: int,
        *,
        method: str = "squash",
        head_sha: str,
        delete_branch: bool = True,
    ) -> None:
        github_pr.merge_pr(self._run, repo, pr_number, method=method, head_sha=head_sha, delete_branch=delete_branch)

    async def amerge_pr(
        self,
        repo: str,
        pr_number: int,
        *,
        method: str = "squash",
        head_sha: str,
        delete_branch: bool = True,
    ) -> None:
        await asyncio.to_thread(
            self.merge_pr,
            repo,
            pr_number,
            method=method,
            head_sha=head_sha,
            delete_branch=delete_branch,
        )

    def list_deploy_runs(self, repo: str, workflow: str, *, limit: int = 10) -> list[dict[str, Any]]:
        proc = self._run(
            [
                "run",
                "list",
                "--repo",
                repo,
                "--workflow",
                workflow,
                "--limit",
                str(limit),
                "--json",
                "databaseId,headSha,status,conclusion,createdAt,updatedAt",
            ]
        )
        data = json.loads(proc.stdout)
        return data if isinstance(data, list) else []

    async def alist_deploy_runs(self, repo: str, workflow: str, *, limit: int = 10) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_deploy_runs, repo, workflow, limit=limit)

    def list_recent_commits(self, repo: str, *, branch: str = "", limit: int = 10) -> list[dict[str, str]]:
        """Read-only fetch of recent default-branch commits via gh api (zero shell)."""
        endpoint = f"repos/{repo}/commits?per_page={max(1, min(30, int(limit)))}"
        if branch.strip():
            encoded_branch = urllib.parse.quote(branch.strip(), safe="")
            endpoint = f"{endpoint}&sha={encoded_branch}"
        proc = self._run(["api", endpoint])
        raw = json.loads(proc.stdout)
        if not isinstance(raw, list):
            return []
        out: list[dict[str, str]] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            sha = str(entry.get("sha") or "")[:7]
            commit = entry.get("commit") if isinstance(entry.get("commit"), dict) else {}
            msg = str(commit.get("message") or "").splitlines()
            title = msg[0].strip() if msg else ""
            author = commit.get("committer") if isinstance(commit.get("committer"), dict) else {}
            date = str(author.get("date") or "")
            if sha:
                out.append({"sha": sha, "title": title, "date": date})
        return out

    async def alist_recent_commits(
        self, repo: str, *, branch: str = "", limit: int = 10
    ) -> list[dict[str, str]]:
        return await asyncio.to_thread(self.list_recent_commits, repo, branch=branch, limit=limit)

    # --- Gateway-authorized write operations (--body-file prevents command injection) ---
    def comment_issue(self, repo: str, issue_id: int, body: str) -> None:
        body_path = self._write_temp_body(body)
        try:
            self._run(["issue", "comment", str(issue_id), "--repo", repo, "--body-file", str(body_path)])
        finally:
            body_path.unlink(missing_ok=True)

    async def acomment_issue(self, repo: str, issue_id: int, body: str) -> None:
        await asyncio.to_thread(self.comment_issue, repo, issue_id, body)

    def comment_pr_review_once(self, repo: str, pr_number: int, body: str) -> None:
        result = self._run(["pr", "view", str(pr_number), "--repo", repo, "--json", "comments,isCrossRepository"])
        pr = json.loads(result.stdout)
        if pr.get("isCrossRepository") is not False or not isinstance(pr.get("comments"), list):
            raise RuntimeError("review comment PR identity not verified")
        if any(comment.get("viewerDidAuthor") is True and comment.get("body") == body
               for comment in pr["comments"] if isinstance(comment, dict)):
            return
        body_path = self._write_temp_body(body)
        try:
            self._run(["pr", "comment", str(pr_number), "--repo", repo, "--body-file", str(body_path)])
        finally:
            body_path.unlink(missing_ok=True)

    async def acomment_pr_review_once(self, repo: str, pr_number: int, body: str) -> None:
        await asyncio.to_thread(self.comment_pr_review_once, repo, pr_number, body)

    def create_issue(
        self,
        repo: str,
        title: str,
        body: str,
        labels: list[str] | tuple[str, ...] = (),
        *,
        parent: str | None = None,
        blocked_by: list[str] | tuple[str, ...] = (),
        project: str | None = None,
    ) -> str:
        body_path = self._write_temp_body(body)
        try:
            args = ["issue", "create", "--repo", repo, "--title", title, "--body-file", str(body_path)]
            for lbl in labels:
                args.extend(["--label", lbl])
            if parent and parent.strip():
                args.extend(["--parent", parent.strip()])
            deps = [str(x).strip() for x in blocked_by if str(x).strip()]
            if deps:
                args.extend(["--blocked-by", ",".join(deps)])
            if project and project.strip():
                args.extend(["--project", project.strip()])
            proc = self._run(args)
            return proc.stdout.strip()
        finally:
            body_path.unlink(missing_ok=True)

    async def acreate_issue(
        self,
        repo: str,
        title: str,
        body: str,
        labels: list[str] | tuple[str, ...] = (),
        *,
        parent: str | None = None,
        blocked_by: list[str] | tuple[str, ...] = (),
        project: str | None = None,
    ) -> str:
        return await asyncio.to_thread(
            self.create_issue,
            repo,
            title,
            body,
            labels,
            parent=parent,
            blocked_by=blocked_by,
            project=project,
        )

    def edit_issue_relations(
        self,
        repo: str,
        issue_id: int,
        *,
        body: str | None = None,
        parent: str | None = None,
        add_blocked_by: list[str] | tuple[str, ...] = (),
        add_project: str | None = None,
    ) -> None:
        args = ["issue", "edit", str(issue_id), "--repo", repo]
        body_path: Path | None = None
        if body is not None:
            body_path = self._write_temp_body(body)
            args.extend(["--body-file", str(body_path)])
        try:
            if parent and parent.strip():
                args.extend(["--parent", parent.strip()])
            deps = [str(x).strip() for x in add_blocked_by if str(x).strip()]
            if deps:
                args.extend(["--add-blocked-by", ",".join(deps)])
            if add_project and add_project.strip():
                args.extend(["--add-project", add_project.strip()])
            if len(args) > 5:
                self._run(args)
        finally:
            if body_path is not None:
                body_path.unlink(missing_ok=True)

    async def aedit_issue_relations(
        self,
        repo: str,
        issue_id: int,
        *,
        body: str | None = None,
        parent: str | None = None,
        add_blocked_by: list[str] | tuple[str, ...] = (),
        add_project: str | None = None,
    ) -> None:
        await asyncio.to_thread(
            self.edit_issue_relations,
            repo,
            issue_id,
            body=body,
            parent=parent,
            add_blocked_by=add_blocked_by,
            add_project=add_project,
        )

    def add_labels(self, repo: str, issue_id: int, labels: list[str] | tuple[str, ...]) -> None:
        if not labels:
            return
        args = ["issue", "edit", str(issue_id), "--repo", repo]
        for lbl in labels:
            args.extend(["--add-label", lbl])
        self._run(args)

    async def aadd_labels(self, repo: str, issue_id: int, labels: list[str] | tuple[str, ...]) -> None:
        await asyncio.to_thread(self.add_labels, repo, issue_id, labels)

    def remove_labels(self, repo: str, issue_id: int, labels: list[str] | tuple[str, ...]) -> None:
        if not labels:
            return
        args = ["issue", "edit", str(issue_id), "--repo", repo]
        for lbl in labels:
            args.extend(["--remove-label", lbl])
        self._run(args)

    async def aremove_labels(self, repo: str, issue_id: int, labels: list[str] | tuple[str, ...]) -> None:
        await asyncio.to_thread(self.remove_labels, repo, issue_id, labels)

    def close_issue(self, repo: str, issue_id: int, *, cancelled: bool = False) -> None:
        reason = "not planned" if cancelled else "completed"
        self._run(["issue", "close", str(issue_id), "--repo", repo, "--reason", reason])

    async def aclose_issue(self, repo: str, issue_id: int, *, cancelled: bool = False) -> None:
        await asyncio.to_thread(self.close_issue, repo, issue_id, cancelled=cancelled)

    def reopen_issue(self, repo: str, issue_id: int) -> None:
        self._run(["issue", "reopen", str(issue_id), "--repo", repo])

    async def areopen_issue(self, repo: str, issue_id: int) -> None:
        await asyncio.to_thread(self.reopen_issue, repo, issue_id)
