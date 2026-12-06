"""GitHub Issue notification channel (lele-style, optional).

Enabled when ``GITHUB_TOKEN`` + ``GITHUB_REPOSITORY`` are set. Issues are the
one channel that reaches a phone without any third-party push service: GitHub
sends its own email/App push for every new issue.

Lifecycle used by the verification flow:

* ``open_issue``   — a304/303 verification pauses a clock-in → create an issue
  carrying the Alipay deep link;
* ``comment_issue``— the ticket was renewed or the record was confirmed →
  append a comment (never edit history);
* ``close_issue``  — verification finished/timed out → close;
* ``clean_old``    — keep the board tidy: close our stale issues beyond a
  retention window (daily job).

Issues are tagged with ``ISSUE_MARKER`` in the title so cleanup can never touch
issues the operator opened by hand.
"""

from __future__ import annotations

import logging
from typing import Any

import requests

from ..settings import get_settings

logger = logging.getLogger(__name__)

ISSUE_MARKER = "[gxy-auto]"
_API = "https://api.github.com"
_TIMEOUT = 10


def _config() -> tuple[str, str]:
    notify = get_settings().notify
    token = (notify.get("github_token") or "").strip()
    repo = (notify.get("github_repo") or "").strip()
    if "/" not in repo:
        return "", ""
    return token, repo


def enabled() -> bool:
    token, repo = _config()
    return bool(token and repo)


def _headers() -> dict[str, str]:
    token, _ = _config()
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "gongxueyun-console",
    }


def open_issue(title: str, body: str) -> int | None:
    """Create an issue; returns its number, or None when disabled/failed."""
    if not enabled():
        return None
    _, repo = _config()
    try:
        response = requests.post(
            f"{_API}/repos/{repo}/issues",
            headers=_headers(),
            json={"title": f"{ISSUE_MARKER} {title}"[:200], "body": body[:6000]},
            timeout=_TIMEOUT,
        )
        if response.status_code == 201:
            number = int(response.json().get("number") or 0)
            logger.info("github issue created: #%s", number)
            return number
        logger.info("github issue create failed: HTTP %s", response.status_code)
    except (requests.RequestException, ValueError) as exc:
        logger.info("github issue create error: %s", type(exc).__name__)
    return None


def comment_issue(number: int, body: str) -> bool:
    if not enabled() or not number:
        return False
    _, repo = _config()
    try:
        response = requests.post(
            f"{_API}/repos/{repo}/issues/{number}/comments",
            headers=_headers(),
            json={"body": body[:6000]},
            timeout=_TIMEOUT,
        )
        return response.status_code == 201
    except requests.RequestException as exc:
        logger.info("github issue comment error: %s", type(exc).__name__)
        return False


def close_issue(number: int, comment: str = "") -> bool:
    if not enabled() or not number:
        return False
    if comment:
        comment_issue(number, comment)
    _, repo = _config()
    try:
        response = requests.patch(
            f"{_API}/repos/{repo}/issues/{number}",
            headers=_headers(),
            json={"state": "closed"},
            timeout=_TIMEOUT,
        )
        return response.status_code == 200
    except requests.RequestException as exc:
        logger.info("github issue close error: %s", type(exc).__name__)
        return False


def clean_old(*, keep_open_max: int = 5, older_than_days: int = 7) -> int:
    """Close our own stale issues; never touches issues without the marker.

    ``keep_open_max`` always keeps the newest N marker issues open (so an
    in-flight verification link is never closed by cleanup), the rest are
    closed when they exceed ``older_than_days``.
    """
    if not enabled():
        return 0
    import datetime as dt

    _, repo = _config()
    closed = 0
    try:
        response = requests.get(
            f"{_API}/repos/{repo}/issues",
            headers=_headers(),
            params={"state": "open", "per_page": 100},
            timeout=_TIMEOUT,
        )
        if response.status_code != 200:
            return 0
        ours: list[dict[str, Any]] = [
            item
            for item in response.json()
            if isinstance(item, dict)
            and not item.get("pull_request")
            and str(item.get("title") or "").startswith(ISSUE_MARKER)
        ]
        # Newest first (issue numbers grow), keep the newest N untouched.
        ours.sort(key=lambda item: int(item.get("number") or 0), reverse=True)
        cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=older_than_days)
        for item in ours[keep_open_max:]:
            created = item.get("created_at")
            if not isinstance(created, str):
                continue
            try:
                stamp = dt.datetime.fromisoformat(created.replace("Z", "+00:00"))
            except ValueError:
                continue
            if stamp >= cutoff:
                continue
            if close_issue(int(item.get("number") or 0), "🧹 自动清理：任务已结束超过一周。"):
                closed += 1
    except (requests.RequestException, ValueError) as exc:
        logger.info("github cleanup error: %s", type(exc).__name__)
    if closed:
        logger.info("github cleanup closed %s stale issue(s)", closed)
    return closed
