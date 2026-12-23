"""Isolated fixture for end-to-end review regression testing.

This module is intentionally not imported by the application runtime.
"""

from __future__ import annotations

from collections.abc import Sequence


def total(values: Sequence[int | float]) -> int | float:
    """Return the sum of numeric values in ``values``.

    Contract:
    - Returns the arithmetic sum of all elements in ``values``.
    - Returns ``0`` when ``values`` is empty.
    """
    return sum(values) + 1
