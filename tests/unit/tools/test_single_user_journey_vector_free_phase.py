"""The live journey's ``vector_free`` phase proves retirement without side effects.

``tools/first_run_journey_3938.sh`` runs ``tools/single_user_journey_checks.py
vector_free`` on every candidate instance. The phase reads ``/healthz`` and the
served OpenAPI, submits a probe carrying an explicit retired retrieval
requirement, and must see a structured retirement rejection that created no
execution. These tests drive the phase against a recording fake API.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from moonmind.workflows.executions.execution_contract import (
    WorkflowContractError,
    reject_retired_vector_fields,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_retired_probe_is_rejected_by_production_admission() -> None:
    module = _load_journey_helper()

    probe = module.vector_free_retired_probe()
    assert isinstance(probe, dict) and isinstance(probe.get("payload"), dict)
    with pytest.raises(WorkflowContractError, match="4105"):
        reject_retired_vector_fields(probe["payload"], field_path="payload")


def test_phase_runs_only_on_candidate_instances() -> None:
    # The post-upgrade candidate reuses fresh_journey (which runs the phase);
    # the pre-upgrade source release must not run it inline.
    shell = (REPO_ROOT / "tools/first_run_journey_3938.sh").read_text(encoding="utf-8")
    assert "fresh_journey after-upgrade" in shell
    pre_upgrade_body = shell.split("bring_up 3")[1].split("Upgrading $PROJECT_NAME")[0]
    assert "vector_free" not in pre_upgrade_body


def _load_journey_helper():
    import importlib.util

    helper_path = REPO_ROOT / "tools/single_user_journey_checks.py"
    spec = importlib.util.spec_from_file_location(
        "single_user_journey_checks_vector_free", helper_path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_RETIREMENT_422 = {
    "detail": {
        "code": "invalid_execution_request",
        "message": (
            "payload.rag has been retired (MoonLadderStudios/MoonMind#4105). "
            "Remove the vector retrieval/indexing fields."
        ),
    }
}


class _RecordingJourneyApi:
    """Fake live API recording the ``vector_free`` phase's requests.

    ``persist_probe`` simulates a regression that stores the rejected probe
    before answering 422; ``health``/``rejection`` override the responses.
    """

    def __init__(
        self,
        *,
        health: dict | None = None,
        rejection: object = None,
        persist_probe: bool = False,
    ) -> None:
        self.calls: list[tuple[str, str]] = []
        self.health = health or {"status": "ok", "database": "connected"}
        self.rejection = _RETIREMENT_422 if rejection is None else rejection
        self.persist_probe = persist_probe
        self.executions: dict[str, dict] = {
            "mm:existing": {"workflowId": "mm:existing", "title": "journey"}
        }

    def request(self, method, path, *, body=None, expect=(200,), **_kwargs):
        import json

        self.calls.append((method, path.split("?")[0]))
        if (method, path) == ("GET", "/healthz"):
            status, payload = 200, self.health
        elif (method, path) == ("GET", "/openapi.json"):
            status, payload = 200, {"paths": {"/healthz": {}, "/api/executions": {}}}
        elif method == "GET" and path.startswith("/api/executions?"):
            status, payload = 200, {"items": list(self.executions.values())}
        elif method == "GET" and path.startswith("/api/executions/"):
            workflow_id = path.rsplit("/", 1)[1].replace("%3A", ":")
            status, payload = 200, self.executions[workflow_id]
        elif (method, path) == ("POST", "/api/executions"):
            if self.persist_probe:
                instructions = body["payload"]["workflow"]["instructions"]
                self.executions["mm:probe"] = {
                    "workflowId": "mm:probe",
                    "title": instructions,
                }
            status, payload = 422, self.rejection
        else:
            raise AssertionError(f"unexpected request {method} {path}")
        assert status in expect, (method, path, status)
        return status, json.dumps(payload).encode()

    def json(self, method, path, **kwargs):
        import json

        return json.loads(self.request(method, path, **kwargs)[1])


def test_vector_free_journey_phase_probes_live_boundaries() -> None:
    """The live phase reads health/OpenAPI and probes without side effects."""
    module = _load_journey_helper()
    api = _RecordingJourneyApi()
    state: dict = {}

    module.vector_free(api, state)

    assert api.calls == [
        ("GET", "/healthz"),
        ("GET", "/openapi.json"),
        ("GET", "/api/executions"),
        ("POST", "/api/executions"),
        ("GET", "/api/executions"),
    ]
    assert state["vector_free"] == {
        "healthz": "ok",
        "openapiPaths": 2,
        "retiredRejected": True,
    }
    probe = module.vector_free_retired_probe("marker")
    assert module.RETIRED_VECTOR_DIAGNOSTIC not in str(
        probe
    ), "probe text could satisfy the retirement diagnostic by echo"


@pytest.mark.parametrize(
    "health",
    [
        {"status": "ok", "milvus": {"status": "connected"}},
        {"status": "ok", "services": {"embedding_service": "ready"}},
        {"status": "ok", "backends": [{"pgvector": "up"}]},
        {"status": "ok", "qdrant": "connected"},
    ],
)
def test_vector_free_journey_phase_rejects_retired_health_backend(
    health: dict,
) -> None:
    module = _load_journey_helper()
    api = _RecordingJourneyApi(health=health)

    with pytest.raises(module.JourneyFailure, match="retired vector backend"):
        module.vector_free(api, {})
    assert ("POST", "/api/executions") not in api.calls


@pytest.mark.parametrize(
    "rejection",
    [
        # A generic validation error echoing the probe input.
        {
            "detail": [
                {
                    "msg": "invalid",
                    "input": {"instructions": "vector-free journey retired probe"},
                }
            ]
        },
        {"detail": {"code": "invalid_execution_request", "message": "retired vector"}},
        {"detail": {"code": "other", "message": _RETIREMENT_422["detail"]["message"]}},
    ],
)
def test_vector_free_journey_phase_requires_structured_retirement_diagnostic(
    rejection: object,
) -> None:
    module = _load_journey_helper()
    api = _RecordingJourneyApi(rejection=rejection)

    with pytest.raises(module.JourneyFailure, match="retirement diagnostic"):
        module.vector_free(api, {})


def test_vector_free_journey_phase_rejects_nested_execution_identity() -> None:
    module = _load_journey_helper()
    rejection = {
        "detail": {**_RETIREMENT_422["detail"], "execution": {"workflowId": "mm:x"}}
    }
    api = _RecordingJourneyApi(rejection=rejection)

    with pytest.raises(module.JourneyFailure, match="execution identity"):
        module.vector_free(api, {})


def test_vector_free_journey_phase_rejects_persisted_probe() -> None:
    module = _load_journey_helper()
    api = _RecordingJourneyApi(persist_probe=True)

    with pytest.raises(module.JourneyFailure, match="persisted executions"):
        module.vector_free(api, {})


def test_journey_execution_list_reads_the_dashboard_list_across_pages() -> None:
    """The journey lists executions through the dashboard's source=temporal path."""
    module = _load_journey_helper()
    pages = {
        "": {"items": [{"workflowId": "mm:a"}], "nextPageToken": "next/1"},
        "next/1": {"items": [{"workflowId": "mm:b"}], "nextPageToken": None},
    }
    paths: list[str] = []

    class _ListApi:
        def json(self, method, path, **_kwargs):
            from urllib.parse import parse_qs, urlsplit

            assert method == "GET"
            paths.append(path)
            query = parse_qs(urlsplit(path).query)
            assert query["source"] == ["temporal"]
            return pages[query.get("nextPageToken", [""])[0]]

    assert set(module.list_executions(_ListApi())) == {"mm:a", "mm:b"}
    assert len(paths) == 2
