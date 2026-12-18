"""Tiny sample module with one deliberate code smell for Night Medic."""


def add_item(item, items=None):
    """Append item to items and return the list."""
    if items is None:
        items = []
    items.append(item)
    return items


def total(values):
    """Return the sum of values."""
    return sum(values)


def safe_divide(a, b):
    try:
        return a / b
    except ZeroDivisionError:
        return None
