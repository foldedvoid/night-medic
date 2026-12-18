"""Fetch SonarQube Cloud issues, or a local fixture for offline runs.

The real API is used whenever a project key is given (with ``SONAR_TOKEN``
as a Bearer token when set; public projects work without one, in which
case no ``Authorization`` header is sent at all) or when ``force_sonar``
is set.  The fixture is only a fallback for "no project and not forced".
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_FIXTURE = ROOT / "fixtures" / "issues.json"
SONAR_BASE_URL = "https://sonarcloud.io"
PAGE_SIZE = 100


def _normalize(raw):
    component = raw.get("component", "")
    file_path = raw.get("file") or (
        component.split(":", 1)[1] if ":" in component else component
    )
    return {
        "id": str(raw.get("id") or raw.get("key") or raw.get("rule") or "issue"),
        "title": raw.get("title") or raw.get("rule") or "SonarQube issue",
        "file": file_path,
        "line": int(raw.get("line") or 0),
        "message": raw.get("message", ""),
        "rule": raw.get("rule", ""),
        "severity": raw.get("severity", ""),
    }


def _load_fixture(fixture_path=None):
    path = Path(fixture_path or DEFAULT_FIXTURE)
    data = json.loads(path.read_text(encoding="utf-8"))
    issues = data.get("issues", data) if isinstance(data, dict) else data
    return [_normalize(issue) for issue in issues]


def _fetch_page(project_key, token, base_url, timeout, page):
    params = urllib.parse.urlencode({
        "componentKeys": project_key,
        "resolved": "false",
        "types": "CODE_SMELL,BUG,VULNERABILITY",
        "p": page,
        "ps": PAGE_SIZE,
    })
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/issues/search?{params}", headers=headers
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_issues(project_key=None, token=None, fixture_path=None,
                 base_url=SONAR_BASE_URL, timeout=30, force_sonar=False):
    """Return all normalized issues for a project, paging through the API.

    Falls back to the fixture only when no project key is given and
    ``force_sonar`` is False.  Without a token the API is still tried
    (public projects), just without an ``Authorization`` header.
    """
    token = os.environ.get("SONAR_TOKEN") if token is None else token
    if not project_key and not force_sonar and not token:
        return _load_fixture(fixture_path)
    if not project_key:
        raise ValueError("project_key is required to query SonarQube")
    issues = []
    page = 1
    while True:
        data = _fetch_page(project_key, token, base_url, timeout, page)
        batch = data.get("issues", [])
        issues.extend(_normalize(issue) for issue in batch)
        total = int(data.get("paging", {}).get("total", len(issues)))
        if not batch or len(issues) >= total:
            return issues
        page += 1
