"""Fetch SonarQube Cloud issues, or a local fixture for offline runs.

The real API is used whenever a project key is given (with ``SONAR_TOKEN``
as a Bearer token when set; public projects work without one, in which
case no ``Authorization`` header is sent at all) or when ``force_sonar``
is set.  The fixture is only a fallback for "no project and not forced".
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FIXTURE = ROOT / "fixtures" / "issues.json"
SONAR_BASE_URL = "https://sonarcloud.io"
PAGE_SIZE = 100
TITLE_LIMIT = 120
DEFAULT_ATTEMPTS = 3
RETRY_BASE_DELAY = 0.5
MAX_RETRY_DELAY = 30.0
SEVERITIES = ("BLOCKER", "CRITICAL", "MAJOR", "MINOR", "INFO")
DEFAULT_TYPES = ("CODE_SMELL", "BUG", "VULNERABILITY")


def _first_line(message: str | None) -> str:
    for line in (message or "").splitlines():
        line = line.strip()
        if line:
            return line[:TITLE_LIMIT]
    return ""


def _normalize(raw: Mapping[str, Any]) -> dict[str, Any]:
    component = raw.get("component", "")
    file_path = raw.get("file") or (
        component.split(":", 1)[1] if ":" in component else component
    )
    message = raw.get("message", "") or ""
    title = raw.get("title") or _first_line(message)
    return {
        "id": str(raw.get("id") or raw.get("key") or raw.get("rule") or "issue"),
        "title": title or raw.get("rule") or "SonarQube issue",
        "file": file_path,
        "line": int(raw.get("line") or 0),
        "message": message,
        "rule": raw.get("rule", ""),
        "severity": raw.get("severity", ""),
        "blocked_by": raw.get("blocked_by", "") or "",
        "type": raw.get("type") or raw.get("issueType") or "",
    }


def _normalize_types(
        types: str | Iterable[str] | None) -> tuple[str, ...]:
    if types is None:
        return DEFAULT_TYPES
    if isinstance(types, str):
        values = [part.strip() for part in types.split(",")]
    else:
        values = [str(part).strip() for part in types]
    values = tuple(value.upper() for value in values if value)
    return values or DEFAULT_TYPES


def _severity_rank(severity: str | None) -> int:
    value = (severity or "").upper()
    if value in SEVERITIES:
        return SEVERITIES.index(value)
    return len(SEVERITIES)


def _matches_filters(issue: Mapping[str, Any], types: Sequence[str],
                      min_rank: int | None) -> bool:
    issue_type = (issue.get("type") or "").upper()
    if issue_type and issue_type not in types:
        return False
    return not (min_rank is not None
                and _severity_rank(issue.get("severity")) > min_rank)


def _load_fixture(
        fixture_path: str | Path | None = None) -> list[dict[str, Any]]:
    path = Path(fixture_path or DEFAULT_FIXTURE)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"malformed fixture JSON in {path}: {exc}") from exc
    if isinstance(data, dict):
        if "issues" not in data:
            raise ValueError("fixture must contain a top-level 'issues' list")
        issues = data["issues"]
    else:
        issues = data
    if not isinstance(issues, list):
        raise ValueError("fixture 'issues' must be a list")
    for index, issue in enumerate(issues):
        if (not isinstance(issue, Mapping) or not issue.get("id")
                or not issue.get("title")):
            raise ValueError(
                f"fixture issue at index {index} must have 'id' and 'title'")
    return [_normalize(issue) for issue in issues]


def _ruff_issue_id(file_path: str, code: str, row: int) -> str:
    """Stable id for a ruff finding from its file, code and row."""
    key = f"{file_path}:{code}:{row}".encode()
    return hashlib.sha256(key).hexdigest()[:12]


def _normalize_ruff(raw: Mapping[str, Any]) -> dict[str, Any]:
    file_path = raw.get("filename") or raw.get("file") or ""
    code = raw.get("code") or ""
    location = raw.get("location") or {}
    try:
        row = int(location.get("row") or 0)
    except (TypeError, ValueError):
        row = 0
    message = raw.get("message") or ""
    title = _first_line(message) or code or "Ruff issue"
    return {
        "id": _ruff_issue_id(file_path, code, row),
        "title": title,
        "file": file_path,
        "line": row,
        "message": message,
        "rule": code,
        "severity": "",
        "type": "",
    }


def _load_ruff(ruff_path: str | Path) -> list[dict[str, Any]]:
    """Normalize `ruff check --output-format json` output."""
    data = json.loads(Path(ruff_path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("ruff JSON must be a list of findings")
    return [_normalize_ruff(raw) for raw in data]


def _jsonl_issue_id(file_path: str, rule: str, row: int,
                    message: str) -> str:
    """Stable id for an imported JSONL issue without an explicit id."""
    key = f"{file_path}:{rule}:{row}:{message}".encode()
    return hashlib.sha256(key).hexdigest()[:12]


def _normalize_jsonl(raw: Mapping[str, Any]) -> dict[str, Any]:
    file_path = raw.get("file") or ""
    try:
        row = int(raw.get("line") or 0)
    except (TypeError, ValueError):
        row = 0
    message = raw.get("message") or ""
    rule = raw.get("rule") or ""
    issue_id = raw.get("id")
    if not issue_id:
        issue_id = _jsonl_issue_id(file_path, rule, row, message)
    title = raw.get("title") or _first_line(message) or rule or "Imported issue"
    return {
        "id": str(issue_id),
        "title": title,
        "file": file_path,
        "line": row,
        "message": message,
        "rule": rule,
        "severity": raw.get("severity") or "",
        "type": raw.get("type") or "",
    }


def _load_jsonl(jsonl_path: str | Path) -> list[dict[str, Any]]:
    """Normalize one JSON object per line; skip blanks, report bad lines.

    A malformed line is reported on stderr with its 1-based line number and
    skipped rather than crashing the whole import.
    """
    issues = []
    with Path(jsonl_path).open(encoding="utf-8") as handle:
        for number, raw_line in enumerate(handle, start=1):
            text = raw_line.strip()
            if not text:
                continue
            try:
                raw = json.loads(text)
            except json.JSONDecodeError as exc:
                print(f"scout: skipping malformed JSONL line {number}: {exc}",
                      file=sys.stderr)
                continue
            if not isinstance(raw, dict):
                print(f"scout: skipping malformed JSONL line {number}: "
                      "expected a JSON object", file=sys.stderr)
                continue
            issues.append(_normalize_jsonl(raw))
    return issues


def _transient_error(exc: BaseException) -> bool:
    """True when an HTTP/URL error from Sonar is worth retrying."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or 500 <= exc.code < 600
    return isinstance(exc, urllib.error.URLError)


