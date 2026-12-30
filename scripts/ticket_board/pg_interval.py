"""Format durations for PostgreSQL's `::interval` parser (SYRD-1297).

Python's `:g` format switches to scientific notation below 1e-4 (and at 1e6+),
which PostgreSQL rejects as `InvalidDatetimeFormat`. Fixed-point microsecond
formatting matches PostgreSQL's interval precision and never emits exponents.
"""

from __future__ import annotations


def seconds_interval(seconds: float) -> str:
    """Format a second count as a PostgreSQL interval literal without exponents."""
    formatted = f"{float(seconds):.6f}".rstrip("0").rstrip(".")
    if formatted in {"", "-0"}:
        formatted = "0"
    return f"{formatted} seconds"
