"""Shared config helpers for LivingArchive."""

from __future__ import annotations

from typing import Any


def cfg(config: Any, path: str, default: Any = None) -> Any:
    """Read a dotted config path from dict-like AstrBot plugin config.

    Supports both nested dicts and flat dotted keys, matching the two shapes
    AstrBot has used for plugin configs.
    """
    if config is None:
        return default
    try:
        if path in config:
            return config[path]
    except TypeError:
        pass
    current: Any = config
    for part in path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            try:
                current = current[part]  # type: ignore[index]
            except Exception:
                return default
    return current


def as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if value is None:
        return default
    return bool(value)
