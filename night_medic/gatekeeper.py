"""Verify fixes with tests and the SonarQube quality gate, then merge.

Fail-closed: without ``SONAR_TOKEN`` the gate does not pass unless
``NM_ALLOW_NO_GATE=1`` explicitly opts into tests-only merging (local /
drill runs).  With a token, ``NONE``/``UNKNOWN`` statuses are polled until
the timeout and still do not pass -- only ``OK`` merges.

Known limitation (not a closed loop): ``project_status`` reports the gate
of the last analysis SonarQube has for the project -- i.e. the historical
state of ``main`` as of the last CI scan, NOT the fix branch about to be
merged.  A stale ``OK`` can let a regression through and a stale ``ERROR``
can block a good fix.  A real closed loop needs the fix pushed so CI runs
a fresh scan, then polling for that new analysis before merging; that
push-and-rescan step is not implemented yet (see README, "Known
limitation").
"""
from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request

from .fixer import git, run_tests

DEFAULT_BASE_URL = "https://sonarcloud.io"


def gate_configured(token=None):
    """True when a Sonar token is available for the quality gate."""
    token = os.environ.get("SONAR_TOKEN") if token is None else token
    return bool(token)


def no_gate_allowed():
    """True when tests-only merging was explicitly opted into."""
    return os.environ.get("NM_ALLOW_NO_GATE") == "1"


def quality_gate_status(project_key, token=None, base_url=DEFAULT_BASE_URL, timeout=30):
    """Gate status of the project's last analysis (historical ``main``).

    This does not evaluate the fix branch; see the module docstring's
    known-limitation note.
    """
    token = os.environ.get("SONAR_TOKEN") if token is None else token
    if not token:
        return "NONE"
    query = urllib.parse.urlencode({"projectKey": project_key})
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/qualitygates/project_status?{query}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = json.loads(response.read().decode("utf-8"))
    return data.get("projectStatus", {}).get("status", "UNKNOWN")


def quality_gate_ok(project_key=None, token=None, base_url=DEFAULT_BASE_URL,
                    timeout=300, interval=15, sleep=time.sleep, now=time.monotonic):
    """True only when the gate reports OK, or no-gate mode was opted into.

    Without a token this is False unless ``NM_ALLOW_NO_GATE=1``.  With a
    token, anything but ``OK`` (including ``NONE``/``UNKNOWN`` after the
    full polling timeout) is False.
    """
    token = os.environ.get("SONAR_TOKEN") if token is None else token
    if not token:
        return no_gate_allowed()
    project_key = project_key or os.environ.get("SONAR_PROJECT_KEY", "")
    if not project_key:
        raise ValueError("project key required when SONAR_TOKEN is set")
    deadline = now() + timeout
    while True:
        status = quality_gate_status(project_key, token=token, base_url=base_url)
        if status == "OK":
            return True
        if status == "ERROR":
            return False
        if now() >= deadline:
            return False
        sleep(interval)


def default_base_branch(repo_dir="."):
    for candidate in ("main", "master"):
        check = git(repo_dir, "show-ref", "--verify", "--quiet", f"refs/heads/{candidate}")
        if check.returncode == 0:
            return candidate
    current = git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    return current if current and current != "HEAD" else "main"


def merge_to_main(repo_dir, branch, base_branch=None, message=None):
    base = base_branch or default_base_branch(repo_dir)
    checkout = git(repo_dir, "checkout", base)
    if checkout.returncode != 0:
        return False, f"checkout failed: {checkout.stderr.strip()}"
    merge = git(repo_dir, "merge", "--no-ff", branch, "-m", message or f"Merge {branch}")
    if merge.returncode != 0:
        # Clean up the half-finished merge (conflict markers, MERGE_HEAD)
        # so the next ticket starts from a sane tree.  --abort itself
        # fails harmlessly when no merge is in progress.
        abort = git(repo_dir, "merge", "--abort")
        detail = (merge.stdout + merge.stderr).strip()
        if abort.returncode != 0:
            detail += f" (merge --abort also failed: {abort.stderr.strip()})"
        return False, f"merge failed: {detail}"
    return True, merge.stdout.strip()


def gate_and_merge(repo_dir, branch, project_key=None, base_branch=None, log=None,
                   gate_timeout=300, gate_interval=15):
    """Run tests, check the gate, and merge branch into the base only if both pass."""
    def emit(event, **fields):
        if log:
            log(event, **fields)

    test_code, output = run_tests(repo_dir)
    if test_code != 0:
        emit("gate.tests_failed", branch=branch, detail=output[-2000:])
        return {"ok": False, "reason": "tests_failed", "detail": output}
    emit("gate.tests_passed", branch=branch)

    try:
        gate_ok = quality_gate_ok(project_key=project_key, timeout=gate_timeout, interval=gate_interval)
    except Exception as exc:
        emit("gate.error", branch=branch, detail=str(exc))
        return {"ok": False, "reason": "gate_error", "detail": str(exc)}
    if not gate_ok:
        reason = (
            "quality_gate_failed" if gate_configured() else "gate_not_configured"
        )
        emit("gate.blocked", branch=branch, reason=reason)
        return {"ok": False, "reason": reason}
    emit("gate.green", branch=branch)

    merged, detail = merge_to_main(repo_dir, branch, base_branch=base_branch)
    emit("gate.merged" if merged else "gate.merge_failed", branch=branch, detail=detail)
    return {"ok": merged, "reason": "merged" if merged else "merge_failed", "detail": detail}
