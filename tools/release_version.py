"""Strict version comparison for tools that target a stable HA release."""

from __future__ import annotations

import re


def release_key(value: str) -> tuple[int, int, int]:
    """Accept stable HA releases only; never guess at beta/dev ordering."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}\.[0-9]{1,2}(?:\.[0-9]+)?", value):
        raise ValueError(f"not a stable Home Assistant release: {value!r}")
    parts = [int(part) for part in value.split(".")]
    if parts[0] == 0:
        raise ValueError(f"invalid Home Assistant release year: {value!r}")
    if not 1 <= parts[1] <= 12:
        raise ValueError(f"invalid Home Assistant release month: {value!r}")
    return parts[0], parts[1], parts[2] if len(parts) == 3 else 0
