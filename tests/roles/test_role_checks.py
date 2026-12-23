"""L4 paired positive/negative tests for all roles/*/check.py scripts."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "roles"


def _run_check(role: str, result: dict[str, object], workspace: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False)
        res_path = Path(fh.name)
    try:
        return subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "roles" / role / "check.py"),
                "--result",
                str(res_path),
                "--workspace",
                str(workspace),
                *extra,
            ],
            capture_output=True,
            text=True,
            shell=False,
            check=False,
        )
    finally:
        res_path.unlink(missing_ok=True)


class TestRoleHarnessChecks(unittest.TestCase):
    def test_product_positive_and_negative(self) -> None:
        ws = FIXTURES
        good = _run_check(
            "product",
            {
                "role": "product",
                "status": "PASS",
                "summary": "PRD ready",
                "artifacts": ["product_valid.md"],
                "checklistItems": [{"id": "PM-1", "checked": True, "text": "Scope — confirmed"}],
                "signoffAction": "NONE",
            },
            ws,
        )
        self.assertEqual(good.returncode, 0, good.stdout)

        bad_close = _run_check("product", {"role": "product", "signoffAction": "REQUEST_CLOSE"}, ws)
        self.assertEqual(bad_close.returncode, 1)

        with tempfile.TemporaryDirectory() as tmp:
            bad_prd = Path(tmp) / "01-prd.md"
            bad_prd.write_text("# Draft\n## 目标\nTODO fill details\n", encoding="utf-8")
            bad = _run_check("product", {"role": "product", "artifacts": ["01-prd.md"]}, Path(tmp))
            self.assertEqual(bad.returncode, 1)
            self.assertIn("non_goals", bad.stdout)

    def test_designer_positive_and_negative(self) -> None:
        good = _run_check(
            "designer",
            {
                "role": "designer",
                "status": "PASS",
                "summary": "Audit passed. Console errors: 0",
                "artifacts": ["designer_valid.md", "shots/desktop.png"],
                "checklistItems": [{"id": "UI-1", "checked": True, "text": "Spacing — fixed"}],
                "signoffAction": "GRANT",
            },
            FIXTURES,
        )
        self.assertEqual(good.returncode, 0, good.stdout)

        bad_close = _run_check("designer", {"role": "designer", "signoffAction": "REQUEST_CLOSE"}, FIXTURES)
        self.assertEqual(bad_close.returncode, 1)

        bad_grant = _run_check(
            "designer",
            {
                "role": "designer",
                "status": "PASS",
                "summary": "looks nice",
                "artifacts": [],
                "checklistItems": [{"id": "UI-1", "checked": False, "text": "Header — off"}],
                "signoffAction": "GRANT",
            },
            FIXTURES,
        )
        self.assertEqual(bad_grant.returncode, 1)

        with tempfile.TemporaryDirectory() as tmp:
            raw_doc = Path(tmp) / "03-design.md"
            raw_doc.write_text("# Doc\nBackground: #ff00aa\n", encoding="utf-8")
            bad_doc = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, Path(tmp))
            self.assertEqual(bad_doc.returncode, 1)
            self.assertIn("unmapped raw color", bad_doc.stdout)

    def test_designer_v02_gates_positive_and_negative(self) -> None:
        base_sections = (
            "## Component & Token Mapping Table\n"
            "| El | Token |\n| --- | --- |\n| bg | var(--color-surface) |\n\n"
            "## 7 Interaction States\n"
            "| State | Rule |\n| --- | --- |\n"
            "| Default | rest |\n| Hover | highlight |\n| Focus | ring |\n"
            "| Disabled | reason |\n| Loading | skeleton |\n| Empty | cta |\n| Error | retry |\n\n"
            "## Responsive Breakpoints\nDesktop >= 1280px, Mobile < 768px.\n\n"
            "## Dark Mode Mapping\nIndependent dark AA checks.\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            doc = ws / "03-design.md"

            # 1) Shallow 7-state keyword list blocked
            doc.write_text(
                "- design_canvas: projects/123\n## Token Mapping\n"
                "- Default / Hover / Focus / Disabled / Loading / Empty / Error\n"
                "## Responsive\nMobile < 768px\n## Dark Mode\nDark tokens\n",
                encoding="utf-8",
            )
            r_shallow = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_shallow.returncode, 1)
            self.assertIn("without substantive specification", r_shallow.stdout)

            # 2) Missing responsive and dark mode sections blocked
            doc.write_text(
                "- design_canvas: projects/123\n## Token Mapping\n"
                "| State | Rule |\n| --- | --- |\n"
                "| Default | a |\n| Hover | b |\n| Focus | c |\n"
                "| Disabled | d |\n| Loading | e |\n| Empty | f |\n| Error | g |\n",
                encoding="utf-8",
            )
            r_missing_sec = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_missing_sec.returncode, 1)
            self.assertIn("missing responsive/breakpoint section", r_missing_sec.stdout)
            self.assertIn("missing dark mode/theme mapping section", r_missing_sec.stdout)

            # 3) Raw gradient blocked; var(...) or exception allowed
            doc.write_text(
                f"- design_canvas: projects/123\n{base_sections}\n"
                "bg: linear-gradient(90deg, #7c3aed, #2563eb)\n",
                encoding="utf-8",
            )
            r_grad = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_grad.returncode, 1)
            self.assertIn("raw gradient with literal color", r_grad.stdout)

            doc.write_text(
                f"- design_canvas: projects/123\n{base_sections}\n"
                "bg: linear-gradient(90deg, var(--c1), var(--c2))\n"
                "scrim: linear-gradient(180deg, rgba(0,0,0,0.6), transparent) # 例外：媒体蒙层\n",
                encoding="utf-8",
            )
            r_grad_ok = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_grad_ok.returncode, 0, r_grad_ok.stdout)

            # 4) Global Token Change: YES (incl. markdown wrappers) requires needs:arch
            for marker in (
                "Global Token Change: YES",
                "- **Global Token Change**: `YES`",
                "- **Global Token Change**: YES",
                "- Global Token Change: `YES`",
                "- **底层共用 Token 变更**：`是`",
            ):
                doc.write_text(f"- design_canvas: projects/123\n{marker}\n{base_sections}", encoding="utf-8")
                r_tok_bad = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
                self.assertEqual(r_tok_bad.returncode, 1, marker)
                self.assertIn("needs:arch", r_tok_bad.stdout)

            doc.write_text(
                f"- design_canvas: projects/123\n- **Global Token Change**: `YES`\n{base_sections}",
                encoding="utf-8",
            )
            r_tok_ok = _run_check(
                "designer",
                {"role": "designer", "summary": "Escalated with needs:arch", "artifacts": ["03-design.md"]},
                ws,
            )
            self.assertEqual(r_tok_ok.returncode, 0, r_tok_ok.stdout)

            # 5) Placeholder design_canvas blocked; real projects/123 or SPEC_ONLY allowed
            for bad_ref in ("pending:stitch/demo", "TBD", "<project-id>", "占位待补"):
                doc.write_text(f"- design_canvas: {bad_ref}\n{base_sections}", encoding="utf-8")
                r_ph = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
                self.assertEqual(r_ph.returncode, 1, bad_ref)
                self.assertIn("placeholder design_canvas reference", r_ph.stdout)

            doc.write_text(f"- design_canvas: TBD (SPEC_ONLY)\n{base_sections}", encoding="utf-8")
            r_spec_only = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_spec_only.returncode, 0, r_spec_only.stdout)

    def test_designer_v03_token_whitelist_and_lineage(self) -> None:
        base_sections = (
            "## Component & Token Mapping Table\n"
            "| El | Token |\n| --- | --- |\n| bg | var(--color-surface) |\n\n"
            "## 7 Interaction States\n"
            "| State | Rule |\n| --- | --- |\n"
            "| Default | rest |\n| Hover | highlight |\n| Focus | ring |\n"
            "| Disabled | reason |\n| Loading | skeleton |\n| Empty | cta |\n| Error | retry |\n\n"
            "## Responsive Breakpoints\nDesktop >= 1280px, Mobile < 768px.\n\n"
            "## Dark Mode Mapping\nIndependent dark AA checks.\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            doc = ws / "03-design.md"
            tokens_payload = {
                "primitive": {"white": "#FFFFFF", "slate900": "#111827", "slate800": "#1F2937"},
                "semantic": {"light": {"brand": "#2563EB"}},
            }

            # With workspace/tokens.json: registered hexes in contrast/semantic context pass (incl. #fff shorthand)
            (ws / "tokens.json").write_text(json.dumps(tokens_payload), encoding="utf-8")
            doc.write_text(
                "- **derived_from**: `plausible-live-demo@1.0.0`\n"
                f"- design_canvas: projects/123\n{base_sections}\n"
                "| Canvas -> Panel | #111827 / #1F2937 | 4.8:1 |\n"
                "| Inverse text | #fff contrast | 15.2:1 |\n",
                encoding="utf-8",
            )
            r_ok = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_ok.returncode, 0, r_ok.stdout)

            # Stray unregistered hex fails even when paired with var(); exception marker allows it
            doc.write_text(
                f"- design_canvas: projects/123\n{base_sections}\n"
                "| Accent | var(--color-brand) #9333EA |\n",
                encoding="utf-8",
            )
            r_stray = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_stray.returncode, 1)
            self.assertIn("unmapped raw color", r_stray.stdout)

            doc.write_text(
                f"- design_canvas: projects/123\n{base_sections}\n"
                "| Accent | var(--color-brand) #9333EA 例外：临时活动徽标 |\n",
                encoding="utf-8",
            )
            r_exc = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_exc.returncode, 0, r_exc.stdout)

            # Registered hex without semantic/contrast context is still blocked
            doc.write_text(
                f"- design_canvas: projects/123\n{base_sections}\n"
                "Random hex #FFFFFF\n",
                encoding="utf-8",
            )
            r_no_ctx = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_no_ctx.returncode, 1)
            self.assertIn("unmapped raw color", r_no_ctx.stdout)

            # Without derived_from (fallback to existing repo design system): passes cleanly
            doc.write_text(
                f"- design_canvas: projects/123\n{base_sections}",
                encoding="utf-8",
            )
            r_no_lineage = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_no_lineage.returncode, 0, r_no_lineage.stdout)

            # Invalid derived_from lineage is blocked
            doc.write_text(
                "- **derived_from**: `bad_id_no_ver`\n"
                f"- design_canvas: projects/123\n{base_sections}",
                encoding="utf-8",
            )
            r_lineage = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_lineage.returncode, 1)
            self.assertIn("invalid derived_from lineage", r_lineage.stdout)

            # Without workspace/tokens.json: preserve v0.2 backward compatibility
            (ws / "tokens.json").unlink()
            doc.write_text(
                f"- design_canvas: projects/123\n{base_sections}\n"
                "Primary: var(--color-brand) (#2563EB)\n",
                encoding="utf-8",
            )
            r_compat_ok = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_compat_ok.returncode, 0, r_compat_ok.stdout)

            doc.write_text(
                f"- design_canvas: projects/123\n{base_sections}\n"
                "Background: #2563EB\n",
                encoding="utf-8",
            )
            r_compat_bad = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_compat_bad.returncode, 1)
            self.assertIn("unmapped raw color", r_compat_bad.stdout)

    def test_architect_positive_and_negative(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cf_ok = Path(tmp) / "ok.txt"
            cf_ok.write_text("docs/adr-001.md\nschemas/openapi.yaml\n", encoding="utf-8")
            good = _run_check(
                "architect",
                {
                    "role": "architect",
                    "signoffAction": "GRANT",
                    "checklistItems": [{"id": "ARCH-1", "checked": True, "text": "Boundary — clean"}],
                },
                Path(tmp),
                "--changed-files",
                str(cf_ok),
            )
            self.assertEqual(good.returncode, 0, good.stdout)

            cf_bad = Path(tmp) / "bad.txt"
            cf_bad.write_text("docs/../src/role_hub/core/models.py\n.github/workflows/ci.yml\n", encoding="utf-8")
            bad = _run_check(
                "architect",
                {
                    "role": "architect",
                    "signoffAction": "GRANT",
                    "checklistItems": [{"id": "ARCH-1", "checked": False, "text": "Fix boundary"}],
                },
                Path(tmp),
                "--changed-files",
                str(cf_bad),
            )
            self.assertEqual(bad.returncode, 1)
            self.assertIn("docs/../src/role_hub/core/models.py", bad.stdout)
            self.assertIn(".github/workflows/ci.yml", bad.stdout)
            self.assertIn("unchecked item [ARCH-1]", bad.stdout)

    def test_dev_hotfix_positive_and_negative(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pr_ok = Path(tmp) / "ok.md"
            pr_ok.write_text("Refs #128\nFixed edge case.", encoding="utf-8")
            good = _run_check(
                "dev-hotfix",
                {"role": "dev-hotfix", "signoffAction": "NONE"},
                Path(tmp),
                "--pr-body",
                str(pr_ok),
                "--test-exit-code",
                "0",
            )
            self.assertEqual(good.returncode, 0, good.stdout)

            pr_bad = Path(tmp) / "bad.md"
            pr_bad.write_text("Fixes #128", encoding="utf-8")
            bad = _run_check(
                "dev-hotfix",
                {"role": "dev-hotfix", "signoffAction": "GRANT"},
                Path(tmp),
                "--pr-body",
                str(pr_bad),
                "--test-exit-code",
                "1",
            )
            self.assertEqual(bad.returncode, 1)

    def test_qa_positive_and_negative(self) -> None:
        good = _run_check(
            "qa",
            {
                "role": "qa",
                "status": "PASS",
                "artifacts": ["shots/home.png"],
                "checklistItems": [{"id": "QA-1", "checked": True, "text": "Flow — verified"}],
                "signoffAction": "REQUEST_CLOSE",
            },
            FIXTURES,
            "--report",
            str(FIXTURES / "qa_report_valid.json"),
        )
        self.assertEqual(good.returncode, 0, good.stdout)

        # Missing independent report must reject PASS
        no_rep = _run_check(
            "qa",
            {"role": "qa", "status": "PASS", "artifacts": ["shots/home.png"], "signoffAction": "REQUEST_CLOSE"},
            FIXTURES,
        )
        self.assertEqual(no_rep.returncode, 1)
        self.assertIn("missing independent test runner report", no_rep.stdout)

        # Anti-cheat diff catching .skip, deleted assertion, weak assertion
        with tempfile.TemporaryDirectory() as tmp:
            diff_file = Path(tmp) / "cheat.diff"
            diff_file.write_text(
                "--- a/test.spec.ts\n"
                "+++ b/test.spec.ts\n"
                "-expect(result).toBe(42)\n"
                "+test.skip('flaky', () => {})\n"
                "+expect(true).toBe(true)\n",
                encoding="utf-8",
            )
            bad_diff = _run_check(
                "qa",
                {"role": "qa", "status": "PASS", "artifacts": ["shots/home.png"]},
                Path(tmp),
                "--diff",
                str(diff_file),
                "--report",
                str(FIXTURES / "qa_report_valid.json"),
            )
            self.assertEqual(bad_diff.returncode, 1)
            self.assertIn("skip/fixme", bad_diff.stdout)
            self.assertIn("deleted existing assertion", bad_diff.stdout)
            self.assertIn("weak assertion", bad_diff.stdout)

            # JUnit XML positive + negative
            junit_ok = Path(tmp) / "junit.xml"
            junit_ok.write_text(
                '<testsuite tests="2" failures="0" errors="0" skipped="0"></testsuite>', encoding="utf-8"
            )
            j_pass = _run_check(
                "qa",
                {"role": "qa", "status": "PASS", "artifacts": ["shots/home.png"]},
                Path(tmp),
                "--report",
                str(junit_ok),
            )
            self.assertEqual(j_pass.returncode, 0, j_pass.stdout)

            junit_child_skip = Path(tmp) / "junit_child_skip.xml"
            junit_child_skip.write_text(
                '<testsuite tests="1"><testcase name="a"><skipped/></testcase></testsuite>',
                encoding="utf-8",
            )
            j_child_fail = _run_check(
                "qa",
                {"role": "qa", "status": "PASS", "artifacts": ["shots/home.png"]},
                Path(tmp),
                "--report",
                str(junit_child_skip),
            )
            self.assertEqual(j_child_fail.returncode, 1)

            junit_skip = Path(tmp) / "junit_skip.xml"
            junit_skip.write_text(
                '<testsuite tests="2" failures="0" errors="0" skipped="1"></testsuite>', encoding="utf-8"
            )
            j_fail = _run_check(
                "qa",
                {"role": "qa", "status": "PASS", "artifacts": ["shots/home.png"]},
                Path(tmp),
                "--report",
                str(junit_skip),
            )
            self.assertEqual(j_fail.returncode, 1)

    def test_security_positive_and_negative(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cf_ok = Path(tmp) / "ok.txt"
            cf_ok.write_text("docs/security-review.md\nspec/security-role.md\n", encoding="utf-8")
            good = _run_check(
                "security",
                {
                    "role": "security",
                    "status": "PASS",
                    "summary": "No security blockers found.",
                    "signoffAction": "GRANT",
                    "checklistItems": [{"id": "SEC-1", "checked": True, "text": "Auth boundary — verified"}],
                },
                Path(tmp),
                "--changed-files",
                str(cf_ok),
            )
            self.assertEqual(good.returncode, 0, good.stdout)

            # Reject REQUEST_CLOSE
            bad_close = _run_check(
                "security",
                {
                    "role": "security",
                    "status": "PASS",
                    "signoffAction": "REQUEST_CLOSE",
                    "checklistItems": [{"id": "SEC-1", "checked": True, "text": "ok"}],
                },
                Path(tmp),
                "--changed-files",
                str(cf_ok),
            )
            self.assertEqual(bad_close.returncode, 1)
            self.assertIn("REQUEST_CLOSE", bad_close.stdout)

            # Reject non-PASS GRANT, invalid SEC ID, unchecked item, forbidden paths
            cf_bad = Path(tmp) / "bad.txt"
            cf_bad.write_text(
                "docs/../src/role_hub/core/models.py\n.github/workflows/ci.yml\nroles/security/check.py\n",
                encoding="utf-8",
            )
            bad_gate = _run_check(
                "security",
                {
                    "role": "security",
                    "status": "FAIL",
                    "signoffAction": "GRANT",
                    "checklistItems": [
                        {"id": "SEC-0", "checked": False, "text": "Invalid id"},
                        {"id": "SEC-1", "checked": False, "text": "Fix auth guard"},
                    ],
                },
                Path(tmp),
                "--changed-files",
                str(cf_bad),
            )
            self.assertEqual(bad_gate.returncode, 1)
            self.assertIn("status=PASS", bad_gate.stdout)
            self.assertIn("SEC-0", bad_gate.stdout)
            self.assertIn("unchecked item [SEC-1]", bad_gate.stdout)
            self.assertIn("docs/../src/role_hub/core/models.py", bad_gate.stdout)
            self.assertIn(".github/workflows/ci.yml", bad_gate.stdout)
            self.assertIn("roles/security/check.py", bad_gate.stdout)

            # Reject secrets and local home paths without echoing plaintext
            fake_tg = "123456789" + ":" + "mock_fake_token_" + "1234567890"
            fake_gh = "ghp" + "_" + "mockfake" + "0" * 16
            fake_sk = "sk" + "-" + "mockproj" + "0" * 16
            fake_bearer = "Bearer " + "mocktokenvalue12345"
            fake_home = "/" + "Users/" + "alice/secret"
            fake_pem = "-----BEGIN " + "PRIVATE KEY-----"
            bad_secrets = _run_check(
                "security",
                {
                    "role": "security",
                    "status": "FAIL",
                    "summary": f"leaked {fake_tg} and {fake_gh}",
                    "ownerReason": f"path {fake_home} and {fake_bearer}",
                    "signoffAction": "NONE",
                    "checklistItems": [
                        {"id": "SEC-1", "checked": False, "text": f"key {fake_sk}"},
                        {"id": "SEC-2", "checked": False, "text": f"pem {fake_pem}"},
                    ],
                },
                Path(tmp),
                "--changed-files",
                str(cf_ok),
            )
            self.assertEqual(bad_secrets.returncode, 1)
            self.assertIn("telegram_token", bad_secrets.stdout)
            self.assertIn("github_token", bad_secrets.stdout)
            self.assertIn("local_home_path", bad_secrets.stdout)
            self.assertIn("bearer_token", bad_secrets.stdout)
            self.assertIn("api_key", bad_secrets.stdout)
            self.assertIn("pem_private_key", bad_secrets.stdout)
            for secret in (fake_tg, fake_gh, fake_sk, fake_bearer, fake_home, fake_pem):
                self.assertNotIn(secret, bad_secrets.stdout)
                self.assertNotIn(secret, bad_secrets.stderr)

            # Missing changed-files file must fail closed
            missing_cf = _run_check(
                "security",
                {"role": "security", "status": "PASS", "signoffAction": "NONE"},
                Path(tmp),
                "--changed-files",
                str(Path(tmp) / "does-not-exist.txt"),
            )
            self.assertEqual(missing_cf.returncode, 1)
            self.assertIn("changed-files missing", missing_cf.stdout)
