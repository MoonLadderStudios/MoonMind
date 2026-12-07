"""Unit tests for stale worker code detection (MoonLadderStudios/MoonMind#4224)."""

from __future__ import annotations

import asyncio
import time
import json
import urllib.error
import urllib.request
from typing import Any

import pytest

from moonmind.schemas.agent_runtime_models import (
    AgentRunHandle,
    AgentRunResult,
    AgentRunStatus,
)
from moonmind.workflows.adapters.base_external_agent_adapter import (
    BaseExternalAgentAdapter,
)
from moonmind.workflows.temporal import worker_code_identity as wci
from moonmind.workflows.temporal.worker_code_identity import (
    WorkerCodeAdmissionError,
    WorkerCodeIdentity,
    collect_worker_code_freshness,
    compare_code_identities,
    compute_package_digest,
    enforce_worker_code_admission,
    evaluate_worker_freshness,
    format_stale_code_message,
    readiness_urls_from_env,
    resolve_git_revision,
    resolve_worker_code_identity,
    stale_workers_only,
)
from moonmind.workflows.temporal.worker_healthcheck import (
    WorkerHealthState,
    _build_response_body,
    start_healthcheck_server,
)


@pytest.fixture(autouse=True)
def _clear_digest_cache():
    wci._STARTUP_IDENTITY = None
    yield
    wci._STARTUP_IDENTITY = None


def _clear_code_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOONMIND_BUILD_SHA", raising=False)
    monkeypatch.delenv("MOONMIND_IMAGE_DIGEST", raising=False)
    monkeypatch.delenv("MOONMIND_CODE_PACKAGE_ROOT", raising=False)


def test_resolve_git_revision_prefers_build_sha_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv("MOONMIND_BUILD_SHA", "abc123")
    revision, source = resolve_git_revision(repo_root=tmp_path)
    assert revision == "abc123"
    assert source == "MOONMIND_BUILD_SHA"


def test_resolve_git_revision_unknown_outside_repo(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _clear_code_env(monkeypatch)
    revision, source = resolve_git_revision(repo_root=tmp_path)
    assert revision is None
    assert source == "unknown"


def test_compute_package_digest_detects_module_change(tmp_path) -> None:
    module = tmp_path / "mod.py"
    module.write_text("x = 1\n", encoding="utf-8")
    first = compute_package_digest(tmp_path)
    assert first is not None and first.startswith("sha256:")
    module.write_text("x = 2\n", encoding="utf-8")
    second = compute_package_digest(tmp_path)
    assert second is not None and second != first


def test_compare_equal_identities_is_healthy() -> None:
    startup = WorkerCodeIdentity(revision="abc", digest="sha256:1", source="git")
    current = WorkerCodeIdentity(revision="abc", digest="sha256:1", source="git")
    assert compare_code_identities(startup, current) == "healthy"


def test_compare_different_revision_is_stale() -> None:
    startup = WorkerCodeIdentity(revision="old", digest="sha256:1", source="git")
    current = WorkerCodeIdentity(revision="new", digest="sha256:1", source="git")
    assert compare_code_identities(startup, current) == "stale"


def test_compare_same_revision_changed_digest_is_stale() -> None:
    startup = WorkerCodeIdentity(revision="abc", digest="sha256:1", source="git")
    current = WorkerCodeIdentity(revision="abc", digest="sha256:2", source="git")
    assert compare_code_identities(startup, current) == "stale"


def test_compare_missing_startup_identity_is_unknown_not_healthy() -> None:
    startup = WorkerCodeIdentity(revision=None, digest=None, source="unknown")
    current = WorkerCodeIdentity(revision="abc", digest="sha256:1", source="git")
    assert compare_code_identities(startup, current) == "unknown"


def test_compare_missing_current_identity_is_unknown() -> None:
    startup = WorkerCodeIdentity(revision="abc", digest="sha256:1", source="git")
    current = WorkerCodeIdentity(revision=None, digest=None, source="unknown")
    assert compare_code_identities(startup, current) == "unknown"


def test_admission_blocks_only_when_all_known_workers_stale() -> None:
    checkout = WorkerCodeIdentity(revision="new", source="git")
    stale = evaluate_worker_freshness(
        name="workflow",
        startup=WorkerCodeIdentity(revision="old", source="git"),
        current=checkout,
    )
    blocked, items = stale_workers_only([stale])
    assert blocked is True
    assert [item.name for item in items] == ["workflow"]
    with pytest.raises(WorkerCodeAdmissionError, match="stale_code"):
        enforce_worker_code_admission([stale])


def test_admission_fail_open_when_all_unknown() -> None:
    unknown = evaluate_worker_freshness(
        name="workflow",
        startup=WorkerCodeIdentity(),
        current=WorkerCodeIdentity(revision="new", source="git"),
    )
    assert unknown.status == "unknown"
    blocked, _ = stale_workers_only([unknown])
    assert blocked is False
    assert enforce_worker_code_admission([unknown]) == []


def test_admission_allows_mixed_healthy_and_stale() -> None:
    checkout = WorkerCodeIdentity(revision="new", source="git")
    healthy = evaluate_worker_freshness(
        name="a", startup=WorkerCodeIdentity(revision="new", source="git"), current=checkout
    )
    stale = evaluate_worker_freshness(
        name="b", startup=WorkerCodeIdentity(revision="old", source="git"), current=checkout
    )
    blocked, remaining = stale_workers_only([healthy, stale])
    assert blocked is False
    assert [item.name for item in remaining] == ["b"]


def test_readiness_urls_from_env_supports_named_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "MOONMIND_WORKER_READINESS_URLS",
        "workflow=http://w:8080/readyz, http://other:8080/readyz",
    )
    monkeypatch.delenv("TEMPORAL_WORKFLOW_READINESS_URL", raising=False)
    assert readiness_urls_from_env() == [
        ("workflow", "http://w:8080/readyz"),
        ("other", "http://other:8080/readyz"),
    ]


