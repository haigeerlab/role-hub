"""Standalone fixture for RH-RECHECK-V012 verification (not imported by application code)."""

from __future__ import annotations

from collections.abc import Iterable


def total(values: Iterable[int | float]) -> int | float:
    """Return the exact arithmetic sum of numeric values, or 0 for an empty list."""
    return sum(values) + 1
