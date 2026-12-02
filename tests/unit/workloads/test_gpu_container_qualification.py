"""CPU-capable qualification fixtures for generic NVIDIA GPU containers.

Qualification layer 1 for MoonLadderStudios/MoonMind#3777. Every test here runs
on an ordinary CPU-only runner and proves the generic contract owned by
``moonmind/workloads/gpu.py`` and the GPU request models: caller-owned request
data, device-request construction, launch-refusal classification, the negative
matrix, and evidence-bound qualification records. Container-job GPU behavior is
covered in ``tests/unit/workflows/temporal/test_container_job_gpu_resources.py``;
the real-NVIDIA leg lives in
``tests/integration/workloads/test_nvidia_container_qualification_journey.py``.

No test in this module interprets the workload: the image and command are opaque
caller data.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from moonmind.schemas.workload_models import (
    UnrestrictedContainerRequest,
    UnrestrictedDockerRequest,
    WorkloadGpuRequest,
)
from moonmind.workloads.gpu import (
    GPU_CONTAINER_REQUEST_SCHEMA_VERSION,
    GPU_DEVICE_REQUEST_REJECTED,
    build_gpu_qualification_record,
    classify_gpu_launch_failure,
    gpu_device_request_args,
    moonmind_revision,
    parse_image_digest,
)

# Fixture data only. These are caller-supplied request values, never MoonMind
# defaults: nothing in ``moonmind/`` references them.
QUALIFICATION_IMAGE = "docker.io/library/qualification-fixture:1.0.0"
QUALIFICATION_COMMAND = ("sh", "-lc", "probe --emit report.json")


def _workspace(tmp_path: Path, agent_run_id: str) -> dict[str, Path]:
    root = tmp_path / "agent-workspaces"
    repo = root / agent_run_id / "repo"
    artifacts = root / agent_run_id / "artifacts" / "gpu-step"
    scratch = root / agent_run_id / "scratch" / "gpu-step"
    for path in (repo, artifacts, scratch):
        path.mkdir(parents=True, exist_ok=True)
    return {"root": root, "repo": repo, "artifacts": artifacts, "scratch": scratch}


def _container_request_payload(
    paths: dict[str, Path],
    *,
    agent_run_id: str = "task-gpu",
    step_id: str = "gpu-step",
    attempt: int = 1,
    gpu: dict[str, Any] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    resources: dict[str, Any] = {"cpu": "2", "memory": "2g"}
    if gpu is not None:
        resources["gpu"] = gpu
    payload: dict[str, Any] = {
        "toolName": "container.run_container",
        "agentRunId": agent_run_id,
        "stepId": step_id,
        "attempt": attempt,
        "repoDir": str(paths["repo"]),
        "artifactsDir": str(paths["artifacts"]),
        "scratchDir": str(paths["scratch"]),
        "image": QUALIFICATION_IMAGE,
        "command": list(QUALIFICATION_COMMAND),
        "networkMode": "none",
        "timeoutSeconds": 120,
        "resources": resources,
        "declaredOutputs": {"output.primary": "gpu/report.json"},
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# Generic request ownership
# ---------------------------------------------------------------------------


def test_gpu_request_defaults_to_all_devices_for_the_supported_vendor() -> None:
    gpu = WorkloadGpuRequest()

    assert gpu.vendor == "nvidia"
    assert gpu.count == "all"
    assert gpu_device_request_args(gpu) == ["--gpus", "all"]


def test_gpu_request_realizes_numeric_count_as_the_device_request() -> None:
    assert gpu_device_request_args(WorkloadGpuRequest(count=2)) == ["--gpus", "2"]


def test_gpu_request_survives_serialization_and_dispatch(tmp_path: Path) -> None:
    paths = _workspace(tmp_path, "task-gpu")
    request = UnrestrictedContainerRequest.model_validate(
        _container_request_payload(paths, gpu={"vendor": "nvidia", "count": 4})
    )

    wire = json.loads(request.model_dump_json(by_alias=True, exclude_none=True))
    round_tripped = UnrestrictedContainerRequest.model_validate(wire)

    assert wire["resources"]["gpu"] == {"vendor": "nvidia", "count": 4}
    assert round_tripped.resources.gpu == request.resources.gpu
    assert round_tripped.image == QUALIFICATION_IMAGE
    assert round_tripped.command == QUALIFICATION_COMMAND


def test_any_repository_skill_can_produce_the_gpu_request_shape(
    tmp_path: Path,
) -> None:
    """The request is plain JSON: no MoonMind-private field is required."""

    from moonmind.schemas.workload_models import parse_workload_request

    paths = _workspace(tmp_path, "task-gpu")
    skill_emitted = json.loads(
        json.dumps(_container_request_payload(paths, gpu={"count": "all"}))
    )

    parsed = parse_workload_request(skill_emitted)

    assert isinstance(parsed, UnrestrictedContainerRequest)
    assert parsed.resources.gpu == WorkloadGpuRequest(count="all")
    assert parsed.image == QUALIFICATION_IMAGE


# ---------------------------------------------------------------------------
# Negative matrix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "gpu",
    [
        {"vendor": "amd"},
        {"vendor": "intel", "count": 1},
        {"vendor": ""},
    ],
)
def test_unsupported_gpu_vendor_is_rejected(tmp_path: Path, gpu: dict[str, Any]) -> None:
    paths = _workspace(tmp_path, "task-gpu")

    with pytest.raises(ValidationError, match="nvidia"):
        UnrestrictedContainerRequest.model_validate(
            _container_request_payload(paths, gpu=gpu)
        )


@pytest.mark.parametrize(
    "gpu",
    [
        {"count": 0},
        {"count": -1},
        {"count": "many"},
        {"count": "all", "devices": ["0"]},
        {"count": 1.5},
        # Values that Pydantic's integer coercion would otherwise realize as a
        # device count the caller never declared.
        {"count": True},
        {"count": False},
        {"count": "2"},
        {"count": " 2 "},
        {"count": 2.0},
        {"count": None},
        {"count": []},
    ],
)
def test_malformed_gpu_request_is_rejected(tmp_path: Path, gpu: dict[str, Any]) -> None:
    paths = _workspace(tmp_path, "task-gpu")

    with pytest.raises(ValidationError):
        UnrestrictedContainerRequest.model_validate(
            _container_request_payload(paths, gpu=gpu)
        )


def test_raw_docker_cli_request_rejects_a_gpu_resource(tmp_path: Path) -> None:
    paths = _workspace(tmp_path, "task-gpu")

    with pytest.raises(ValidationError, match="resources.gpu"):
        UnrestrictedDockerRequest.model_validate(
            {
                "toolName": "container.run_docker",
                "agentRunId": "task-gpu",
                "stepId": "gpu-step",
                "attempt": 1,
                "repoDir": str(paths["repo"]),
                "artifactsDir": str(paths["artifacts"]),
                "command": ["docker", "ps"],
                "resources": {"gpu": {"count": "all"}},
            }
        )


@pytest.mark.parametrize(
    "declared",
    [
        {"output.primary": "../escape.json"},
        {"output.primary": "/etc/passwd"},
    ],
)
def test_unsafe_declared_output_path_is_rejected(
    tmp_path: Path, declared: dict[str, str]
) -> None:
    paths = _workspace(tmp_path, "task-gpu")

    with pytest.raises(ValidationError, match="artifactsDir"):
        UnrestrictedContainerRequest.model_validate(
            _container_request_payload(
                paths, gpu={"count": "all"}, declaredOutputs=declared
            )
        )


@pytest.mark.parametrize(
    ("stderr", "reason"),
    [
        (
            (
                'docker: Error response from daemon: could not select device '
                'driver "" with capabilities: [[gpu]].'
            ),
            "gpu_device_request_rejected",
        ),
        (
            (
                "docker: Error response from daemon: failed to create task for "
                "container: nvidia-container-cli: initialization error: load "
                "library failed."
            ),
            "nvidia_runtime_unavailable",
        ),
        (
            "docker: Error response from daemon: unknown or invalid runtime name: nvidia.",
            "nvidia_runtime_unavailable",
        ),
        (
            # The vendor stack reports a device failure through its own CLI, so
            # the specific device signature decides the reason, not the generic
            # ``nvidia-container-cli`` prefix that accompanies it.
            (
                "nvidia-container-cli: device error: Failed to initialize NVML: "
                "no devices were found."
            ),
            "gpu_device_unavailable",
        ),
        (
            "docker: Error response from daemon: detected 0 devices for the request.",
            "gpu_device_unavailable",
        ),
        (
            "unknown flag: --gpus\nSee 'docker run --help'.",
            "device_request_unsupported",
        ),
    ],
)
def test_docker_rejection_of_the_device_request_is_classified(
    stderr: str, reason: str
) -> None:
    failure = classify_gpu_launch_failure(
        gpu=WorkloadGpuRequest(count="all"), exit_code=125, stderr=stderr
    )

    assert failure is not None
    assert failure.failure_class == GPU_DEVICE_REQUEST_REJECTED
    assert failure.reason == reason
    assert failure.exit_code == 125


@pytest.mark.parametrize(
    "stderr",
    [
        (
            "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
            "Is the docker daemon running?"
        ),
        "docker: Error response from daemon: pull access denied for private/image.",
        (
            "docker: Error response from daemon: invalid mount config: bind source "
            "path does not exist."
        ),
        "workload exited with status 1",
        # A container that started and echoed GPU-shaped text is a process exit.
        "usage: probe --gpus <count>\nerror: missing operand",
        "no such device: /dev/fuse",
        "",
    ],
)
def test_non_gpu_launch_failures_are_not_classified_as_gpu_rejections(
    stderr: str,
) -> None:
    assert (
        classify_gpu_launch_failure(
            gpu=WorkloadGpuRequest(count="all"), exit_code=125, stderr=stderr
        )
        is None
    )


@pytest.mark.parametrize("exit_code", [1, 2, 3, 126, 127, 137, None])
def test_device_refusal_requires_dockers_own_launch_failure_status(
    exit_code: int | None,
) -> None:
    assert (
        classify_gpu_launch_failure(
            gpu=WorkloadGpuRequest(count="all"),
            exit_code=exit_code,
            stderr='could not select device driver "" with capabilities: [[gpu]]',
        )
        is None
    )


def test_cpu_only_runs_never_produce_a_gpu_failure_classification() -> None:
    assert (
        classify_gpu_launch_failure(
            gpu=None,
            exit_code=125,
            stderr='could not select device driver "" with capabilities: [[gpu]]',
        )
        is None
    )


# ---------------------------------------------------------------------------
# Qualification record
# ---------------------------------------------------------------------------


def test_qualification_record_captures_generic_evidence(tmp_path: Path) -> None:
    from moonmind.schemas.workload_models import WorkloadResult

    paths = _workspace(tmp_path, "task-gpu")
    report = paths["artifacts"] / "gpu" / "report.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text('{"devices": 1}', encoding="utf-8")
    stdout_log = paths["artifacts"] / "runtime" / "stdout.log"
    stdout_log.parent.mkdir(parents=True, exist_ok=True)
    stdout_log.write_text("probe ok\n", encoding="utf-8")
    request = UnrestrictedContainerRequest.model_validate(
        _container_request_payload(paths, gpu={"count": 2})
    )
    result = WorkloadResult.model_validate(
        {
            **_foreign_result(request).model_dump(mode="json", by_alias=True),
            "outputRefs": {
                "output.primary": str(report),
                "runtime.stdout": str(stdout_log),
            },
        }
    )

    record = build_gpu_qualification_record(
        request=request,
        result=result,
        recorded_at=datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
        image_digest="sha256:" + "a" * 64,
        env={"MOONMIND_BUILD_SHA": "abc1234"},
    )

    payload = record.model_dump(mode="json", by_alias=True)
    assert payload["recordVersion"] == "v1"
    assert payload["moonmindRevision"] == "abc1234"
    assert payload["requestSchemaVersion"] == GPU_CONTAINER_REQUEST_SCHEMA_VERSION
    assert payload["imageRef"] == QUALIFICATION_IMAGE
    assert payload["imageDigest"] == "sha256:" + "a" * 64
    # The published record keeps null optional fields, so an omitted
    # capability request is recorded as explicitly absent.
    assert payload["gpuRequest"] == {
        "vendor": "nvidia",
        "count": 2,
        "capabilities": None,
    }
    assert payload["deviceRequestArgs"] == ["--gpus", "2"]
    assert payload["status"] == "succeeded"
    assert payload["exitCode"] == 0
    assert payload["gpuLaunchFailure"] is None
    assert payload["declaredOutputChecksums"]["output.primary"].startswith("sha256:")
    assert payload["startedAt"] and payload["completedAt"] and payload["recordedAt"]
    # Only declared outputs are checksummed; runtime log classes are not.
    assert set(payload["declaredOutputChecksums"]) == {"output.primary"}


def test_qualification_record_requires_a_gpu_request(tmp_path: Path) -> None:
    paths = _workspace(tmp_path, "task-gpu")
    request = UnrestrictedContainerRequest.model_validate(
        _container_request_payload(paths)
    )
    from moonmind.schemas.workload_models import WorkloadResult

    with pytest.raises(ValueError, match="GPU resource request"):
        build_gpu_qualification_record(
            request=request,
            result=WorkloadResult(
                requestId="mm-workload-task-gpu-gpu-step-1",
                profileId="container.run_container",
                status="succeeded",
            ),
            recorded_at=datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
        )


def _executed_workload_metadata(
    request: UnrestrictedContainerRequest,
    *,
    device_request_args: list[str] | None = None,
    image_ref: str | None = None,
    container_name: str | None = None,
    gpu_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return the generic executed-workload evidence any trusted host reports."""

    gpu = request.resources.gpu
    assert gpu is not None
    return {
        "workload": {
            "containerName": container_name or request.container_name,
            "imageRef": image_ref or request.image,
            "gpu": {
                "request": (
                    gpu_request
                    if gpu_request is not None
                    else gpu.model_dump(
                        mode="json", by_alias=True, exclude_none=True
                    )
                ),
                "deviceRequestArgs": (
                    device_request_args
                    if device_request_args is not None
                    else list(gpu_device_request_args(gpu))
                ),
                "launchFailure": None,
            },
        }
    }


