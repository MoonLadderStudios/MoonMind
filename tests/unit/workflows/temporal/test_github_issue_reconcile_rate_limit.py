"""Reconcile waits for GitHub's rate-limit reset instead of spending requests.

The 5-minute reconcile shares the account's REST budget with running agents.
Once GitHub reports the budget exhausted (a 403 with
``x-ratelimit-remaining: 0``, a secondary-limit 403 with ``Retry-After``, or a
429), the scan stops, records when the limit lifts, and makes no GitHub
requests before then. A throttled probe is not a permission failure.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from moonmind.workflows.temporal.activities import (
    github_issue_reconciliation_activities as acts,
)
from tests.unit.workflows.temporal.test_github_issue_reconciliation_4182 import (
    FakeGitHubService,
    _handoff_body,
    _issue,
)

REPO = "o/r"
NOW = datetime(2026, 12, 8, 5, 0, tzinfo=UTC)
_RELEASED = {
    "pending_disposition": "",
    "activity": "released",
    "pr_url": "",
    "pr_head_sha": "",
    "pr_base": "",
}


class CountingService(FakeGitHubService):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.reads: list[tuple[str, int]] = []
        self.throttled: dict[int, dict[str, Any]] = {}

    async def get_issue(self, *, repo: str, issue_number: int) -> dict[str, Any]:
        self.reads.append(("issue", issue_number))
        if issue_number in self.throttled:
            return dict(self.throttled[issue_number])
        return await super().get_issue(repo=repo, issue_number=issue_number)

    async def list_issue_comments(
        self, *, repo: str, issue_number: int, github_token=None
    ):
        self.reads.append(("comments", issue_number))
        return await super().list_issue_comments(repo=repo, issue_number=issue_number)


@pytest.fixture
def github(monkeypatch):
    """Serve the open-issue listing; count every listing request."""
    served: dict[str, Any] = {"service": None, "listing": None, "requests": 0}
    original = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        served["requests"] += 1
        if served["listing"] is not None:
            return served["listing"]
        if int(request.url.params.get("page", "1")) > 1:
            return httpx.Response(200, json=[])
        return httpx.Response(
            200,
            json=[
                {
                    "number": number,
                    "state": issue.get("state", "open"),
                    "labels": [{"name": name} for name in issue.get("labels", [])],
                    "updated_at": "2026-12-08T00:00:00Z",
                }
                for number, issue in sorted(served["service"].issues.items())
            ],
        )

    class Client(original):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    clock = {"now": NOW}
    monkeypatch.setattr(acts, "_utc_now", lambda: clock["now"])
    served["clock"] = clock
    return served


def _service() -> CountingService:
    return CountingService(
        issues={2: _issue("status: code-review"), 3: _issue("status: needs-attention")},
        comments={
            2: [_handoff_body(issue_number=2, **_RELEASED)],
            3: [_handoff_body(issue_number=3, **_RELEASED)],
        },
    )


async def _scan(service: CountingService, tmp_path) -> dict[str, Any]:
    return await acts.reconcile_github_issue_handoffs(
        repository=REPO, state_dir=str(tmp_path), service=service
    )


def _held_until(result: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(result["scan"]["rateLimitedUntil"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "headers", "wait"),
    [
        (
            403,
            {
                "x-ratelimit-remaining": "0",
                "x-ratelimit-reset": str(
                    int((NOW + timedelta(minutes=40)).timestamp())
                ),
            },
            2400,
        ),
        (403, {"retry-after": "600"}, 600),
        (429, {"retry-after": "120"}, 120),
    ],
    ids=["primary_403", "secondary_403", "too_many_429"],
)
async def test_rate_limited_listing_holds_reconcile_until_the_reset(
    github, tmp_path, status, headers, wait
) -> None:
    service = _service()
    github["service"] = service
    github["listing"] = httpx.Response(
        status, headers=headers, json={"message": "API rate limit exceeded"}
    )

    first = await _scan(service, tmp_path)

    assert first["ok"] is False and first["admissionAllowed"] is False
    assert first["reasonCode"] == "github_connectivity_insufficient"
    assert "rate limited" in first["summary"]
    reset = NOW + timedelta(seconds=wait)
    assert reset <= _held_until(first) <= reset + timedelta(seconds=1)
    assert github["requests"] == 1 and service.reads == []

    # Before the reset a run reports the same hold without asking GitHub.
    github["clock"]["now"] = reset - timedelta(seconds=30)
    held = await _scan(service, tmp_path)
    assert held["ok"] is False and held["admissionAllowed"] is False
    assert held["reasonCode"] == "github_connectivity_insufficient"
    assert _held_until(held) == _held_until(first)
    assert github["requests"] == 1 and service.reads == []

    # After the reset the scan runs again.
    github["clock"]["now"] = reset + timedelta(seconds=5)
    github["listing"] = None
    resumed = await _scan(service, tmp_path)
    assert resumed["ok"] is True
    assert "rateLimitedUntil" not in resumed["scan"]
    assert github["requests"] > 1 and ("issue", 2) in service.reads


@pytest.mark.asyncio
async def test_rate_limited_issue_read_stops_the_scan_and_holds(
    github, tmp_path
) -> None:
    service = _service()
    github["service"] = service
    service.throttled[2] = {
        "ok": False,
        "reasonCode": "rate_limited",
        "httpStatus": 403,
        "retryAfterSeconds": 900,
        "summary": "Issue read rate limited with HTTP 403 for o/r#2; retry after 900 seconds.",
    }

    result = await _scan(service, tmp_path)

    assert result["ok"] is False
    assert result["reasonCode"] == "github_connectivity_insufficient"
    # The scan stops at the throttled issue instead of spending more requests.
    assert service.reads == [("issue", 2)]
    assert [item["issueNumber"] for item in result["results"]] == [2]
    assert result["results"][0]["reasonCode"] == "rate_limited"
    assert _held_until(result) == NOW + timedelta(seconds=900)


@pytest.mark.asyncio
async def test_rate_limited_access_probe_is_not_a_permission_failure(
    github, tmp_path
) -> None:
    service = _service()
    github["service"] = service
    probes = []

    async def probe_token(**kwargs: Any) -> dict[str, Any]:
        probes.append(kwargs)
        return {
            "repositoryAccessible": None,
            "permissionChecklist": [],
            "retryAfterSeconds": 300,
            "diagnostics": [
                {
                    "operation": "repository",
                    "httpStatus": 403,
                    "message": "API rate limit exceeded",
                    "retryable": True,
                    "retryAfterSeconds": 300,
                }
            ],
        }

    service.probe_token = probe_token

    result = await _scan(service, tmp_path)

    assert result["reasonCode"] == "github_connectivity_insufficient"
    assert result["readiness"]["reasonCode"] != "github_permissions_insufficient"
    assert _held_until(result) == NOW + timedelta(seconds=300)
    assert github["requests"] == 0 and service.reads == []

    again = await _scan(service, tmp_path)
    assert again["reasonCode"] == "github_connectivity_insufficient"
    assert len(probes) == 1
