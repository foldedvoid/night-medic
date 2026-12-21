# sample_target

`sample_target/` is Night Medic's small demo target: a tiny Python project used
to exercise the overnight remediation loop, fixtures and tests without touching
real application code. It contains two helper modules, `calc.py` and `stats.py`,
plus a `python3 -m sample_target` demo entry point.

## Deliberate-smell history

`calc.py` intentionally started with common code smells that Night Medic has
already fixed, and it documents that history in its docstrings:

- **NM-1** - `add_item` used a mutable default argument (`items=[]`). It was
  replaced with `items=None` so callers do not share list state.
- **NM-2** - `safe_divide` used a bare `except:` block. It was replaced with an
  explicit `except ZeroDivisionError:` (and an early return of `None` for a
  zero divisor).

## Running its tests

From the repository root:

```bash
python3 -m unittest discover -s sample_target -p 'test_*.py'
```

Or run the demo:

```bash
python3 -m sample_target
```
