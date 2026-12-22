"""Verify fixes with tests and the SonarQube quality gate, then merge.

Fail-closed: only an ``OK`` quality gate passes.  When a project key is
available the gate is queried even without ``SONAR_TOKEN`` (public
SonarCloud projects answer tokenless); ``NONE``/``UNKNOWN`` statuses are
polled until the timeout and still do not pass, and ``ERROR`` or network
failures block the merge.  Without a token, ``NM_ALLOW_NO_GATE=1`` still
explicitly opts into tests-only merging (local / drill runs).

Known limitation (not a closed loop): ``project_status`` reports the gate
of the last analysis SonarQube has for the project -- i.e. the historical
state of ``main`` as of the last CI scan, NOT the fix branch about to be
merged.  A stale ``OK`` can let a regression through and a stale ``ERROR``
can block a good fix.  A real closed loop needs the fix pushed so CI runs
a fresh scan, then polling for that new analysis before merging; that
push-and-rescan step is not implemented yet (see README, "Known
limitation").

``NM_SKIP_GATE_TESTS=1`` skips the gate's duplicate test run because the
fixer already ran the full suite on the same tree in the same round
(``fixer.run_tests`` hides the variable while running so the fixer's own
run is never skipped).  The quality gate is still checked fail-closed, so
this only saves a redundant run; leave the variable unset for standalone
gatekeeper runs so an unverified tree cannot merge on a green gate alone.
"""
from __future__ import annotations

import http.client
import json
import os
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .fixer import git, run_tests

DEFAULT_BASE_URL = "https://sonarcloud.io"
SONAR_MEASURE_METRICS = ("coverage", "bugs", "vulnerabilities", "code_smells")
MAX_GATE_POLL_DELAY = 60.0
GATE_POLL_JITTER = 1.0


def gate_configured(token: str | None = None) -> bool:
    """True when a Sonar token is available for the quality gate."""
    token = os.environ.get("SONAR_TOKEN") if token is None else token
    return bool(token)


def no_gate_allowed() -> bool:
    """True when tests-only merging was explicitly opted into."""
    return os.environ.get("NM_ALLOW_NO_GATE") == "1"


