from __future__ import annotations

from moonmind.workflows.temporal.runtime.paths import managed_runtime_artifact_root


def test_blank_artifact_env_normalizes_to_agent_jobs_artifacts(monkeypatch) -> None:
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_ARTIFACTS", " ")

    assert str(managed_runtime_artifact_root()) == "/work/agent_jobs/artifacts"
