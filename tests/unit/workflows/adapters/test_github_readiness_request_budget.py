"""Readiness polls must not re-read unchanged GitHub state (MoonLadderStudios/MoonMind#5487).

A waiting pull request shares the account's 5,000/hour REST limit with every
other workflow. Branch protection is read once per head and carried by the
gate, and every paginated readiness read stops at a fixed page cap with an
explicit incomplete result instead of following ``Link: next`` forever.
"""

from __future__ import annotations

from collections import Counter
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from moonmind.workflows.adapters import github_service
from moonmind.workflows.adapters.github_service import GitHubService

REPO = "o/r"
PR = 7
HEAD = "a" * 40
NEXT_HEAD = "b" * 40
WHEN = "2026-12-08T08:00:00Z"
REQUEST = {
    "provider": "codex",
    "headSha": HEAD,
    "requestCommentId": 100,
    "requestedAt": WHEN,
}
COMMAND = {"id": 100, "body": "@codex review", "created_at": WHEN}
PROTECTION_PATHS = {
    "branches/main",
    "branches/main/protection",
    "rules/branches/main",
}
_RealAsyncClient = httpx.AsyncClient


class CountingGitHub:
    """Serve one open PR waiting on running CI, counting every request."""

    def __init__(self, *, head: str = HEAD) -> None:
        self.head = head
        self.requests: Counter[str] = Counter()
        self.routes: dict[str, Any] = {}

    def respond(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix(f"/repos/{REPO}/")
        self.requests[path] += 1
        if path in self.routes:
            route = self.routes[path]
            result = route(request) if callable(route) else route
            if isinstance(result, httpx.Response):
                return result
            return httpx.Response(200, json=result)
        if path == f"pulls/{PR}":
            body: Any = {
                "state": "open",
                "merged": False,
                "mergeable_state": "blocked",
                "head": {"sha": self.head},
                "base": {"ref": "main", "sha": "c" * 40},
            }
        elif path == f"commits/{self.head}/status":
            body = {"state": "pending", "statuses": []}
        elif path == f"commits/{self.head}/check-runs":
            body = {
                "check_runs": [
                    {"name": "ci", "status": "in_progress", "conclusion": None}
                ]
            }
        elif path == "branches/main":
            body = {"name": "main", "protected": True}
        elif path == "branches/main/protection":
            body = {"required_status_checks": {"contexts": ["ci"], "checks": []}}
        elif path == "rules/branches/main":
            body = []
        elif path == "actions/runs":
            body = {"workflow_runs": []}
        elif path == f"issues/{PR}/comments":
            body = [COMMAND]
        elif path in {f"pulls/{PR}/reviews", f"issues/{PR}/reactions"}:
            body = []
        elif path.startswith("issues/comments/") and path.endswith("/reactions"):
            body = []
        else:
            raise AssertionError(f"unexpected GitHub request {path}")
        return httpx.Response(200, json=body)

    def client(self):
        transport = httpx.MockTransport(self.respond)
        return patch(
            "moonmind.workflows.adapters.github_service.httpx.AsyncClient",
            side_effect=lambda *_args, **_kwargs: _RealAsyncClient(
                transport=transport, trust_env=False
            ),
        )


def endless_pages(body: Any, *, pages: int = 50):
    """Each page links to another, far past the cap, as a runaway collection would."""

    def route(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        if page >= pages:
            return httpx.Response(200, json=body)
        url = request.url.copy_set_param("page", str(page + 1))
        return httpx.Response(200, json=body, headers={"Link": f'<{url}>; rel="next"'})

    return route


async def evaluate(github: CountingGitHub, **kwargs: Any):
    kwargs.setdefault("policy", {"checks": "required", "automatedReview": "disabled"})
    with github.client():
        return await GitHubService().evaluate_pull_request_readiness(
            repo=REPO,
            pr_number=PR,
            head_sha=HEAD,
            github_token="synthetic-token",
            **kwargs,
        )


@pytest.mark.asyncio
async def test_branch_protection_is_read_once_per_head() -> None:
    github = CountingGitHub()

    first = await evaluate(github)

    assert first.ready is False
    assert [blocker["kind"] for blocker in first.blockers] == ["checks_running"]
    assert first.required_check_policy == {
        "headSha": HEAD,
        "baseRef": "main",
        "contexts": ["ci"],
    }
    assert set(github.requests) >= PROTECTION_PATHS

    github.requests.clear()
    second = await evaluate(github, required_check_policy=first.required_check_policy)

    # An unchanged head reuses the carried policy: PR, status and check runs only.
    assert github.requests == Counter(
        {f"pulls/{PR}": 1, f"commits/{HEAD}/status": 1, f"commits/{HEAD}/check-runs": 1}
    )
    assert second.blockers == first.blockers
    assert second.required_check_policy == first.required_check_policy

    github.head = NEXT_HEAD
    github.requests.clear()
    third = await evaluate(github, required_check_policy=first.required_check_policy)

    assert PROTECTION_PATHS <= set(github.requests)
    assert third.required_check_policy == {
        "headSha": NEXT_HEAD,
        "baseRef": "main",
        "contexts": ["ci"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "protection,carried",
    [
        (httpx.Response(404, json={"message": "Branch not protected"}), True),
        (httpx.Response(403, json={"message": "Must have admin rights"}), True),
        (httpx.Response(503, json={"message": "Unavailable"}), False),
        (
            httpx.Response(
                403,
                json={"message": "API rate limit exceeded"},
                headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1"},
            ),
            False,
        ),
        (httpx.Response(200, content=b"not json"), False),
    ],
)
async def test_only_settled_protection_reads_are_carried(protection, carried) -> None:
    github = CountingGitHub()
    github.routes["branches/main/protection"] = protection

    result = await evaluate(github)

    # Unknown policy still gates every status; a transient failure is re-read.
    assert result.ready is False
    if carried:
        assert result.required_check_policy == {
            "headSha": HEAD,
            "baseRef": "main",
            "contexts": None,
        }
    else:
        assert result.required_check_policy is None


@pytest.mark.asyncio
async def test_malformed_carried_policy_is_ignored() -> None:
    github = CountingGitHub()

    result = await evaluate(
        github,
        required_check_policy={"headSha": HEAD, "baseRef": "main", "contexts": "ci"},
    )

    assert PROTECTION_PATHS <= set(github.requests)
    assert result.required_check_policy["contexts"] == ["ci"]


def _incomplete(result, source: str) -> dict[str, Any]:
    blockers = [
        blocker
        for blocker in result.blockers
        if blocker["kind"] == "external_state_unavailable"
        and "incomplete" in blocker["summary"]
    ]
    assert len(blockers) == 1, result.blockers
    blocker = blockers[0]
    assert source in blocker["summary"]
    assert str(github_service.GITHUB_READINESS_MAX_PAGES) in blocker["summary"]
    assert blocker["retryable"] is False
    return blocker


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,body,source",
    [
        (
            f"commits/{HEAD}/status",
            {"state": "pending", "statuses": []},
            "commit status",
        ),
        (f"commits/{HEAD}/check-runs", {"check_runs": []}, "check run"),
    ],
)
async def test_check_pagination_stops_at_the_cap(path, body, source) -> None:
    github = CountingGitHub()
    github.routes[path] = endless_pages(body)

    result = await evaluate(github)

    assert github.requests[path] == github_service.GITHUB_READINESS_MAX_PAGES
    assert result.ready is False
    assert result.checks_complete is None
    _incomplete(result, source)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,source",
    [
        (f"pulls/{PR}/reviews", "reviews"),
        (f"issues/{PR}/comments", "request_comments"),
        ("issues/comments/100/reactions", "issue_reactions"),
        (f"issues/{PR}/reactions", "issue_reactions"),
    ],
)
async def test_review_evidence_pagination_stops_at_the_cap(path, source) -> None:
    github = CountingGitHub()
    github.routes[path] = endless_pages([COMMAND] if "comments" in path else [])

    result = await evaluate(
        github,
        policy={"checks": "disabled", "automatedReview": "required"},
        review_loop_enabled=True,
        review_request=REQUEST,
    )

    assert github.requests[path] == github_service.GITHUB_READINESS_MAX_PAGES
    assert result.ready is False
    assert result.automated_review_complete is None
    _incomplete(result, source)


@pytest.mark.asyncio
async def test_codex_reaction_pagination_stops_at_the_cap() -> None:
    github = CountingGitHub()
    github.routes[f"issues/{PR}/reactions"] = endless_pages([])

    result = await evaluate(
        github, policy={"checks": "disabled", "automatedReview": "required"}
    )

    assert github.requests[f"issues/{PR}/reactions"] == (
        github_service.GITHUB_READINESS_MAX_PAGES
    )
    assert result.ready is False
    _incomplete(result, "review reaction")


@pytest.mark.asyncio
async def test_optional_actions_proof_stops_at_the_cap_without_a_blocker() -> None:
    github = CountingGitHub()
    github.routes["actions/runs"] = endless_pages({"workflow_runs": []})

    result = await evaluate(github, review_loop_enabled=True)

    assert github.requests["actions/runs"] == github_service.GITHUB_READINESS_MAX_PAGES
    assert result.checks_active_for_review is False
    assert [blocker["kind"] for blocker in result.blockers] == ["checks_running"]
