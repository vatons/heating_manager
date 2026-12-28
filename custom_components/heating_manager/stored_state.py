"""Checks for state read back from storage.

One unusable value (a null left by a faulty reading, a file edited by hand) must cost
only itself: used as it is, it would fail every update and stop all heating.
"""
from __future__ import annotations

from collections.abc import Callable
import math
from typing import Any

from .const import MAX_VALID_TEMP, MIN_TARGET_TEMP


def as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def as_number(value: Any) -> float | None:
    """A finite number, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def clean_rooms(stored: Any, clean: Callable[[Any], Any]) -> dict[str, dict[str, Any]]:
    """A zone_id -> room_id -> value mapping, keeping the values clean() doesn't return None for."""
    result: dict[str, dict[str, Any]] = {}
    for zone_id, rooms in as_dict(stored).items():
        for room_id, value in as_dict(rooms).items():
            if (cleaned := clean(value)) is not None:
                result.setdefault(zone_id, {})[room_id] = cleaned
    return result


def clean_override(value: Any) -> dict | None:
    """A manual temperature or a skip."""
    if not isinstance(value, dict):
        return None
    temperature = as_number(value.get("temperature"))
    if temperature is None or not MIN_TARGET_TEMP - 1 <= temperature <= MAX_VALID_TEMP:
        return None
    return value
