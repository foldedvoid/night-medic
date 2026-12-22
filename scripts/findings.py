#!/usr/bin/env python3
"""Generate follow-on tickets from real findings in the current tree.

Used by the Omega dispatcher when the seeded queue drains before the shift
deadline: uncovered lines (coverage.py if available), TODO/FIXME markers,
and public functions without docstrings become NM-2xx tickets in the ledger.
Prints the number of tickets added. Never invents work: no findings, no
tickets.
"""
import ast
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from night_medic import ledger  # noqa: E402

DB = ROOT / "night_medic.db"
SOURCES = ["night_medic", "sample_target", "scripts"]


def coverage_findings():
    """Return findings for uncovered lines reported by coverage.py.

    Runs the unit test suite under coverage and inspects its JSON output.
    Returns an empty list if coverage is unavailable or fails to run.
    """
    try:
        subprocess.run(
            [sys.executable, "-m", "coverage", "run", "-m", "unittest",
             "discover", "-s", "tests", "-p", "test_*.py"],
            cwd=ROOT, capture_output=True, timeout=300, check=False)
        out = subprocess.run(
            [sys.executable, "-m", "coverage", "json", "-o", "-"],
            cwd=ROOT, capture_output=True, text=True, timeout=60, check=False)
        data = json.loads(out.stdout)
    except Exception as exc:
        print(f"findings: coverage_findings failed: {exc}", file=sys.stderr)
        return []
    findings = []
    for path, info in sorted(data.get("files", {}).items()):
        missing = info.get("missing_lines") or []
        if missing and path.startswith(tuple(SOURCES)):
            findings.append((
                f"Cover uncovered lines in {path}",
                path, missing[0],
                f"coverage.py reports uncovered lines {missing[:20]} in {path}. "
                "Add focused unit tests covering them (or remove dead code with "
                "justification in the commit). Full suite must stay green."))
    return findings


def todo_findings():
    """Return findings for TODO/FIXME markers in scanned source files."""
    findings = []
    for src in SOURCES:
        for path in sorted((ROOT / src).rglob("*.py")):
            for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if "TODO" in line or "FIXME" in line:
                    findings.append((
                        f"Resolve marker at {path.relative_to(ROOT)}:{i}",
                        str(path.relative_to(ROOT)), i,
                        f"Resolve the TODO/FIXME at {path.relative_to(ROOT)}:{i}: "
                        f"{line.strip()[:160]}. Implement it or remove the marker "
                        "with a documented reason. Full suite must stay green."))
    return findings


def docstring_findings():
    """Return findings for public functions missing docstrings in scanned files."""
    findings = []
    for src in SOURCES:
        for path in sorted((ROOT / src).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            missing = [n.name for n in ast.walk(tree)
                       if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                       and not n.name.startswith("_")
                       and ast.get_docstring(n) is None]
            if missing:
                findings.append((
                    f"Document public functions in {path.relative_to(ROOT)}",
                    str(path.relative_to(ROOT)), 1,
                    f"Public functions without docstrings in "
                    f"{path.relative_to(ROOT)}: {', '.join(missing[:12])}. Add "
                    "accurate one-paragraph docstrings (purpose, args, returns, "
                    "failure modes). No behavior change; suite stays green."))
    return findings


def main():
    """Add follow-on tickets for current findings and return an exit code."""
    tickets = ledger.list_tickets(str(DB))
    if not tickets:
        print("findings: ledger is empty; seed tickets first")
        return 0
    existing = {t["id"] for t in tickets}
    open_keys = {(t["title"], t["file"]) for t in tickets
                 if t.get("status") == "open"}
    next_id = 201
    while f"NM-{next_id}" in existing:
        next_id += 1
    added = 0
    for title, file, line, message in (
            coverage_findings() + todo_findings() + docstring_findings()):
        if added >= 16:
            break
        if (title, file) in open_keys:
            continue
        ticket_id = f"NM-{next_id}"
        next_id += 1
        if ledger.add_ticket(str(DB), ticket_id, title, file=file, line=line,
                             message=message, rule="findings/auto"):
            open_keys.add((title, file))
            added += 1
            print(f"added {ticket_id}: {title}")
    print(f"findings: {added} ticket(s) added")
    return 0


if __name__ == "__main__":
    sys.exit(main())
