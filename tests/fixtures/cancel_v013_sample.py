"""Fixture sample for v0.1.3 cancel-confirmation live verification."""

from __future__ import annotations

from collections.abc import Iterable


def total(values: Iterable[int | float]) -> int | float:
    """Return the arithmetic sum of values, or 0 when empty."""
    return sum(values, 0)
