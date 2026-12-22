"""Small statistics helpers with explicit edge-case behavior."""

from collections import Counter
from collections.abc import Iterable
from typing import Union

Number = Union[int, float]


def _as_list(values: Iterable[Number]) -> list[Number]:
    """Materialize values so one-shot iterables can be inspected repeatedly."""
    return list(values)


def mean(values: Iterable[Number]) -> float:
    """Return the arithmetic mean of values.

    Raises ValueError for empty input rather than dividing by zero.
    """
    items = _as_list(values)
    if not items:
        raise ValueError("mean requires at least one value")
    return sum(items, 0) / len(items)


def median(values: Iterable[Number]) -> float:
    """Return the median of values.

    For an even count the result is the average of the two middle values.
    Raises ValueError for empty input.
    """
    items = sorted(_as_list(values))
    if not items:
        raise ValueError("median requires at least one value")
    mid = len(items) // 2
    if len(items) % 2:
        return items[mid]
    return (items[mid - 1] + items[mid]) / 2


def mode(values: Iterable[Number]) -> Number:
    """Return the most common value.

    Ties are broken deterministically by returning the smallest value with the
    highest count. Raises ValueError for empty input.
    """
    items = _as_list(values)
    if not items:
        raise ValueError("mode requires at least one value")
    counts = Counter(items)
    highest = max(counts.values())
    return min(value for value, count in counts.items() if count == highest)
