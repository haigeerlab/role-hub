"""L2 tests for telegram, github, git_worktree, agy_runner, ipc_server, and memos adapters."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from role_hub.adapters.agy_runner import (
    AgyRunner,
    build_agy_command,
    build_isolated_env,
    parse_stream_json,
)
from role_hub.adapters.git_worktree import (
    allocate_free_port,
    cleanup_sandbox_dir,
    create_sandbox_dir,
    get_dirty_files,
    inspect_git_repo_identity,
    verify_safe_delete_target,
)
from role_hub.adapters.github import GitHubAdapter
from role_hub.adapters.ipc_server import (
    BridgeIpcServer,
    generate_and_save_client_token,
    send_ipc_request,
)
from role_hub.adapters.memos import append_conflict_memo
from role_hub.adapters.telegram import TelegramAdapter
from role_hub.core.models import ErrorCode, ok_envelope


class TestAdapters(unittest.TestCase):
    def test_t4_pending_description_fetched_only_for_candidate_head(self) -> None:
        head = "a" * 40
        calls = []
        status = {"context": "autopilot/t4-guard", "state": "PENDING"}
        desc = "请评论 /t4-approve main:aaaaaaaaaaaa 放行 [t4-approval-required]"
        pr = {"number": 3, "headRefOid": head, "statusCheckRollup": [status]}
        payload = {"sha": head, "statuses": [dict(status, state="pending", description=desc)]}

        def run(argv, timeout):
            calls.append(argv)
            if argv[1] == "api":
                self.assertEqual(argv[2], f"repos/org/proj/commits/{head}/status")
                result = payload
            elif argv[2] == "list":
                result = [pr, dict(pr, statusCheckRollup=[dict(status, state="SUCCESS")]),
                          dict(pr, statusCheckRollup=[{"name": "ci", "status": "IN_PROGRESS"}])]
            else:
                result = pr
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(result))

        gh = GitHubAdapter(runner=run)
        prs = gh.list_open_prs_with_status("org/proj")
        self.assertEqual(prs[0]["statusCheckRollup"][0].get("description"), desc)
        self.assertEqual(len(calls), 2)
        self.assertEqual(gh.get_pr_with_status("org/proj", 3)["statusCheckRollup"][0].get("description"), desc)
        payload["sha"] = "b" * 40
        self.assertFalse(gh.get_pr_with_status("org/proj", 3)["statusCheckRollup"][0].get("description"))
        payload["sha"] = head
        payload["statuses"][0]["state"] = "failure"
        self.assertFalse(gh.get_pr_with_status("org/proj", 3)["statusCheckRollup"][0].get("description"))

        # List polling stays cheap. Only the live candidate lookup needs the successful guard reason.
        status["state"] = "SUCCESS"
        payload["statuses"][0].update(state="success", description="t4-guard [non-t4]")
        result = gh.get_pr_with_status("org/proj", 3)
        self.assertEqual(result["statusCheckRollup"][0].get("description"), "t4-guard [non-t4]")
        payload["statuses"][0]["state"] = "pending"
        self.assertFalse(gh.get_pr_with_status("org/proj", 3)["statusCheckRollup"][0].get("description"))

    def test_telegram_prefix_and_redaction(self) -> None:
        fake_tok = "12345678" + ":" + "mock_fake_tg_secret_987654"
        sent: list[dict[str, object]] = []

        def fake_post(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            sent.append({"url": url, "payload": payload})
            return {"ok": True, "result": {"message_id": 1}}

        tg = TelegramAdapter(fake_tok, http_post=fake_post)
        tg.send_message(-1001, f"leak {fake_tok}", role_id="designer", thread_id=5)
        payload_obj = sent[0]["payload"]
        assert isinstance(payload_obj, dict)
        text = payload_obj["text"]
        self.assertTrue(str(text).startswith("【设计师】"))
        self.assertNotIn(fake_tok, str(text))

        def fail_post(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            raise OSError(f"boom {fake_tok}")

        tg_fail = TelegramAdapter(fake_tok, http_post=fail_post)
        with self.assertRaises(RuntimeError) as ctx:
            tg_fail.get_me()
        self.assertNotIn(fake_tok, str(ctx.exception))

    def test_telegram_silent_and_edit_message_text(self) -> None:
        fake_tok = "12345678" + ":" + "mock_fake_tg_secret_654321"
        calls: list[tuple[str, dict[str, object]]] = []

        def fake_post(url: str, payload: dict[str, object], timeout: float) -> dict[str, object]:
            method = url.rsplit("/", 1)[-1]
            calls.append((method, payload))
            if method == "editMessageText" and payload.get("message_id") == 99:
                return {"ok": False, "description": "Bad Request: message is not modified"}
            return {"ok": True, "result": {"message_id": int(payload.get("message_id", 42))}}

        tg = TelegramAdapter(fake_tok, http_post=fake_post)
        tg.send_message(-1001, "quiet", thread_id=3, disable_notification=True)
        self.assertEqual(calls[0][0], "sendMessage")
        self.assertTrue(calls[0][1].get("disable_notification"))

        tg.send_message(-1001, "loud")
        self.assertNotIn("disable_notification", calls[1][1])

        edited = tg.edit_message_text(-1001, 42, f"updated {fake_tok}", role_id="qa")
        self.assertEqual(calls[2][0], "editMessageText")
        self.assertEqual(edited["message_id"], 42)
        self.assertNotIn(fake_tok, str(calls[2][1]["text"]))

        unchanged = tg.edit_message_text(-1001, 99, "same")
        self.assertEqual(unchanged, {"message_id": 99, "unchanged": True})

    def test_github_release_and_pr_status_argv(self) -> None:
        captured: list[list[str]] = []

        def fake_run(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            captured.append(argv)
            out = "{}" if "view" in argv else "[]"
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

        gh = GitHubAdapter(runner=fake_run)
        self.assertEqual(gh.list_releases("haigeerlab/demo", limit=3), [])
        self.assertEqual(gh.get_release("haigeerlab/demo", "v1.0.0"), {})
        self.assertEqual(gh.list_open_prs_with_status("haigeerlab/demo", limit=5), [])
        self.assertEqual(gh.get_pr_with_status("haigeerlab/demo", 42), {})
        gh.merge_pr("haigeerlab/demo", 42, method="squash", head_sha="a" * 40, delete_branch=True)
        gh.merge_pr("haigeerlab/demo", 42, method="merge", head_sha="a" * 40, delete_branch=False)
        self.assertEqual(captured[0][:4], ["gh", "release", "list", "--repo"])
        self.assertEqual(captured[0][-1], "tagName,name,isDraft,isPrerelease,publishedAt")
        self.assertEqual(captured[1][:4], ["gh", "release", "view", "v1.0.0"])
        self.assertEqual(captured[2][:4], ["gh", "pr", "list", "--repo"])
        pr_fields = captured[2][-1].split(",")
        for f in ("baseRefName", "isDraft", "autoMergeRequest", "mergeStateStatus", "isCrossRepository"):
            self.assertIn(f, pr_fields)
        self.assertEqual(captured[3][:4], ["gh", "pr", "view", "42"])
        self.assertEqual(
            captured[4],
            [
                "gh", "pr", "merge", "42", "--repo", "haigeerlab/demo",
                "--squash", "--match-head-commit", "a" * 40, "--delete-branch",
            ],
        )
        self.assertNotIn("--admin", captured[4])
        self.assertNotIn("--auto", captured[4])
        self.assertNotIn("--delete-branch", captured[5])
        with self.assertRaises(ValueError):
            gh.get_pr_with_status("haigeerlab/demo", 0)
        with self.assertRaises(ValueError):
            gh.merge_pr("haigeerlab/demo", 0, method="squash", head_sha="a" * 40)
        with self.assertRaises(ValueError):
            gh.merge_pr("haigeerlab/demo", 42, method="admin", head_sha="a" * 40)
        with self.assertRaises(ValueError):
            gh.merge_pr("haigeerlab/demo", 42, method="squash", head_sha="short")

        # Malformed JSON from gh CLI normalizes to RuntimeError
        def bad_json_run(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(argv, 0, stdout="{broken", stderr="")

        gh_bad = GitHubAdapter(runner=bad_json_run)
        with self.assertRaises(RuntimeError):
            gh_bad.list_open_prs_with_status("haigeerlab/demo")
        with self.assertRaises(RuntimeError):
            gh_bad.get_pr_with_status("haigeerlab/demo", 42)

    def test_github_argv_body_file_safety(self) -> None:
        captured: list[list[str]] = []
        body_contents: list[str] = []

        def fake_run(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
            captured.append(argv)
            if "--body-file" in argv:
                bf = Path(argv[argv.index("--body-file") + 1])
                body_contents.append(bf.read_text(encoding="utf-8"))
            return subprocess.CompletedProcess(argv, 0, stdout='{"number":1}', stderr="")

        gh = GitHubAdapter(runner=fake_run)
        nasty = "$(id) ' OR 1=1 --"
        gh.comment_issue("haigeerlab/pilot", 1, nasty)
        self.assertIn("--body-file", captured[0])
        self.assertEqual(body_contents[0], nasty)
        self.assertNotIn(nasty, " ".join(captured[0]))

    def test_worktree_sandbox_three_check_and_free_port(self) -> None:
        port = allocate_free_port()
        self.assertGreater(port, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "sandbox"
            sb = create_sandbox_dir(root, "tsk_1")
            ok, reason = cleanup_sandbox_dir(sb, root, "tsk_1")
            self.assertTrue(ok, reason)
            self.assertFalse(sb.exists())

            # Mismatched task_id rejected
            sb2 = create_sandbox_dir(root, "tsk_real")
            ok2, _ = cleanup_sandbox_dir(sb2, root, "tsk_wrong")
            self.assertFalse(ok2)
            self.assertTrue(sb2.exists())

            # Root itself rejected
            ok_root, _, _ = verify_safe_delete_target(root, root)
            self.assertFalse(ok_root)

            # Symlink target rejected
            outside = Path(tmp) / "outside"
            outside.mkdir()
            link = root / "evil_link"
            link.symlink_to(outside)
            ok_link, _, _ = verify_safe_delete_target(link, root)
            self.assertFalse(ok_link)
            self.assertTrue(outside.exists())

            # Git dirty scan in temp repo
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            (repo / "dirty.txt").write_text("x", encoding="utf-8")
            self.assertIn("dirty.txt", get_dirty_files(repo))

    def test_agy_runner_flags_env_stream_and_timeout(self) -> None:
        argv = build_agy_command(
            "hello", "schema.json", mode="plan", effort="low", timeout_sec=30, conversation_id="c1"
        )
        self.assertNotIn("--server", argv)
        self.assertIn("--sandbox", argv)
        self.assertIn("-r", argv)

        env = build_isolated_env(
            "/tmp/empty_gh",
            base_env={
                "PATH": "/usr/bin",
                "TG_BOT_TOKEN": "mock-tg",
                "ROLE_HUB_BRIDGE_TOKEN": "mock-bridge",
                "GH_TOKEN": "mock-gh-write",
            },
        )
        self.assertNotIn("TG_BOT_TOKEN", env)
        self.assertNotIn("ROLE_HUB_BRIDGE_TOKEN", env)
        self.assertNotIn("GH_TOKEN", env)
        self.assertEqual(env["GH_CONFIG_DIR"], "/tmp/empty_gh")

        ndjson = "\n".join(
            [
                json.dumps({"event": "init", "conversation_id": "conv-1"}),
                json.dumps(
                    {
                        "event": "result",
                        "result": {
                            "conversation_id": "conv-1",
                            "status": "SUCCESS",
                            "structured_output": {"role": "qa", "status": "PASS"},
                            "usage": {"total_tokens": 10},
                        },
                    }
                ),
            ]
        )
        out, cid, usage = parse_stream_json(ndjson)
        self.assertEqual(out, {"role": "qa", "status": "PASS"})
        self.assertEqual(cid, "conv-1")
        self.assertEqual(usage["total_tokens"], 10)

        # Health probe & timeout using python stub binary
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "fake_agy.py"
            stub.write_text(
                f"#!{sys.executable}\nimport sys, time\n"
                "if 'usage' in sys.argv: print('Quota OK'); sys.exit(0)\n"
                "time.sleep(20)\n",
                encoding="utf-8",
            )
            os.chmod(stub, 0o755)
            runner = AgyRunner(agy_bin=str(stub))
            self.assertTrue(runner.check_health()["ok"])
            res = runner.run_role(
                "hi",
                "s.json",
                cwd=tmp,
                empty_gh_config_dir=tmp,
                timeout_sec=1,
                subprocess_grace_sec=0.0,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["error_code"], ErrorCode.ERR_TIMEOUT.value)
            self.assertEqual(res["timeout_kind"], "EXEC_TIMEOUT")

    def test_memos_append(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = append_conflict_memo("pilot-app", issue_id=12, overlapping_files=["a.py"], memos_root=tmp)
            self.assertIn("#12", path.read_text(encoding="utf-8"))
            with self.assertRaises(ValueError):
                append_conflict_memo("../bad", issue_id=1, overlapping_files=[], memos_root=tmp)

    def test_ipc_server_permissions_and_auth(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="rh-ipc-") as tmp:
            sock_path = Path(tmp) / "bridge.sock"
            tok_path = Path(tmp) / "bridge.token"
            token = generate_and_save_client_token(tok_path)
            self.assertEqual(stat.S_IMODE(tok_path.stat().st_mode), 0o600)

            async def handler(req: dict[str, object]) -> dict[str, object]:
                return ok_envelope({"echo": req["action"]}).to_dict()

            async def run_test() -> None:
                srv = BridgeIpcServer(sock_path, token, handler)
                await srv.start()
                try:
                    self.assertEqual(stat.S_IMODE(sock_path.stat().st_mode), 0o600)
                    good = await asyncio.to_thread(
                        send_ipc_request, sock_path, token, {"schemaVersion": 1, "action": "status"}
                    )
                    self.assertTrue(good["ok"])
                    bad = await asyncio.to_thread(
                        send_ipc_request, sock_path, "wrong-token", {"schemaVersion": 1, "action": "status"}
                    )
                    self.assertFalse(bad["ok"])
                    self.assertEqual(bad["error"]["code"], ErrorCode.ERR_AUTH_DENIED.value)
                finally:
                    await srv.stop()

            asyncio.run(run_test())

    def test_inspect_git_repo_identity_worktree_and_symlink_guards(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="rh-id-") as tmp:
            root = Path(tmp)
            main_repo = root / "main-repo"
            main_repo.mkdir()
            sub_dir = main_repo / "src"
            sub_dir.mkdir()
            wt_dir = root / "wt-branch"

            def git_cmd(cwd: Path, *args: str) -> None:
                subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)

            git_cmd(main_repo, "init", "-b", "main")
            git_cmd(main_repo, "config", "user.email", "t@example.com")
            git_cmd(main_repo, "config", "user.name", "Tester")
            (sub_dir / "app.py").write_text("print(1)\n", encoding="utf-8")
            git_cmd(main_repo, "add", ".")
            git_cmd(main_repo, "commit", "-m", "init")
            git_cmd(main_repo, "remote", "add", "origin", "https://github.com/org/demo.git")
            git_cmd(main_repo, "worktree", "add", "-b", "feat/x", str(wt_dir), "HEAD")

            expected_main = str(main_repo.resolve())
            ident_main, err = inspect_git_repo_identity(main_repo)
            self.assertIsNone(err)
            assert ident_main is not None
            self.assertEqual(ident_main["main_repo_root"], expected_main)
            self.assertEqual(ident_main["origin_slug"], "org/demo")

            ident_sub, err_sub = inspect_git_repo_identity(sub_dir)
            self.assertIsNone(err_sub)
            assert ident_sub is not None
            self.assertEqual(ident_sub["main_repo_root"], expected_main)

            ident_wt, err_wt = inspect_git_repo_identity(wt_dir)
            self.assertIsNone(err_wt)
            assert ident_wt is not None
            self.assertEqual(ident_wt["main_repo_root"], expected_main)
            self.assertEqual(ident_wt["origin_slug"], "org/demo")

            # Repo without origin remote
            no_origin = root / "no-origin"
            no_origin.mkdir()
            git_cmd(no_origin, "init", "-b", "main")
            ident_no, err_no = inspect_git_repo_identity(no_origin)
            self.assertIsNone(err_no)
            assert ident_no is not None
            self.assertIsNone(ident_no["origin_slug"])

            # Non-git directory, non-existent path, file path
            plain = root / "plain"
            plain.mkdir()
            self.assertIn("not inside a git", inspect_git_repo_identity(plain)[1] or "")
            self.assertIn("does not exist", inspect_git_repo_identity(root / "missing")[1] or "")
            f_path = root / "file.txt"
            f_path.write_text("hi", encoding="utf-8")
            self.assertIn("not a directory", inspect_git_repo_identity(f_path)[1] or "")

            # Symlink target and symlink parent rejected
            sym_repo = root / "sym-repo"
            sym_repo.symlink_to(main_repo)
            self.assertIn("symlink", inspect_git_repo_identity(sym_repo)[1] or "")
            self.assertIn("symlink", inspect_git_repo_identity(sym_repo / "src")[1] or "")

            # Symlink .git entry rejected
            fake_sym_git = root / "sym-git"
            fake_sym_git.mkdir()
            (fake_sym_git / ".git").symlink_to(main_repo / ".git")
            self.assertIn("symlink .git", inspect_git_repo_identity(fake_sym_git)[1] or "")

            # Fake plain-text .git pointer file aiming at main repo's .git rejected
            fake_ptr = root / "fake-shell"
            fake_ptr.mkdir()
            (fake_ptr / ".git").write_text(f"gitdir: {main_repo / '.git'}\n", encoding="utf-8")
            self.assertIn("fake .git pointer", inspect_git_repo_identity(fake_ptr)[1] or "")

            # Separate git dir (non-.git common_path.name) rejected fail-closed
            sep_work = root / "sep-work"
            sep_git = root / "sep-git-meta"
            subprocess.run(
                ["git", "init", "-b", "main", "--separate-git-dir", str(sep_git), str(sep_work)],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("non-standard git common directory", inspect_git_repo_identity(sep_work)[1] or "")

            # Ambient GIT_DIR env override must not hijack identity lookup
            old_git_dir = os.environ.get("GIT_DIR")
            os.environ["GIT_DIR"] = str(main_repo / ".git")
            try:
                self.assertIn("not inside a git", inspect_git_repo_identity(plain)[1] or "")
            finally:
                if old_git_dir is None:
                    os.environ.pop("GIT_DIR", None)
                else:
                    os.environ["GIT_DIR"] = old_git_dir