def _retry_delay(exc: BaseException, attempt: int,
                 max_delay: float = MAX_RETRY_DELAY) -> float:
    """Seconds to wait before retrying: capped Retry-After, else backoff."""
    if isinstance(exc, urllib.error.HTTPError):
        headers = getattr(exc, "headers", None)
        retry_after = headers.get("Retry-After") if headers else None
        if retry_after is not None:
            try:
                seconds = float(retry_after)
            except (TypeError, ValueError):
                seconds = None
            if seconds is not None and seconds >= 0:
                return min(seconds, max_delay)
    return min(RETRY_BASE_DELAY * (2 ** (attempt - 1)), max_delay)


def _validated_sonar_base_url(base_url: str) -> str:
    """Return ``base_url`` without trailing slash after scheme validation."""
    base = base_url.rstrip("/")
    if urllib.parse.urlparse(base).scheme not in ("http", "https"):
        raise ValueError(f"unsupported Sonar URL scheme: {base_url}")
    return base


def _fetch_page(project_key: str, token: str | None, base_url: str,
                timeout: float, page: int,
                attempts: int = DEFAULT_ATTEMPTS,
                sleep: Callable[[float], Any] = time.sleep,
                max_retry_delay: float = MAX_RETRY_DELAY,
                types: Sequence[str] = DEFAULT_TYPES,
                branch: str | None = None) -> dict[str, Any]:
    query = {
        "componentKeys": project_key,
        "resolved": "false",
        "types": ",".join(types),
        "p": page,
        "ps": PAGE_SIZE,
    }
    if branch:
        query["branch"] = branch
    params = urllib.parse.urlencode(query)
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    base = _validated_sonar_base_url(base_url)
    request = urllib.request.Request(  # noqa: S310 - scheme checked above
        f"{base}/api/issues/search?{params}", headers=headers
    )
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(  # noqa: S310 - scheme checked above
                request, timeout=timeout
            ) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.URLError as exc:
            if not _transient_error(exc) or attempt >= attempts:
                raise
            sleep(_retry_delay(exc, attempt, max_delay=max_retry_delay))


