"""L1 AST purity check enforcing C01 on src/role_hub/core/."""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

FORBIDDEN_IMPORTS = frozenset(
    {
        "adapters",
        "orchestrator",
        "cli",
        "subprocess",
        "socket",
        "urllib",
        "http",
        "sqlite3",
        "os",
        "shutil",
        "tempfile",
        "glob",
        "pathlib",
    }
)
FORBIDDEN_CALLS = frozenset({"open", "eval", "exec"})
FORBIDDEN_ATTR_CALLS = frozenset({"resolve", "read_text", "write_text", "mkdir", "unlink"})


class TestCorePurity(unittest.TestCase):
    def test_core_zero_io(self) -> None:
        core_dir = Path(__file__).resolve().parents[2] / "src" / "role_hub" / "core"
        py_files = sorted(core_dir.glob("*.py"))
        self.assertGreaterEqual(len(py_files), 6)
        for path in py_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=path.name)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        parts = set(alias.name.split("."))
                        self.assertFalse(parts & FORBIDDEN_IMPORTS, f"forbidden import {alias.name} in {path.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    parts = set(mod.split("."))
                    self.assertFalse(parts & FORBIDDEN_IMPORTS, f"forbidden import from {mod} in {path.name}")
                elif isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name):
                        self.assertNotIn(node.func.id, FORBIDDEN_CALLS, f"forbidden call {node.func.id} in {path.name}")
                    elif isinstance(node.func, ast.Attribute):
                        self.assertNotIn(
                            node.func.attr, FORBIDDEN_ATTR_CALLS, f"forbidden .{node.func.attr}() in {path.name}"
                        )
