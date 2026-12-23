"""Temporary acceptance fixture for RH-RECOVERY-V014."""

from __future__ import annotations

from collections.abc import Iterable


def total(values: Iterable[int | float]) -> int | float:
    """Return the arithmetic sum of values, or 0 for an empty sequence."""
    return sum(values, 0)