def _transient_gate_error(exc: BaseException) -> bool:
    """True when an HTTP/URL error from Sonar is worth retrying.

    Covers connection-level drops mid-response (IncompleteRead,
    RemoteDisconnected, ConnectionResetError) as well as URLError and
    429/5xx: on 2026-12-21 six finished fixes were escalated by a single
    ``IncompleteRead`` because only URLError was retried.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or 500 <= exc.code < 600
    return isinstance(exc, (urllib.error.URLError, http.client.HTTPException,
                            ConnectionError, TimeoutError))


class _GateStatus(str):
    """Gate status string that also carries failing condition details."""

    conditions: tuple[dict[str, str], ...]

    def __new__(cls, status: str,
                conditions: tuple[dict[str, str], ...] = ()) -> _GateStatus:
        obj = super().__new__(cls, status)
        obj.conditions = conditions
        return obj


def _parse_gate_status(data: Any) -> tuple[str, tuple[dict[str, str], ...]]:
    """Extract the gate status and failing conditions from a Sonar payload."""
    project_status = data.get("projectStatus", {}) if isinstance(data, dict) else {}
    if not isinstance(project_status, dict):
        return "UNKNOWN", ()
    status = str(project_status.get("status", "UNKNOWN"))
    failing = []
    raw_conditions = project_status.get("conditions") or []
    if isinstance(raw_conditions, list):
        for condition in raw_conditions:
            if not isinstance(condition, dict):
                continue
            if condition.get("status", "ERROR") != "ERROR":
                continue
            failing.append({
                "metric": str(condition.get("metricKey", "")),
                "threshold": str(condition.get("errorThreshold", "")),
                "actual": str(condition.get("actualValue", "")),
            })
    return status, tuple(failing)


def _format_failing_conditions(conditions: tuple[dict[str, str], ...]) -> str:
    """Human-readable summary of failing gate conditions."""
    return "; ".join(
        f"{item['metric']} threshold {item['threshold']} actual {item['actual']}"
        for item in conditions
    )


def _validated_sonar_base_url(base_url: str) -> str:
    """Return ``base_url`` without trailing slash after scheme validation."""
    base = base_url.rstrip("/")
    if urllib.parse.urlparse(base).scheme not in ("http", "https"):
        raise ValueError(f"unsupported Sonar URL scheme: {base_url}")
    return base


def quality_gate_status(project_key: str, token: str | None = None,
                        base_url: str = DEFAULT_BASE_URL,
                        timeout: float = 30, attempts: int = 3,
                        retry_delay: float = 0.25,
                        sleep: Callable[[float], Any] = time.sleep,
                        branch: str | None = None) -> str:
    """Gate status of the project's last analysis (historical ``main``).

    Queries tokenless when no token is set (public projects).  This does
    not evaluate the fix branch; see the module docstring's
    known-limitation note.
    """
    token = os.environ.get("SONAR_TOKEN") if token is None else token
    if not project_key:
        return _GateStatus("NONE")
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    query_params = {"projectKey": project_key}
    if branch:
        query_params["branch"] = branch
    query = urllib.parse.urlencode(query_params)
    base = _validated_sonar_base_url(base_url)
    request = urllib.request.Request(  # noqa: S310 - scheme checked above
        f"{base}/api/qualitygates/project_status?{query}",
        headers=headers,
    )
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(  # noqa: S310 - scheme checked above
                request, timeout=timeout
            ) as response:
                data = json.loads(response.read().decode("utf-8"))
            break
        except (urllib.error.URLError, http.client.HTTPException,
                ConnectionError, TimeoutError) as exc:
            if not _transient_gate_error(exc) or attempt >= attempts:
                raise
            sleep(retry_delay * attempt)
    status, conditions = _parse_gate_status(data)
    return _GateStatus(status, conditions)


def sonar_measures(project_key: str, base_url: str = DEFAULT_BASE_URL,
                   timeout: float = 30) -> dict[str, Any]:
    """Tokenless snapshot of the project's Sonar measures."""
    if not project_key:
        return {}
    query = urllib.parse.urlencode({
        "component": project_key,
        "metricKeys": ",".join(SONAR_MEASURE_METRICS),
    })
    base = _validated_sonar_base_url(base_url)
    request = urllib.request.Request(  # noqa: S310 - scheme checked above
        f"{base}/api/measures/component?{query}",
        headers={"Accept": "application/json"},
    )
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(  # noqa: S310 - scheme checked above
                request, timeout=timeout
            ) as response:
                data = json.loads(response.read().decode("utf-8"))
            break
        except (urllib.error.URLError, http.client.HTTPException,
                ConnectionError, TimeoutError) as exc:
            if not _transient_gate_error(exc) or attempt >= 3:
                raise
            time.sleep(0.25 * attempt)
    measures = data.get("component", {}).get("measures") or []
    return {
        item["metric"]: item.get("value")
        for item in measures
        if isinstance(item, dict) and "metric" in item
    }