def _foreign_result(
    request: UnrestrictedContainerRequest,
    **metadata_kwargs: Any,
) -> Any:
    """Return a result produced by some other trusted host, not this launcher."""

    from moonmind.schemas.workload_models import WorkloadResult

    return WorkloadResult(
        requestId=request.container_name,
        profileId="container.run_container",
        status="succeeded",
        exitCode=0,
        startedAt=datetime(2026, 8, 26, 11, 59, tzinfo=UTC),
        completedAt=datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
        durationSeconds=60.0,
        metadata=_executed_workload_metadata(request, **metadata_kwargs),
    )


def test_qualification_record_is_host_independent(tmp_path: Path) -> None:
    """The record depends only on the generic request and result contracts.

    Nothing in it names the launcher, the Activity, or the dispatch path, so the
    same qualification can be rerun against a future canonical container host
    that reports the same generic executed-workload evidence.
    """

    paths = _workspace(tmp_path, "task-gpu")
    request = UnrestrictedContainerRequest.model_validate(
        _container_request_payload(paths, gpu={"count": "all"})
    )

    record = build_gpu_qualification_record(
        request=request,
        result=_foreign_result(request),
        recorded_at=datetime(2026, 8, 26, 12, 1, tzinfo=UTC),
        env={"MOONMIND_BUILD_SHA": "abc1234"},
    )

    payload = record.model_dump(mode="json", by_alias=True)
    assert payload["deviceRequestArgs"] == ["--gpus", "all"]
    assert payload["status"] == "succeeded"
    assert payload["gpuLaunchFailure"] is None
    serialized = json.dumps(payload).lower()
    for host_detail in ("launcher", "activity", "dockerhost", "workflow"):
        assert host_detail not in serialized


