"""Optional ``night-medic.toml`` configuration support.

Resolution precedence for every knob is environment variable > config file
(``night-medic.toml`` in the current working directory) > built-in default.
The file is parsed with the Python 3.11+ stdlib ``tomllib``; on older
interpreters it is ignored gracefully and only env vars and defaults apply.
Invalid values in the config file fail closed with ``ValueError``, matching
the budget env-var parsing.
"""
from __future__ import annotations

import math
from pathlib import Path

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    tomllib = None

CONFIG_FILENAME = "night-medic.toml"


def _load():
    if tomllib is None:
        return {}
    path = Path.cwd() / CONFIG_FILENAME
    if not path.is_file():
        return {}
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"{CONFIG_FILENAME}: cannot read config: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise ValueError(f"{CONFIG_FILENAME}: top level must be a TOML table")
    return data


def _section(name):
    data = _load()
    section = data.get(name)
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise ValueError(
            f"{CONFIG_FILENAME}: [{name}] must be a table; refusing to guess a value"
        )
    return section


def positive_float(section, key, what):
    """Return a positive finite float from ``[section].key``, or None when unset."""
    raw = _section(section).get(key)
    if raw is None:
        return None
    where = f"{CONFIG_FILENAME} [{section}].{key}"
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{where}={raw!r} is not a number; refusing to guess {what}")
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(
            f"{where}={raw!r} must be a positive number; refusing to guess {what}"
        )
    return value


def non_negative_int(section, key, what):
    """Return a non-negative integer from ``[section].key``, or None when unset."""
    raw = _section(section).get(key)
    if raw is None:
        return None
    where = f"{CONFIG_FILENAME} [{section}].{key}"
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{where}={raw!r} is not an integer; refusing to guess {what}")
    if raw < 0:
        raise ValueError(f"{where}={raw!r} must be >= 0; refusing to guess {what}")
    return raw