def test_readiness_urls_from_env_derives_hostname_for_bare_workflow_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MOONMIND_WORKER_READINESS_URLS", raising=False)
    monkeypatch.setenv(
        "TEMPORAL_WORKFLOW_READINESS_URL",
        "http://temporal-worker-core:8080/readyz",
    )
    assert readiness_urls_from_env() == [
        ("workflow", "http://temporal-worker-core:8080/readyz"),
    ]


def test_collect_worker_code_freshness_reports_both_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOONMIND_BUILD_SHA", "checkout-rev")
    current = WorkerCodeIdentity(revision="checkout-rev", source="MOONMIND_BUILD_SHA")

    def _probe(url: str) -> dict[str, Any]:
        assert url == "http://w:8080/readyz"
        return {"codeRevision": "startup-rev", "codeDigest": "sha256:x"}

    freshness = collect_worker_code_freshness(
        [("workflow", "http://w:8080/readyz")], current=current, probe=_probe
    )
    assert len(freshness) == 1
    assert freshness[0].status == "stale"
    assert freshness[0].startup_revision == "startup-rev"
    assert freshness[0].current_revision == "checkout-rev"
    message = format_stale_code_message(freshness)
    assert "stale_code" in message and "workflow" in message


def test_worker_health_state_missing_identity_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_code_env(monkeypatch)
    state = WorkerHealthState(
        temporal_connected=True, workers_constructed=True, pollers_started=True
    )
    payload = state.code_identity()
    assert payload["codeRevision"] == "unknown"
    assert payload["codeIdentityStatus"] == "unknown"


def test_worker_health_state_reports_stale_with_both_revisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOONMIND_BUILD_SHA", "checkout-rev")
    state = WorkerHealthState(
        temporal_connected=True,
        workers_constructed=True,
        pollers_started=True,
        code_revision="startup-rev",
        code_identity_source="git",
    )
    state.record_checkout_identity(WorkerCodeIdentity(revision="checkout-rev"), started_at=time.monotonic())
    payload = state.code_identity()
    assert payload["codeIdentityStatus"] == "stale"
    assert payload["reasonCode"] == "stale_code"
    assert payload["staleCode"]["startupRevision"] == "startup-rev"
    # The checkout revision may carry a -dirty suffix when the working tree
    # has uncommitted changes; the stale signal is what matters here.
    assert payload["staleCode"]["currentRevision"].startswith("checkout-rev")


def test_readiness_body_reports_stale_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOONMIND_BUILD_SHA", "checkout-rev")
    monkeypatch.setenv("TEMPORAL_WORKER_FLEET", "workflow")
    state = WorkerHealthState(
        temporal_connected=True,
        workers_constructed=True,
        pollers_started=True,
        code_revision="startup-rev",
        code_identity_source="git",
    )
    state.record_checkout_identity(WorkerCodeIdentity(revision="checkout-rev"), started_at=time.monotonic())
    body = json.loads(_build_response_body(state, readiness=True))
    assert body["codeRevision"] == "startup-rev"
    assert body["codeIdentityStatus"] == "stale"
    assert body["reasonCode"] == "stale_code"
    assert body["staleCode"]["worker"] == "workflow"
    assert body["staleCode"]["currentRevision"].startswith("checkout-rev")


def _fetch_readyz_no_proxy(port: int, timeout: float = 5.0) -> tuple[int | None, dict[str, Any]]:
    """Fetch /readyz bypassing proxy env (localhost must never go via squid)."""

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        raw = opener.open(f"http://127.0.0.1:{port}/readyz", timeout=timeout).read()
        return None, json.loads(raw)
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


