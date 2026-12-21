"""Demo entry point: python3 -m sample_target."""

from .calc import add_item, safe_divide, total
from .stats import mean, median, mode


def main() -> None:
    """Print a small demo of the calc and stats helpers."""
    numbers = [1, 2, 2, 3, 4]
    print("calc.add_item:", add_item(10))
    print("calc.total:", total(numbers))
    print("calc.safe_divide(6, 2):", safe_divide(6, 2))
    print("calc.safe_divide(1, 0):", safe_divide(1, 0))
    print("stats.mean:", mean(numbers))
    print("stats.median:", median([1, 2, 3, 4]))
    print("stats.mode:", mode(numbers))


if __name__ == "__main__":
    main()
