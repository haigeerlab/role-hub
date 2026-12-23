"""Run role package checks against gateway-provided evidence."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from role_hub.adapters.git_worktree import cleanup_sandbox_dir, create_sandbox_dir
from role_hub.core.models import ErrorCode, RoleId
from role_hub.core.parsers import validate_role_result
from role_hub.orchestrator import issue_control


async def run_role_with_recovery(
    dispatcher: Any, proj: Any, task_id: str, issue_id: int, prompt: str, pack: dict[str, Any],
    workdir: Path, sandbox_dir: Path, effective_mode: str, conv_id: str | None,
    stop_event: threading.Event | None, managed_delivery: bool, reply_thread_id: int | None,
) -> dict[str, Any]:
    """Retry malformed managed development output in the same authorized worktree once."""
    if managed_delivery:
        prompt += (
            "\n\n### Managed development delivery\n"
            "Implement and test the issue in the assigned worktree, then commit all changes. "
            "Return PASS only when the worktree is clean and the solution is complete, "
            "with headSha equal to the full actual commit SHA and signoffAction NONE. "
            "The gateway will push the commit and create the associated PR; "
            "do not push, create a PR, merge, publish, or close the issue yourself."
        )
    for attempt in range(2 if managed_delivery else 1):
        run_res = await dispatcher.agy_runner.arun_role(
            prompt,
            dispatcher.schema_path,
            cwd=workdir,
            empty_gh_config_dir=sandbox_dir,
            mode=effective_mode,
            effort=pack["effort"],
            timeout_sec=pack["timeout_sec"],
            model=pack["model"],
            conversation_id=conv_id,
            on_start=lambda fp: dispatcher.store.update_task_fingerprint(task_id, fp),
            cancel_event=stop_event,
        )
        invalid_result = run_res.get("error_code") == ErrorCode.ERR_CONTRACT_INVALID.value
        if managed_delivery and run_res.get("ok"):
            parsed, validation_error, _ = validate_role_result(run_res.get("structured_output"))
            invalid_result = validation_error is not None or parsed is None
        if (not managed_delivery or not invalid_result or attempt > 0
                or issue_control.blocked(dispatcher, proj, issue_id)
                or (stop_event is not None and stop_event.is_set())):
            break
        dispatcher._enqueue_tg_alert(
            proj, f"#{issue_id} 开发返回结果格式异常，正在自动重试一次，无需人工接手。",
            thread_id=reply_thread_id,
        )
        conv_id = None
        prompt += (
            "\n\nThe previous attempt did not return a valid structured role result. "
            "Inspect the existing worktree and commits, preserve completed work, "
            "finish any remaining authorized work, verify the tests and actual HEAD, "
            "and return the required structured result. Do not repeat completed changes."
        )
    return run_res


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