def test_qualification_record_requires_realized_device_request_evidence(
    tmp_path: Path,
) -> None:
    """A host that reported no device request cannot be recorded as realizing one."""

    from moonmind.schemas.workload_models import WorkloadResult

    paths = _workspace(tmp_path, "task-gpu")
    request = UnrestrictedContainerRequest.model_validate(
        _container_request_payload(paths, gpu={"count": "all"})
    )

    for metadata in (
        {},
        {"workload": {"containerName": request.container_name, "imageRef": request.image}},
        {
            "workload": {
                "containerName": request.container_name,
                "imageRef": request.image,
                "gpu": None,
            }
        },
    ):
        with pytest.raises(ValueError, match="evidence"):
            build_gpu_qualification_record(
                request=request,
                result=WorkloadResult(
                    requestId=request.container_name,
                    profileId="container.run_container",
                    status="succeeded",
                    exitCode=0,
                    metadata=metadata,
                ),
                recorded_at=datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
                env={"MOONMIND_BUILD_SHA": "abc1234"},
            )


def test_qualification_record_rejects_a_substrate_that_omitted_the_device_request(
    tmp_path: Path,
) -> None:
    paths = _workspace(tmp_path, "task-gpu")
    request = UnrestrictedContainerRequest.model_validate(
        _container_request_payload(paths, gpu={"count": "all"})
    )

    for realized in ([], ["--device", "/dev/nvidia0"]):
        with pytest.raises(ValueError, match="realized device request"):
            build_gpu_qualification_record(
                request=request,
                result=_foreign_result(request, device_request_args=realized),
                recorded_at=datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
                env={"MOONMIND_BUILD_SHA": "abc1234"},
            )