def fetch_issues(project_key: str | None = None,
                 token: str | None = None,
                 fixture_path: str | Path | None = None,
                 base_url: str = SONAR_BASE_URL, timeout: float = 30,
                 force_sonar: bool = False,
                 attempts: int = DEFAULT_ATTEMPTS,
                 sleep: Callable[[float], Any] = time.sleep,
                 min_severity: str | None = None,
                 types: str | Iterable[str] | None = None,
                 ruff_path: str | Path | None = None,
                 jsonl_path: str | Path | None = None,
                 branch: str | None = None) -> list[dict[str, Any]]:
    """Return normalized issues for a project, paging through the API.

    Falls back to the fixture only when no project key is given and
    ``force_sonar`` is False.  Without a token the API is still tried
    (public projects), just without an ``Authorization`` header.
    ``min_severity`` and ``types`` filter issues client-side too, so the
    fixture path honours the same filters as the API.  When ``branch`` is
    given, the Sonar issues API is queried for that branch.  When ``ruff_path``
    is given, the JSON from ``ruff check --output-format json`` is imported
    instead (no Sonar filters apply).  When ``jsonl_path`` is given, one JSON
    object per line is imported instead (no Sonar filters apply).
    """
    allowed_types = _normalize_types(types)
    min_rank = None
    if min_severity:
        requested = str(min_severity).strip().upper()
        if requested not in SEVERITIES:
            raise ValueError(
                f"unknown severity {min_severity!r}; expected one of "
                f"{', '.join(SEVERITIES)}"
            )
        min_rank = SEVERITIES.index(requested)
    if jsonl_path:
        # Imported findings carry no Sonar match guarantee, so the Sonar
        # filters do not apply to them.
        return _load_jsonl(jsonl_path)
    if ruff_path:
        # Ruff findings carry no Sonar severity/type, so the Sonar filters
        # do not apply to them.
        return _load_ruff(ruff_path)
    token = os.environ.get("SONAR_TOKEN") if token is None else token
    if not project_key and not force_sonar and not token:
        return [issue for issue in _load_fixture(fixture_path)
                if _matches_filters(issue, allowed_types, min_rank)]
    if not project_key:
        raise ValueError("project_key is required to query SonarQube")
    issues = []
    fetched = 0
    page = 1
    while True:
        data = _fetch_page(project_key, token, base_url, timeout, page,
                           attempts=attempts, sleep=sleep, types=allowed_types,
                           branch=branch)
        batch = data.get("issues", [])
        fetched += len(batch)
        issues.extend(
            issue for issue in (_normalize(raw) for raw in batch)
            if _matches_filters(issue, allowed_types, min_rank)
        )
        total = int(data.get("paging", {}).get("total", fetched))
        if not batch or fetched >= total:
            return issues
        page += 1
