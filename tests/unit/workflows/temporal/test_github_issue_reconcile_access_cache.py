"""An idle reconcile schedule must not re-prove unchanged access (MoonLadderStudios/MoonMind#5487).

Every five-minute run used to call ``GET /user`` and the publish access probe
per repository before listing issues. Successful access is now remembered per
repository and token fingerprint for an hour; failures are never remembered.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from moonmind.workflows.adapters.github_service import GitHubService
from moonmind.workflows.temporal.activities import (
    github_issue_reconciliation_activities as acts,
)

REPO = "o/r"
START = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
PROBE_PATHS = {
    f"/repos/{REPO}",
    f"/repos/{REPO}/branches/main",
    f"/repos/{REPO}/pulls",
}


class TokenService(GitHubService):
    """The real adapter with a test-selected reconcile token."""

    def __init__(self, token: str) -> None:
        super().__init__()
        self.token = token

    async def resolve_github_token(
        self, explicit_token=None, *, repo=None, operations=()
    ):
        return self.token, None


@pytest.fixture
def github(monkeypatch):
    """Count every GitHub request the reconcile run makes, on a fake clock."""

    served: dict[str, Any] = {
        "requests": Counter(),
        "now": START,
        "routes": {},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        served["requests"][path] += 1
        if path in served["routes"]:
            return served["routes"][path]
        if path == "/user":
            return httpx.Response(200, json={"id": 1, "login": "moonmind-bot"})
        if path == f"/repos/{REPO}":
            return httpx.Response(
                200,
                json={
                    "full_name": REPO,
                    "default_branch": "main",
                    "permissions": {"admin": False, "push": True, "pull": True},
                },
            )
        if path == f"/repos/{REPO}/branches/main":
            return httpx.Response(
                200, json={"name": "main", "commit": {"sha": "c" * 40}}
            )
        if path in {f"/repos/{REPO}/pulls", f"/repos/{REPO}/issues"}:
            # An idle repository: nothing open to reconcile.
            return httpx.Response(200, json=[])
        raise AssertionError(f"unexpected GitHub request {path}")

    original = httpx.AsyncClient

    class Client(original):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(acts, "_utc_now", lambda: served["now"])
    monkeypatch.setenv("GITHUB_TOKEN", "token-a")
    return served


async def _run(tmp_path, token: str = "token-a") -> dict[str, Any]:
    return await acts.reconcile_github_issue_handoffs(
        repository=REPO, state_dir=str(tmp_path), service=TokenService(token)
    )


def _probes(requests: Counter) -> int:
    return requests[f"/repos/{REPO}"]


@pytest.mark.asyncio
async def test_idle_reconcile_hour_spends_a_stated_request_budget(
    github, tmp_path
) -> None:
    for run in range(12):
        github["now"] = START + timedelta(minutes=5 * run)
        result = await _run(tmp_path)
        assert result["ok"] is True
        assert result["readiness"]["ready"] is True

    # One identity read, one three-read publish probe, and twelve listings:
    # 16 requests an hour per idle repository (it was 12 x 5 = 60).
    assert github["requests"] == Counter(
        {"/user": 1, **{path: 1 for path in PROBE_PATHS}, f"/repos/{REPO}/issues": 12}
    )
    assert sum(github["requests"].values()) == 16

    github["requests"].clear()
    github["now"] = START + timedelta(hours=1)
    await _run(tmp_path)

    # The hour has passed: access is proven again before it is trusted.
    assert github["requests"]["/user"] == 1
    assert _probes(github["requests"]) == 1


@pytest.mark.asyncio
async def test_remembered_access_follows_the_token(
    github, tmp_path, monkeypatch
) -> None:
    await _run(tmp_path)
    github["requests"].clear()

    monkeypatch.setenv("GITHUB_TOKEN", "token-b")
    github["now"] += timedelta(minutes=5)
    await _run(tmp_path, token="token-b")

    assert github["requests"]["/user"] == 1
    assert _probes(github["requests"]) == 1
    state = (tmp_path / "pending_sync.json").read_text(encoding="utf-8")
    assert "token-a" not in state and "token-b" not in state


@pytest.mark.asyncio
async def test_failed_access_is_never_remembered(github, tmp_path) -> None:
    github["routes"][f"/repos/{REPO}"] = httpx.Response(
        404, json={"message": "Not Found"}
    )

    first = await _run(tmp_path)
    github["now"] += timedelta(minutes=5)
    second = await _run(tmp_path)

    assert first["readiness"]["ready"] is False
    assert second["readiness"]["ready"] is False
    assert _probes(github["requests"]) == 2


@pytest.mark.asyncio
async def test_a_failed_scan_re_proves_access(github, tmp_path) -> None:
    await _run(tmp_path)
    github["routes"][f"/repos/{REPO}/issues"] = httpx.Response(
        401, json={"message": "Bad credentials"}
    )
    github["now"] += timedelta(minutes=5)
    failed = await _run(tmp_path)
    assert failed["ok"] is False

    github["requests"].clear()
    del github["routes"][f"/repos/{REPO}/issues"]
    github["now"] += timedelta(minutes=5)
    await _run(tmp_path)

    assert _probes(github["requests"]) == 1


@pytest.mark.asyncio
async def test_unknown_identity_is_retried_without_re_probing(github, tmp_path) -> None:
    github["routes"]["/user"] = httpx.Response(403, json={"message": "Forbidden"})
    await _run(tmp_path)
    github["requests"].clear()

    del github["routes"]["/user"]
    github["now"] += timedelta(minutes=5)
    await _run(tmp_path)
    github["now"] += timedelta(minutes=5)
    await _run(tmp_path)

    # Identity is best-effort: it is looked up until known, then remembered.
    assert github["requests"]["/user"] == 1
    assert _probes(github["requests"]) == 0
