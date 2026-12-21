"""Hard spend cap for agent calls, in CNY.

Accounting is deliberately conservative: before every agent invocation the
fixer pre-deducts a flat reserve (``NM_TICKET_RESERVE_CNY``, default
¥0.50) into the ticket's ``cost_cny`` and never refunds the difference if
the real call was cheaper.  The recorded spend therefore overstates the
true spend, and the circuit breaker trips early rather than late -- the
cap (``NM_BUDGET_CNY``, default ¥28) is a ceiling we stay under, not a
target we spend up to.

Fail-closed configuration: a set-but-invalid, zero, or negative value for
either variable raises ``ValueError`` instead of silently falling back to
the default -- a typo must never quietly widen (or shrink) the spend cap.
Only an unset/empty variable means "use the default".
"""
from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Optional, Tuple, Union

from . import config, ledger

DEFAULT_CAP_CNY = 28.0
DEFAULT_TICKET_RESERVE_CNY = 0.50

# Multipliers applied to the flat reserve when a ticket carries a severity.
SEVERITY_SCALES = {
    "BLOCKER": 2.0,
    "CRITICAL": 2.0,
    "MAJOR": 1.0,
    "MINOR": 0.5,
    "INFO": 0.5,
}


def _setting_float(name: str, section: str, key: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        value = config.positive_float(section, key, "a budget")
        return default if value is None else value
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name}={raw!r} is not a number; refusing to guess a budget")
    if not math.isfinite(value) or value <= 0:
        raise ValueError(
            f"{name}={raw!r} must be a positive amount; refusing to guess a budget"
        )
    return value


def cap_cny() -> float:
    """Total spend ceiling for the ledger, from ``NM_BUDGET_CNY`` or config."""
    return _setting_float(
        "NM_BUDGET_CNY", "budget", "cap_cny", DEFAULT_CAP_CNY
    )


def ticket_reserve_cny() -> float:
    """Flat amount pre-deducted per call, from ``NM_TICKET_RESERVE_CNY`` or config."""
    return _setting_float(
        "NM_TICKET_RESERVE_CNY", "budget", "ticket_reserve_cny",
        DEFAULT_TICKET_RESERVE_CNY,
    )


def severity_scale_enabled() -> bool:
    """True unless ``NM_RESERVE_SEVERITY_SCALE=0`` explicitly disables scaling."""
    raw = os.environ.get("NM_RESERVE_SEVERITY_SCALE")
    if raw is None or raw.strip() == "":
        return True
    value = raw.strip().lower()
    if value in ("0", "false", "no", "off"):
        return False
    if value in ("1", "true", "yes", "on"):
        return True
    raise ValueError(
        f"NM_RESERVE_SEVERITY_SCALE={raw!r} must be 0 (disabled) or 1 (enabled); "
        "refusing to guess"
    )


def severity_scale(severity: Optional[str]) -> float:
    """Reserve multiplier for a ticket severity; absent/unknown stays flat."""
    if not severity_scale_enabled():
        return 1.0
    return SEVERITY_SCALES.get((severity or "").strip().upper(), 1.0)


def spent_cny(db_path: Union[str, Path]) -> float:
    """Total spend recorded in the ledger, in CNY, used to compare against the budget cap. Arguments: db_path is the ledger database path (str or Path), created and migrated on access if missing. Returns the sum of each ticket's cost_cny as a float, or 0.0 when no spend is recorded; raises sqlite3.Error if the database cannot be opened or queried, and OSError if its parent directory cannot be created."""
    return ledger.total_cost(db_path)


def _cap_and_reserve() -> Tuple[float, float]:
    cap = cap_cny()
    reserve = ticket_reserve_cny()
    if reserve > cap:
        raise ValueError(
            f"NM_TICKET_RESERVE_CNY (¥{reserve:.2f}) exceeds NM_BUDGET_CNY "
            f"(¥{cap:.2f}); no agent call could fit under the cap"
        )
    return cap, reserve


def reserve_for_severity(severity: Optional[str] = None) -> float:
    """Flat reserve scaled by a ticket's severity (1x when absent/unknown)."""
    _cap, reserve = _cap_and_reserve()
    return reserve * severity_scale(severity)


def _reserve_for(db_path: Union[str, Path],
                 severity: Optional[str]) -> float:
    if severity is None:
        ticket = ledger.next_claimable(db_path)
        severity = ticket.get("severity") if ticket else None
    return reserve_for_severity(severity)


def remaining_cny(db_path: Union[str, Path]) -> float:
    """Unspent headroom under the cap, never negative."""
    cap, _reserve = _cap_and_reserve()
    return max(0.0, cap - spent_cny(db_path))


def affordable_calls(db_path: Union[str, Path],
                     severity: Optional[str] = None) -> int:
    """Number of further agent calls whose reserves still fit under the cap."""
    cap, _reserve = _cap_and_reserve()
    reserve = _reserve_for(db_path, severity)
    remaining = max(0.0, cap - spent_cny(db_path))
    return math.floor(remaining / reserve + 1e-9)


def can_afford(db_path: Union[str, Path],
               severity: Optional[str] = None) -> bool:
    """True when one more agent call's reserve still fits under the cap.

    Without an explicit severity, uses the severity of the next claimable
    ticket (falling back to the flat reserve when the queue is empty).
    """
    cap, _reserve = _cap_and_reserve()
    reserve = _reserve_for(db_path, severity)
    return spent_cny(db_path) + reserve <= cap
