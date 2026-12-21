"""L4 paired positive/negative tests for all 5 roles/*/check.py scripts."""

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
