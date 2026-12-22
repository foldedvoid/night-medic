"""Tiny sample module with one deliberate code smell for Night Medic."""

from collections.abc import Iterable
from typing import Optional, Union

Number = Union[int, float]


def add_item(item: Number, items: Optional[list[Number]] = None) -> list[Number]:
    """Append item to items and return the list.

    When items is None a new list is created, so callers do not share state.
    Otherwise the given list is mutated in place and the same object is
    returned.

    History (deliberate smell, fixed by NM-1): the mutable default
    ``items=[]`` was replaced with ``items=None``.
    """
    if items is None:
        items = []
    items.append(item)
    return items


def total(values: Iterable[Number]) -> Number:
    """Return the sum of values, or 0 for empty input.

    values may be any iterable, including a generator; an empty input
    explicitly yields 0.
    """
    return sum(values, 0)


def safe_divide(a: Number, b: Number) -> Optional[float]:
    """Divide a by b, returning the quotient or None when b is zero.
    Arguments: a is the dividend and b is the divisor. Returns a / b, or None
    when b == 0 rather than raising; non-numeric operands raise TypeError as
    with normal division. History (deliberate smell, fixed by NM-2): the bare
    ``except:`` was replaced with ``except ZeroDivisionError:``.
    """
    if b == 0:
        return None
    return a / b