def quality_gate_ok(project_key: str | None = None,
                    token: str | None = None,
                    base_url: str = DEFAULT_BASE_URL, timeout: float = 300,
                    interval: float = 15,
                    sleep: Callable[[float], Any] = time.sleep,
                    now: Callable[[], float] = time.monotonic,
                    branch: str | None = None,
                    random: Callable[[], float] = random.random,
                    details: dict[str, Any] | None = None) -> bool:
    """True only when the gate reports OK, or no-gate mode was opted into.

    Queries tokenless when no token is set and a project key is available;
    anything but ``OK`` (including ``NONE``/``UNKNOWN`` after the full
    polling timeout) is False, and network errors propagate so callers fail
    closed.  Without a token and without a project key this is False unless
    ``NM_ALLOW_NO_GATE=1``.

    Polls with exponential backoff starting at ``interval``, capped at
    ``MAX_GATE_POLL_DELAY`` plus a small jitter, and never sleeps past the
    overall timeout.
    """
    token = os.environ.get("SONAR_TOKEN") if token is None else token
    if not token and no_gate_allowed():
        return True
    project_key = project_key or os.environ.get("SONAR_PROJECT_KEY", "")
    if not project_key:
        if token:
            raise ValueError("project key required when SONAR_TOKEN is set")
        return False
    deadline = now() + timeout
    delay = float(interval)
    while True:
        if branch:
            status = quality_gate_status(project_key, token=token,
                                         base_url=base_url, branch=branch)
        else:
            status = quality_gate_status(project_key, token=token,
                                         base_url=base_url)
        if status == "OK":
            return True
        if status == "ERROR":
            if details is not None:
                details["conditions"] = list(getattr(status, "conditions", ()))
            return False
        remaining = deadline - now()
        if remaining <= 0:
            return False
        jitter = random() * min(GATE_POLL_JITTER, delay * 0.1)
        sleep(min(min(delay, MAX_GATE_POLL_DELAY) + jitter, remaining))
        delay = min(delay * 2, MAX_GATE_POLL_DELAY)


def default_base_branch(repo_dir: str | Path = ".") -> str:
    """Pick the base branch to merge fixes into.
    Arguments: repo_dir is the git repository to inspect. Returns ``main`` if
    that ref exists, otherwise ``master``, otherwise the current HEAD branch
    name when it is not detached, and ``main`` as a last resort. Propagates
    errors from git when it cannot be executed in repo_dir; a missing or
    detached branch simply falls through to the next candidate.
    """
    for candidate in ("main", "master"):
        check = git(
            repo_dir, "show-ref", "--verify", "--quiet",
            f"refs/heads/{candidate}",
        )
        if check.returncode == 0:
            return candidate
    current = git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    return current if current and current != "HEAD" else "main"


def merge_to_main(repo_dir: str | Path, branch: str,
                  base_branch: str | None = None,
                  message: str | None = None) -> tuple[bool, str]:
    """Merge branch into the base branch with a no-ff merge commit.
    Arguments: repo_dir is the git repository, branch the branch to merge,
    base_branch the target branch (defaults to ``default_base_branch``), and
    message an optional merge commit message (defaults to ``Merge <branch>``).
    Returns ``(True, merge_output)`` on success, or ``(False, detail)`` when
    checkout or merge fails; on conflict it records the conflicted paths,
    runs ``git merge --abort`` and includes that failure in the detail. Git
    execution errors (for example a missing repo_dir) propagate.
    """
    base = base_branch or default_base_branch(repo_dir)
    checkout = git(repo_dir, "checkout", base)
    if checkout.returncode != 0:
        return False, f"checkout failed: {checkout.stderr.strip()}"
    merge = git(
        repo_dir, "merge", "--no-ff", branch,
        "-m", message or f"Merge {branch}",
    )
    if merge.returncode != 0:
        # Record the unmerged paths before aborting: merge --abort clears the
        # conflicted index state, so they must be read first.
        conflicts = git(repo_dir, "diff", "--name-only", "--diff-filter=U")
        conflicted = [
            line.strip() for line in conflicts.stdout.splitlines() if line.strip()
        ]
        # Clean up the half-finished merge (conflict markers, MERGE_HEAD)
        # so the next ticket starts from a sane tree.  --abort itself
        # fails harmlessly when no merge is in progress.
        abort = git(repo_dir, "merge", "--abort")
        detail = (merge.stdout + merge.stderr).strip()
        if conflicted:
            detail += f" (conflicted files: {', '.join(conflicted)})"
        if abort.returncode != 0:
            detail += f" (merge --abort also failed: {abort.stderr.strip()})"
        return False, f"merge failed: {detail}"
    return True, merge.stdout.strip()


