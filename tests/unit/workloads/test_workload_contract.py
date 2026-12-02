"""Contract tests for the workload request and result schemas."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from moonmind.schemas.workload_models import (
    UnrestrictedContainerRequest,
    UnrestrictedDockerRequest,
    WorkloadRequest,
    WorkloadResult,
    parse_size_bytes,
)


def _request(**overrides: object) -> WorkloadRequest:
    payload: dict[str, object] = {
        "profileId": "local-python",
        "agentRunId": "task-1",
        "stepId": "step-test",
        "attempt": 1,
        "toolName": "container.run_workload",
        "repoDir": "/work/agent_jobs/task-1/repo",
        "artifactsDir": "/work/agent_jobs/task-1/artifacts/step-test",
        "command": ["pytest", "-q"],
        "envOverrides": {"CI": "1"},
        "timeoutSeconds": 300,
        "resources": {"cpu": "2", "memory": "2g"},
        "sessionId": "session-1",
        "sessionEpoch": 2,
        "sourceTurnId": "turn-1",
    }
    payload.update(overrides)
    return WorkloadRequest.model_validate(payload)


def test_size_parser_uses_docker_binary_units() -> None:
    assert parse_size_bytes("512m") == 512 * 1024**2
    assert parse_size_bytes("2gb") == 2 * 1024**3
    assert parse_size_bytes("1ti") == 1024**4

    with pytest.raises(ValueError, match="invalid size"):
        parse_size_bytes("1p")

def test_request_rejects_empty_command() -> None:
    with pytest.raises(ValidationError, match="command"):
        _request(command=[])

def test_workload_result_serializes_bounded_metadata() -> None:
    result = WorkloadResult.model_validate(
        {
            "requestId": "mm-workload-task-1-step-test-1",
            "profileId": "local-python",
            "status": "failed",
            "labels": {
                "moonmind.kind": "workload",
                "moonmind.agent_run_id": "task-1",
            },
            "exitCode": 2,
            "durationSeconds": 12.5,
            "stdoutRef": "artifact:stdout",
            "stderrRef": "artifact:stderr",
            "diagnosticsRef": "artifact:diagnostics",
            "outputRefs": {"report": "artifact:report"},
            "metadata": {"summary": "pytest failed"},
        }
    )

    dumped = result.model_dump(by_alias=True)
    assert dumped["stdoutRef"] == "artifact:stdout"
    assert dumped["stderrRef"] == "artifact:stderr"
    assert dumped["metadata"] == {"summary": "pytest failed"}

def test_workload_request_rejects_declared_output_paths_outside_artifacts_dir() -> None:
    with pytest.raises(ValueError, match="declaredOutputs"):
        _request(declaredOutputs={"output.primary": "../outside.txt"})

    with pytest.raises(ValueError, match="declaredOutputs"):
        _request(declaredOutputs={"output.primary": "/tmp/outside.txt"})

def test_workload_request_rejects_session_continuity_declared_outputs() -> None:
    with pytest.raises(ValueError, match="session continuity"):
        _request(declaredOutputs={"session.summary": "summary.json"})

@pytest.mark.parametrize("artifact_class", ["runtime.stdout", "output.logs"])
def test_workload_request_rejects_runtime_reserved_declared_outputs(
    artifact_class: str,
) -> None:
    with pytest.raises(ValueError, match="runtime artifact classes"):
        _request(declaredOutputs={artifact_class: "logs.txt"})

def test_workload_request_normalizes_collect_globs() -> None:
    request = _request(
        collectGlobs=[
            ".artifacts/**/*.json",
            ".artifacts\\latest\\gate.json",
            ".artifacts/**/*.json",
        ]
    )
    # Backslashes are normalized to POSIX and duplicates collapse, preserving order.
    assert request.collect_globs == (
        ".artifacts/**/*.json",
        ".artifacts/latest/gate.json",
    )

@pytest.mark.parametrize(
    "pattern",
    ["/abs/out/*.json", "../escape/*.json", "a/../../b/*.json", "."],
)
def test_workload_request_rejects_collect_globs_escaping_workspace(pattern: str) -> None:
    with pytest.raises(ValueError, match="collectGlobs"):
        _request(collectGlobs=[pattern])

def test_unrestricted_requests_accept_collect_globs() -> None:
    container = UnrestrictedContainerRequest.model_validate(
        {
            "agentRunId": "task-1",
            "stepId": "step-test",
            "attempt": 1,
            "toolName": "container.run_container",
            "repoDir": "/work/agent_jobs/task-1/repo",
            "artifactsDir": "/work/agent_jobs/task-1/artifacts/step-test",
            "scratchDir": "/work/agent_jobs/task-1/scratch/step-test",
            "image": "python:3.12-slim",
            "command": ["python", "build.py"],
            "collectGlobs": ["dist/**/*"],
        }
    )
    assert container.collect_globs == ("dist/**/*",)

    docker = UnrestrictedDockerRequest.model_validate(
        {
            "agentRunId": "task-1",
            "stepId": "step-test",
            "attempt": 1,
            "toolName": "container.run_docker",
            "repoDir": "/work/agent_jobs/task-1/repo",
            "artifactsDir": "/work/agent_jobs/task-1/artifacts/step-test",
            "command": ["docker", "compose", "up"],
            "collectGlobs": ["reports/*.xml"],
        }
    )
    assert docker.collect_globs == ("reports/*.xml",)

def test_unrestricted_container_request_accepts_runtime_container_shape() -> None:
    request = UnrestrictedContainerRequest.model_validate(
        {
            "agentRunId": "task-1",
            "stepId": "step-test",
            "attempt": 1,
            "toolName": "container.run_container",
            "repoDir": "/work/agent_jobs/task-1/repo",
            "artifactsDir": "/work/agent_jobs/task-1/artifacts/step-test",
            "scratchDir": "/work/agent_jobs/task-1/scratch",
            "image": "ghcr.io/example/runtime:1.2.3",
            "entrypoint": ["/bin/bash", "-lc"],
            "command": ["pytest", "-q"],
            "workdir": "/work/agent_jobs/task-1/repo",
            "envOverrides": {"CI": "1"},
            "cacheMounts": [
                {
                    "source": "build_cache",
                    "target": "/work/cache",
                }
            ],
            "networkMode": "bridge",
            "timeoutSeconds": 300,
            "declaredOutputs": {"output.primary": "reports/results.json"},
        }
    )

    assert request.image == "ghcr.io/example/runtime:1.2.3"
    assert request.tool_name == "container.run_container"
    assert request.command == ("pytest", "-q")
    assert request.cache_mounts[0].source == "build_cache"

def test_unrestricted_docker_request_requires_docker_cli_prefix() -> None:
    with pytest.raises(ValidationError, match="docker"):
        UnrestrictedDockerRequest.model_validate(
            {
                "agentRunId": "task-1",
                "stepId": "step-test",
                "attempt": 1,
                "toolName": "container.run_docker",
                "repoDir": "/work/agent_jobs/task-1/repo",
                "artifactsDir": "/work/agent_jobs/task-1/artifacts/step-test",
                "command": ["bash", "-lc", "docker ps"],
            }
        )

