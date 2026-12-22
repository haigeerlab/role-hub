"""Run role package checks against gateway-provided evidence."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from role_hub.adapters.git_worktree import cleanup_sandbox_dir, create_sandbox_dir
from role_hub.core.models import RoleId


async def run_role_check(
    dispatcher: Any, task_id: str, role_id: str, workdir: Path, structured_output: dict[str, Any],
    artifacts: tuple[str, ...], report_path: str | Path | None, changed_files: list[str] | None,
    diff_text: str | None, pr_body: str | None, test_exit_code: int | None, managed_delivery: bool,
) -> subprocess.CompletedProcess[str] | None:
    check_script = dispatcher.roles_dir / role_id / "check.py"
    if check_script.exists():
        res_file = create_sandbox_dir(dispatcher.sandbox_root, f"{task_id}-chk")
        try:
            rj = res_file / "result.json"
            rj.write_text(json.dumps(structured_output), encoding="utf-8")
            if dispatcher._check_runner is not None:
                chk = dispatcher._check_runner(check_script, rj, workdir)
            else:
                cmd_args = [
                    sys.executable,
                    str(check_script),
                    "--result",
                    str(rj),
                    "--workspace",
                    str(workdir),
                ]
                if role_id == RoleId.QA.value:
                    resolved_report: Path | None = Path(report_path) if report_path else None
                    if resolved_report is None:
                        for art in artifacts:
                            if art.lower().endswith((".json", ".xml")):
                                cand = (workdir / art).resolve()
                                if cand.is_relative_to(workdir.resolve()) and cand.is_file():
                                    resolved_report = cand
                                    break
                    if resolved_report is not None:
                        cmd_args.extend(["--report", str(resolved_report)])
                    if diff_text is not None:
                        diff_file = res_file / "test.diff"
                        diff_file.write_text(diff_text, encoding="utf-8")
                        cmd_args.extend(["--diff", str(diff_file)])
                elif role_id in (RoleId.ARCHITECT.value, RoleId.SECURITY.value):
                    cf_file = res_file / "changed_files.txt"
                    cf_file.write_text("\n".join(changed_files or []), encoding="utf-8")
                    cmd_args.extend(["--changed-files", str(cf_file)])
                elif role_id == RoleId.DEV_HOTFIX.value:
                    pr_file = res_file / "pr_body.md"
                    pr_file.write_text(pr_body or "", encoding="utf-8")
                    cmd_args.extend(["--pr-body", str(pr_file)])
                    if managed_delivery and test_exit_code is None:
                        cmd_args.append("--pending-ci")
                    else:
                        exit_code = 0 if test_exit_code is None else test_exit_code
                        cmd_args.extend(["--test-exit-code", str(exit_code)])
                chk = await asyncio.to_thread(
                    subprocess.run,
                    cmd_args,
                    capture_output=True,
                    text=True,
                    shell=False,
                    check=False,
                )
        finally:
            cleanup_sandbox_dir(res_file, dispatcher.sandbox_root, f"{task_id}-chk")
        return chk
    return None