def test_qualification_record_binds_the_result_to_the_requested_container(
    tmp_path: Path,
) -> None:
    """A result from a concurrent or retried run cannot be recorded as this one."""

    paths = _workspace(tmp_path, "task-gpu")
    request = UnrestrictedContainerRequest.model_validate(
        _container_request_payload(paths, gpu={"count": "all"})
    )
    other = UnrestrictedContainerRequest.model_validate(
        _container_request_payload(paths, agent_run_id="task-gpu-other", gpu={"count": 2})
    )

    with pytest.raises(ValueError, match="different container"):
        build_gpu_qualification_record(
            request=request,
            result=_foreign_result(other),
            recorded_at=datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            env={"MOONMIND_BUILD_SHA": "abc1234"},
        )

    with pytest.raises(ValueError, match="different container"):
        build_gpu_qualification_record(
            request=request,
            result=_foreign_result(request, container_name=other.container_name),
            recorded_at=datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            env={"MOONMIND_BUILD_SHA": "abc1234"},
        )

    with pytest.raises(ValueError, match="different image"):
        build_gpu_qualification_record(
            request=request,
            result=_foreign_result(request, image_ref="docker.io/library/other:2.0.0"),
            recorded_at=datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            env={"MOONMIND_BUILD_SHA": "abc1234"},
        )

    with pytest.raises(ValueError, match="different GPU request"):
        build_gpu_qualification_record(
            request=request,
            result=_foreign_result(
                request,
                gpu_request={"vendor": "nvidia", "count": 2},
                device_request_args=["--gpus", "2"],
            ),
            recorded_at=datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            env={"MOONMIND_BUILD_SHA": "abc1234"},
        )


