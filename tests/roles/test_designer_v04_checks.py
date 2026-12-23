"""Paired positive/negative gate tests for roles/designer/check.py v0.4."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.roles.test_role_checks import _run_check

_BASE_SECTIONS = (
    "## Component & Token Mapping Table\n"
    "| El | Token |\n| --- | --- |\n| bg | var(--color-surface) |\n\n"
    "## 7 Interaction States\n"
    "| State | Rule |\n| --- | --- |\n"
    "| Default | rest |\n| Hover | highlight |\n| Focus | ring |\n"
    "| Disabled | reason |\n| Loading | skeleton |\n| Empty | cta |\n| Error | retry |\n\n"
    "## Responsive Breakpoints\nDesktop >= 1280px, Mobile < 768px.\n\n"
    "## Dark Mode Mapping\nIndependent dark AA checks.\n"
)


class TestDesignerV04Checks(unittest.TestCase):
    def test_local_path_gradient_and_visual_assets(self) -> None:
        # Construct synthetic paths dynamically to avoid self-matching static privacy scans
        mac_fake = "/" + "Users" + "/demo-person/03-design.md"
        linux_fake = "/" + "home" + "/demo-person/doc.md"
        win_fake = "C:\\" + "Users" + "\\demo-person\\shot.png"
        benign_url = "https://example.com" + "/" + "home" + "/page"
        benign_rel = "docs" + "/" + "Users" + "/guide.md"
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            doc = ws / "03-design.md"

            # 1a) macOS design-doc artifact path blocked without echoing or escaping-path leak
            doc.write_text(f"- design_canvas: projects/123\n{_BASE_SECTIONS}\n", encoding="utf-8")
            r_mac = _run_check(
                "designer",
                {"role": "designer", "summary": f"saved {mac_fake}", "artifacts": ["03-design.md", mac_fake]},
                ws,
            )
            self.assertEqual(r_mac.returncode, 1)
            self.assertIn("local absolute path detected in summary", r_mac.stdout)
            self.assertIn("local absolute path detected in artifacts[1]", r_mac.stdout)
            self.assertNotIn("escapes workspace", r_mac.stdout)
            self.assertNotIn("demo-person", r_mac.stdout)

            # 1b) Linux and Windows user-home paths independently rejected inside doc without echoing value
            for label, fake_path in (("linux", linux_fake), ("windows", win_fake)):
                doc.write_text(
                    f"- design_canvas: projects/123\n{_BASE_SECTIONS}\n- Ref: `{fake_path}`\n",
                    encoding="utf-8",
                )
                r_plat = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
                self.assertEqual(r_plat.returncode, 1, label)
                self.assertIn("local absolute path detected at 03-design.md:", r_plat.stdout, label)
                self.assertNotIn("demo-person", r_plat.stdout, label)

            # 1c) Sensitive path inside derived_from is redacted before error formatting
            doc.write_text(
                f"- **derived_from**: `{mac_fake}`\n- design_canvas: projects/123\n{_BASE_SECTIONS}\n",
                encoding="utf-8",
            )
            r_derived = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_derived.returncode, 1)
            self.assertIn("<redacted-local-path>", r_derived.stdout)
            self.assertNotIn("demo-person", r_derived.stdout)

            # 1d) Benign URL and repo-relative paths containing /home/ or /Users/ do not false-positive
            doc.write_text(
                f"- design_canvas: projects/123\n{_BASE_SECTIONS}\n"
                f"- Docs: {benign_url}\n"
                f"- Guide: {benign_rel}\n",
                encoding="utf-8",
            )
            r_benign = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_benign.returncode, 0, r_benign.stdout)

            # 2) Bare, mixed-nested, and multi-gradient single-line raw colors blocked; var()-only allowed
            doc.write_text(
                f"- design_canvas: projects/123\n{_BASE_SECTIONS}\n"
                "aura: radial-gradient(circle, #7c3aed, #ec4899)\n"
                "ring: conic-gradient(#2563eb, #10b981)\n"
                "mixed: radial-gradient(circle, var(--aura-1), #ec4899)\n"
                "mixed2: linear-gradient(90deg, var(--c1), rgba(255,0,0,0.5))\n"
                "multi: linear-gradient(90deg, var(--a), var(--b)), radial-gradient(circle, #7c3aed, transparent)\n",
                encoding="utf-8",
            )
            r_grad_bad = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_grad_bad.returncode, 1)
            self.assertEqual(r_grad_bad.stdout.count("raw gradient with literal color"), 5)

            doc.write_text(
                f"- design_canvas: projects/123\n{_BASE_SECTIONS}\n"
                "aura: radial-gradient(circle, var(--aura-1), var(--aura-2))\n"
                "ring: conic-gradient(var(--brand), transparent)\n"
                "multi: linear-gradient(90deg, var(--a), var(--b)), radial-gradient(circle, var(--c), transparent)\n",
                encoding="utf-8",
            )
            r_grad_ok = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
            self.assertEqual(r_grad_ok.returncode, 0, r_grad_ok.stdout)

            # 3) Explicit visual_assets field placeholder blocked (incl. prose mentioning none/SPEC_ONLY)
            for bad_line in (
                "- **visual_assets**: `pending:hero-prism`",
                "- **visual_assets**: `pending:hero (none yet)`",
                "- **visual_assets**: `pending:hero (note: not SPEC_ONLY yet)`",
            ):
                doc.write_text(f"- design_canvas: projects/123\n{bad_line}\n{_BASE_SECTIONS}", encoding="utf-8")
                r_asset_bad = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
                self.assertEqual(r_asset_bad.returncode, 1, bad_line)
                self.assertIn("placeholder visual_assets reference", r_asset_bad.stdout)

            for ok_line in (
                "- **visual_assets**: `public/showcase/hero-prism.jpg`",
                "- **visual_assets**: `none`",
                "- **visual_assets**: `SPEC_ONLY`",
                "- **visual_assets**: `TBD (SPEC_ONLY)`",
                "- Note: avoid visual_assets placeholder text in final specs.",
            ):
                doc.write_text(f"- design_canvas: projects/123\n{ok_line}\n{_BASE_SECTIONS}", encoding="utf-8")
                r_asset_ok = _run_check("designer", {"role": "designer", "artifacts": ["03-design.md"]}, ws)
                self.assertEqual(r_asset_ok.returncode, 0, f"{ok_line}: {r_asset_ok.stdout}")


if __name__ == "__main__":
    unittest.main()