def _evaluate_quality_gate(project_key: str | None, gate_timeout: float,
                           gate_interval: float,
                           emit: Callable[..., None], branch: str
                           ) -> dict[str, Any] | None:
    """Run the quality gate, returning a failure result or None when green."""
    gate_details: dict[str, Any] = {}
    try:
        gate_ok = quality_gate_ok(
            project_key=project_key, timeout=gate_timeout,
            interval=gate_interval, details=gate_details,
        )
    except Exception as exc:
        emit("gate.error", branch=branch, detail=str(exc))
        return {"ok": False, "reason": "gate_error", "detail": str(exc)}
    if gate_ok:
        return None
    configured = gate_configured() or bool(
        project_key or os.environ.get("SONAR_PROJECT_KEY")
    )
    reason = "quality_gate_failed" if configured else "gate_not_configured"
    conditions = tuple(gate_details.get("conditions") or ())
    if not conditions:
        emit("gate.blocked", branch=branch, reason=reason)
        return {"ok": False, "reason": reason}
    first = conditions[0]
    summary = _format_failing_conditions(conditions)
    emit("gate.blocked", branch=branch, reason=reason,
         metric=first["metric"], threshold=first["threshold"],
         actual=first["actual"], condition=summary,
         conditions=list(conditions))
    return {"ok": False, "reason": reason, "detail": summary,
            "conditions": list(conditions)}


def gate_and_merge(repo_dir: str | Path, branch: str,
                   project_key: str | None = None,
                   base_branch: str | None = None,
                   log: Callable[..., Any] | None = None,
                   gate_timeout: float = 300,
                   gate_interval: float = 15) -> dict[str, Any]:
    """Run tests, check the gate, and merge branch into the base only if both pass."""
    def emit(event: str, **fields: Any) -> None:
        """Report one gate event to the optional log callback.
        Arguments: event is the event name and **fields are structured
        attributes forwarded verbatim. Returns None; when log is None the
        event is dropped silently, and any exception raised by log propagates
        to the caller.
        """
        if log:
            log(event, **fields)

    if os.environ.get("NM_SKIP_GATE_TESTS") == "1":
        test_code, output = 0, "skipped: fixer already ran full tests"
    else:
        test_code, output = run_tests(repo_dir)
    if test_code != 0:
        emit("gate.tests_failed", branch=branch, detail=output[-2000:])
        return {"ok": False, "reason": "tests_failed", "detail": output}
    emit("gate.tests_passed", branch=branch)

    gate_failure = _evaluate_quality_gate(
        project_key, gate_timeout, gate_interval, emit, branch
    )
    if gate_failure is not None:
        return gate_failure
    measures = {}
    measures_project = project_key or os.environ.get("SONAR_PROJECT_KEY", "")
    if measures_project and log:
        try:
            measures = sonar_measures(measures_project)
        except Exception as exc:
            emit("gate.sonar_measures_warning", branch=branch, detail=str(exc))
    emit("gate.green", branch=branch, measures=measures, **measures)

    base = base_branch or default_base_branch(repo_dir)
    ahead = git(repo_dir, "rev-list", "--count", f"{base}..{branch}")
    if ahead.returncode == 0 and ahead.stdout.strip() == "0":
        emit("gate.blocked", branch=branch, reason="no_commits")
        return {"ok": False, "reason": "no_commits"}

    merged, detail = merge_to_main(repo_dir, branch, base_branch=base_branch)
    emit("gate.merged" if merged else "gate.merge_failed", branch=branch, detail=detail)
    if merged:
        deleted = git(repo_dir, "branch", "-d", branch)
        if deleted.returncode == 0:
            emit("gate.branch_deleted", branch=branch)
    return {
        "ok": merged,
        "reason": "merged" if merged else "merge_failed",
        "detail": detail,
    }