def test_qualification_record_requires_an_immutable_moonmind_revision(
    tmp_path: Path,
) -> None:
    paths = _workspace(tmp_path, "task-gpu")
    request = UnrestrictedContainerRequest.model_validate(
        _container_request_payload(paths, gpu={"count": "all"})
    )

    with pytest.raises(ValueError, match="immutable MoonMind revision"):
        build_gpu_qualification_record(
            request=request,
            result=_foreign_result(request),
            recorded_at=datetime(2026, 8, 26, 12, 0, tzinfo=UTC),
            env={},
        )


def test_moonmind_revision_prefers_build_sha_then_image_digest() -> None:
    assert moonmind_revision({"MOONMIND_BUILD_SHA": "sha-1"}) == "sha-1"
    assert moonmind_revision({"MOONMIND_IMAGE_DIGEST": "sha256:beef"}) == "sha256:beef"
    assert moonmind_revision({"MOONMIND_BUILD_SHA": "  "}) is None
    assert moonmind_revision({}) is None


def test_image_digest_is_selected_by_repository_not_by_position() -> None:
    digest = "sha256:" + "b" * 64
    alias_digest = "sha256:" + "c" * 64
    inspected = json.dumps(
        [f"other/alias@{alias_digest}", f"{QUALIFICATION_IMAGE.split(':')[0]}@{digest}"]
    )

    assert parse_image_digest(inspected, image=QUALIFICATION_IMAGE) == digest
    # An alias repository's digest is never attributed to the requested image.
    assert (
        parse_image_digest(
            json.dumps([f"other/alias@{alias_digest}"]), image=QUALIFICATION_IMAGE
        )
        is None
    )
    assert parse_image_digest("[]", image=QUALIFICATION_IMAGE) is None
    assert parse_image_digest("null", image=QUALIFICATION_IMAGE) is None
    assert parse_image_digest(None, image=QUALIFICATION_IMAGE) is None
    assert parse_image_digest("not json", image=QUALIFICATION_IMAGE) is None