@pytest.mark.asyncio
async def test_readyz_serves_503_while_stale_and_200_after_restart(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _clear_code_env(monkeypatch)
    module = tmp_path / "worker_mod.py"
    module.write_text("v = 1\n", encoding="utf-8")
    monkeypatch.setenv("MOONMIND_CODE_PACKAGE_ROOT", str(tmp_path))
    monkeypatch.setenv("TEMPORAL_WORKER_FLEET", "workflow")
    monkeypatch.setenv("WORKER_HEALTHCHECK_PORT", "0")
    monkeypatch.setattr("moonmind.workflows.temporal.worker_healthcheck._IDENTITY_REFRESH_SECONDS", 0.01)

    startup = resolve_worker_code_identity(package_root=tmp_path)
    state = WorkerHealthState(
        temporal_connected=True,
        workers_constructed=True,
        pollers_started=True,
        code_revision=startup.revision,
        code_digest=startup.digest,
        code_identity_source=startup.source,
    )
    server = await start_healthcheck_server(state)
    assert server is not None
    port = server.sockets[0].getsockname()[1]
    loop = asyncio.get_running_loop()

    def _get() -> tuple[int | None, dict[str, Any]]:
        return _fetch_readyz_no_proxy(port)

    try:
        code, body = await loop.run_in_executor(None, _get)
        assert code is None, body
        assert body["codeIdentityStatus"] == "healthy"

        # A changed source becomes non-ready within the background refresh bound.
        module.write_text("v = 2\n", encoding="utf-8")
        for _ in range(100):
            code, body = await loop.run_in_executor(None, _get)
            if code == 503:
                break
            await asyncio.sleep(0.01)
        assert code == 503, body
        assert body["codeIdentityStatus"] == "stale"
        assert body["reasonCode"] == "stale_code"
        assert body["staleCode"]["startupRevision"] == (startup.revision or "unknown")
        assert body["staleCode"]["currentRevision"] == (startup.revision or "unknown")
        assert body["staleCode"]["worker"] == "workflow"

        # A restart re-records the identity and clears the stale signal.
        restarted = resolve_worker_code_identity(package_root=tmp_path)
        state.code_revision = restarted.revision
        state.code_digest = restarted.digest
        state.code_identity_source = restarted.source
        code, body = await loop.run_in_executor(None, _get)
        assert code is None, body
        assert body["codeIdentityStatus"] == "healthy"
    finally:
        server.close()
        await server.wait_closed()


def test_agent_run_models_carry_worker_code_revision() -> None:
    handle = AgentRunHandle(
        runId="run-1",
        agentKind="managed",
        agentId="agent",
        status="running",
        startedAt="2026-09-11T00:00:00Z",
        workerCodeRevision="abc123",
    )
    assert handle.worker_code_revision == "abc123"
    assert handle.model_dump(by_alias=True)["workerCodeRevision"] == "abc123"

    status = AgentRunStatus(
        runId="run-1", agentKind="managed", agentId="agent", status="running"
    )
    assert status.worker_code_revision is None

    result = AgentRunResult(workerCodeRevision="rev-2")
    assert result.worker_code_revision == "rev-2"


def test_base_adapter_builders_stamp_worker_code_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOONMIND_BUILD_SHA", "worker-rev")
    handle = BaseExternalAgentAdapter.build_handle(
        run_id="r",
        agent_id="openclaw",
        status="running",
        provider_status="ACTIVE",
        normalized_status="running",
    )
    # The checkout may be dirty (e.g. remediation edits in flight), in which
    # case the revision carries a '-dirty' suffix; the stamped env base is
    # what matters here.
    assert str(handle.worker_code_revision).startswith("worker-rev")
    assert str(handle.metadata["workerCodeRevision"]).startswith("worker-rev")

    status = BaseExternalAgentAdapter.build_status(
        run_id="r",
        agent_id="openclaw",
        status="running",
        provider_status="ACTIVE",
        normalized_status="running",
    )
    assert str(status.worker_code_revision).startswith("worker-rev")

    result = BaseExternalAgentAdapter.build_result(
        run_id="r",
        provider_status="COMPLETE",
        normalized_status="completed",
        provider_name="OpenClaw",
    )
    assert str(result.worker_code_revision).startswith("worker-rev")
    assert str(result.metadata["workerCodeRevision"]).startswith("worker-rev")


def test_probe_worker_readiness_parses_503_stale_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 503 stale_code body must not degrade to unknown (fail-open bypass)."""

    from moonmind.workflows.temporal.worker_code_identity import (
        probe_worker_readiness,
    )

    body = json.dumps(
        {
            "codeRevision": "startup-rev",
            "codeDigest": "sha256:x",
            "codeIdentitySource": "git",
            "codeIdentityStatus": "stale",
            "reasonCode": "stale_code",
        }
    ).encode("utf-8")

    http_error = urllib.error.HTTPError(
        "http://w:8080/readyz",
        503,
        "Service Unavailable",
        {},
        __import__("io").BytesIO(body),
    )

    class _FailingOpener:
        def open(self, request, timeout=None):
            raise http_error

    monkeypatch.setattr(
        "moonmind.workflows.temporal.worker_code_identity._no_proxy_opener",
        lambda: _FailingOpener(),
    )
    payload = probe_worker_readiness("http://w:8080/readyz")
    assert payload is not None
    assert payload["codeIdentityStatus"] == "stale"
    assert payload["codeRevision"] == "startup-rev"


def test_collect_worker_code_freshness_expands_group_children_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The supervisor envelope (children, no top-level identity) per-lane."""

    monkeypatch.setenv("MOONMIND_BUILD_SHA", "checkout-rev")
    current = WorkerCodeIdentity(revision="checkout-rev", source="MOONMIND_BUILD_SHA")

    def _probe(url: str) -> dict[str, Any]:
        assert url == "http://group:8080/readyz"
        return {
            "status": "unhealthy",
            "children": [
                {
                    "fleet": "workflow",
                    "codeRevision": "checkout-rev",
                    "codeDigest": "sha256:x",
                    "codeIdentitySource": "MOONMIND_BUILD_SHA",
                },
                {
                    "fleet": "workflow",
                    "codeRevision": "startup-rev",
                    "codeDigest": "sha256:y",
                    "codeIdentitySource": "MOONMIND_BUILD_SHA",
                },
            ],
        }

    freshness = collect_worker_code_freshness(
        [("workflow", "http://group:8080/readyz")], current=current, probe=_probe
    )
    assert len(freshness) == 2
    by_name = {item.name: item.status for item in freshness}
    assert by_name["workflow/workflow"] == "healthy"
    assert by_name["workflow/workflow-1"] == "stale"


def test_current_worker_code_revision_falls_back_to_digest() -> None:
    from moonmind.workflows.temporal.worker_code_identity import (
        current_worker_code_revision,
    )

    wci._STARTUP_IDENTITY = WorkerCodeIdentity(
        revision=None, digest="sha256:abc", source="package-digest"
    )
    assert current_worker_code_revision() == "sha256:abc"
    wci._STARTUP_IDENTITY = WorkerCodeIdentity()
    assert current_worker_code_revision() == "unknown"


# ---------------------------------------------------------------------------
# Author-scope cutover (MoonLadderStudios/MoonMind#4257, AC14/R7)
# ---------------------------------------------------------------------------


def test_author_scope_enforcement_modules_are_inside_digest_roots() -> None:
    """Old workers cannot silently run the new author scope.

    Every production module that enforces the self-authored default is a
    ``*.py`` file under the worker digest roots, so any worker whose code
    predates enforcement reports a different digest and the stale-code
    admission gate (or a coordinated drain-and-replace cutover) keeps new
    author-scoped executions off it. Shipping the checkbox ahead of
    enforcement would require these modules to live outside the hashed
    sources.
    """
    import moonmind.workflows.adapters.github_service as github_service_module
    import moonmind.workflows.executions.preset_readiness as readiness_module
    import moonmind.workflows.temporal.github_issue_search as search_module
    import moonmind.workflows.temporal.story_output_tools as tools_module
    from pathlib import Path

    roots = [root.resolve() for root in wci._default_digest_roots()]
    assert roots, "worker digest must cover at least one source root"
    for module in (
        search_module,
        tools_module,
        github_service_module,
        readiness_module,
    ):
        path = Path(module.__file__).resolve()
        assert path.suffix == ".py"
        assert any(
            path.is_relative_to(root) for root in roots
        ), f"{path} must sit under a worker digest root"


def test_stale_only_fleet_rejects_new_author_scoped_execution() -> None:
    """New author-scoped UserWorkflows stop before search on stale workers.

    The admission gate runs before any issue-search activity: when every
    known worker predates enforcement, ``enforce_worker_code_admission``
    raises ``stale_code`` instead of admitting the execution. Unknown
    readiness stays fail-open and visible in the readiness detail.
    """
    checkout = WorkerCodeIdentity(revision="new", source="git")
    stale_fleet = [
        evaluate_worker_freshness(
            name=name,
            startup=WorkerCodeIdentity(revision="old", source="git"),
            current=checkout,
        )
        for name in ("workflow", "integrations")
    ]
    with pytest.raises(WorkerCodeAdmissionError, match="stale_code"):
        enforce_worker_code_admission(stale_fleet)
