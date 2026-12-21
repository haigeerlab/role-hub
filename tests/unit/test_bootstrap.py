"""Bootstrap smoke test verifying package import."""

from __future__ import annotations

import unittest

import role_hub


class TestBootstrap(unittest.TestCase):
    def test_version_present(self) -> None:
        self.assertTrue(role_hub.__version__)
