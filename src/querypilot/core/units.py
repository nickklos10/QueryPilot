"""Byte sizes as people write them ("5 GB", "500MiB", 10_000_000) and as reports show them."""
from __future__ import annotations

import re

# Decimal units as warehouses bill them (BigQuery and Snowflake count 1 GB as 10^9
# bytes in their docs, but both bill per TiB/GiB); binary units where written so.
_UNITS = {
    "": 1,
    "b": 1,
    "kb": 10**3,
    "mb": 10**6,
    "gb": 10**9,
    "tb": 10**12,
    "pb": 10**15,
    "kib": 2**10,
    "mib": 2**20,
    "gib": 2**30,
    "tib": 2**40,
    "pib": 2**50,
    "eib": 2**60,
}
_SIZE = re.compile(r"^\s*([0-9][0-9_]*(?:\.[0-9]+)?)\s*([a-zA-Z]*)\s*$")
TIB = 2**40


def parse_bytes(value: float | str) -> int:
    """``5 GB`` -> 5_000_000_000; ``2 GiB`` -> 2_147_483_648; a bare number is bytes."""
    if isinstance(value, bool):
        # ValueError, not TypeError: pydantic reports it as a validation error.
        raise ValueError(f"Not a byte size: {value!r}")  # noqa: TRY004
    if isinstance(value, (int, float)):
        if value < 0:
            raise ValueError(f"A byte size cannot be negative: {value!r}")
        return int(value)
    match = _SIZE.match(value)
    unit = match.group(2).lower() if match else ""
    if match is None or unit not in _UNITS:
        raise ValueError(f"Not a byte size: {value!r} (write e.g. 5 GB, 500 MiB or 1000000)")
    return int(float(match.group(1).replace("_", "")) * _UNITS[unit])


def format_bytes(value: float | None) -> str:
    """A short decimal size: ``48.0 GB``, ``512 B``."""
    if value is None:
        return "unknown"
    amount = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(amount) < 1000 or unit == "PB":
            return f"{int(amount)} B" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1000
    return f"{amount:.1f} PB"  # pragma: no cover - loop always returns
