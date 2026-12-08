"""An exhausted GitHub rate limit is not a permission denial on issue paths.

GitHub answers an exhausted primary limit with 403 and
``x-ratelimit-remaining: 0``, a secondary limit with 403 and ``Retry-After``,
and some limits with 429. Every issue read and write reports those as
``rate_limited`` with the time to wait, so renewal and reconciliation can wait
for the reset instead of treating the issue as forbidden. A real permission
403 still reports ``denied``.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from unittest.mock import patch

import httpx
import pytest

from moonmind.workflows.adapters.github_service import GitHubService

_RESET = int(time.time()) + 900

_PRIMARY = (
    403,
    {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(_RESET)},
    "API rate limit exceeded for installation.",
)
_SECONDARY = (
    403,
    {"retry-after": "90"},
    "You have exceeded a secondary rate limit.",
)
_TOO_MANY = (429, {"retry-after": "45"}, "Too many requests.")
_PERMISSION = (
    403,
    {"x-ratelimit-remaining": "4999"},
    "Resource not accessible by personal access token",
)

# (helper, call kwargs, request that fails, result flag key)
_HELPERS = {
    "get_issue": (
        {"repo": "o/r", "issue_number": 7},
        ("GET", "/repos/o/r/issues/7"),
        "ok",
    ),
    "check_issue_label_readiness:issue": (
        {"repo": "o/r", "issue_number": 7, "required_labels": ["status: in-progress"]},
        ("GET", "/repos/o/r/issues/7"),
        "ready",
    ),
    "check_issue_label_readiness:label": (
        {"repo": "o/r", "issue_number": 7, "required_labels": ["status: in-progress"]},
        ("GET", "/repos/o/r/labels/status: in-progress"),
        "ready",
    ),
    "ensure_lifecycle_label": (
        {"repo": "o/r", "label": "status: in-progress"},
        ("POST", "/repos/o/r/labels"),
        "ready",
    ),
    "add_issue_labels": (
        {"repo": "o/r", "issue_number": 7, "labels": ["status: in-progress"]},
        ("POST", "/repos/o/r/issues/7/labels"),
        "ok",
    ),
    "remove_issue_label": (
        {"repo": "o/r", "issue_number": 7, "label": "status: in-progress"},
        ("DELETE", "/repos/o/r/issues/7/labels/status: in-progress"),
        "ok",
    ),
    "close_issue": (
        {"repo": "o/r", "issue_number": 7},
        ("PATCH", "/repos/o/r/issues/7"),
        "ok",
    ),
    "list_issue_comments": (
        {"repo": "o/r", "issue_number": 7},
        ("GET", "/repos/o/r/issues/7/comments"),
        "ok",
    ),
    "create_issue_comment": (
        {"repo": "o/r", "issue_number": 7, "body": "attempt"},
        ("POST", "/repos/o/r/issues/7/comments"),
        "ok",
    ),
    "update_issue_comment": (
        {"repo": "o/r", "comment_id": 31, "body": "attempt"},
        ("PATCH", "/repos/o/r/issues/comments/31"),
        "ok",
    ),
}


async def _call(helper: str, failure: tuple[int, dict[str, str], str]):
    kwargs, (method, path), flag = _HELPERS[helper]
    status, headers, message = failure
    requests: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if (request.method, request.url.path) == (method, path):
            return httpx.Response(status, headers=headers, json={"message": message})
        # Only the issue read precedes the failing label read.
        return httpx.Response(200, json={"number": 7, "state": "open"})

    client_class = httpx.AsyncClient
    with patch(
        "moonmind.workflows.adapters.github_service.httpx.AsyncClient",
        side_effect=lambda **kw: client_class(
            transport=httpx.MockTransport(respond), **kw
        ),
    ):
        name = helper.split(":", 1)[0]
        result = await getattr(GitHubService(), name)(github_token="fixture", **kwargs)
    assert (method, path) in requests
    assert result[flag] is False
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("helper", sorted(_HELPERS))
async def test_primary_rate_limit_403_reports_rate_limited_with_reset(helper):
    result = await _call(helper, _PRIMARY)

    assert result["reasonCode"] == "rate_limited", result
    assert result["httpStatus"] == 403
    assert result["resetAt"] == datetime.fromtimestamp(_RESET, timezone.utc).isoformat()
    assert 0 < result["retryAfterSeconds"] <= 900
    assert "rate limit" in result["summary"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("helper", sorted(_HELPERS))
async def test_secondary_rate_limit_403_reports_rate_limited_with_retry_after(helper):
    result = await _call(helper, _SECONDARY)

    assert result["reasonCode"] == "rate_limited", result
    assert result["httpStatus"] == 403
    assert result["retryAfterSeconds"] == 90
    assert "resetAt" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("helper", sorted(_HELPERS))
async def test_429_reports_rate_limited_with_retry_after(helper):
    result = await _call(helper, _TOO_MANY)

    assert result["reasonCode"] == "rate_limited", result
    assert result["httpStatus"] == 429
    assert result["retryAfterSeconds"] == 45


@pytest.mark.asyncio
@pytest.mark.parametrize("helper", sorted(_HELPERS))
async def test_permission_403_still_reports_denied(helper):
    result = await _call(helper, _PERMISSION)

    assert result["reasonCode"] == "denied", result
    assert result["httpStatus"] == 403
    assert "retryAfterSeconds" not in result and "resetAt" not in result


@pytest.mark.asyncio
async def test_get_issue_returns_the_issue_payload():
    def respond(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("GET", "/repos/o/r/issues/7")
        return httpx.Response(200, json={"number": 7, "state": "open", "labels": []})

    client_class = httpx.AsyncClient
    with patch(
        "moonmind.workflows.adapters.github_service.httpx.AsyncClient",
        side_effect=lambda **kw: client_class(
            transport=httpx.MockTransport(respond), **kw
        ),
    ):
        result = await GitHubService().get_issue(
            repo="o/r", issue_number=7, github_token="fixture"
        )

    assert result == {
        "ok": True,
        "reasonCode": "read",
        "issue": {"number": 7, "state": "open", "labels": []},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, json={"message": "Server Error"}),
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json=["not", "an", "issue"]),
    ],
    ids=["server_error", "malformed_json", "not_an_object"],
)
async def test_get_issue_reports_unknown_reads_as_unknown(response):
    client_class = httpx.AsyncClient
    with patch(
        "moonmind.workflows.adapters.github_service.httpx.AsyncClient",
        side_effect=lambda **kw: client_class(
            transport=httpx.MockTransport(lambda _request: response), **kw
        ),
    ):
        result = await GitHubService().get_issue(
            repo="o/r", issue_number=7, github_token="fixture"
        )

    assert result["ok"] is False
    assert result["reasonCode"] == "outcome_unknown"
