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

from . import ledger

DEFAULT_CAP_CNY = 28.0
DEFAULT_TICKET_RESERVE_CNY = 0.50


def _env_float(name, default):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{name}={raw!r} is not a number; refusing to guess a budget")
    if not math.isfinite(value) or value <= 0:
        raise ValueError(
            f"{name}={raw!r} must be a positive amount; refusing to guess a budget"
        )
    return value


def cap_cny():
    """Total spend ceiling for the ledger, from ``NM_BUDGET_CNY``."""
    return _env_float("NM_BUDGET_CNY", DEFAULT_CAP_CNY)


def ticket_reserve_cny():
    """Flat amount pre-deducted per agent call, from ``NM_TICKET_RESERVE_CNY``."""
    return _env_float("NM_TICKET_RESERVE_CNY", DEFAULT_TICKET_RESERVE_CNY)


def spent_cny(db_path):
    return ledger.total_cost(db_path)


def can_afford(db_path):
    """True when one more agent call's reserve still fits under the cap."""
    return spent_cny(db_path) + ticket_reserve_cny() <= cap_cny()
