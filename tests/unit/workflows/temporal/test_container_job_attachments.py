"""Immutable Container Job inputs and job-owned outputs (MoonLadderStudios/MoonMind#5036)."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

from moonmind.config.container_backend_settings import (
    resolve_container_backend_settings,
)
from moonmind.schemas.container_job_models import (
    AuxiliaryOutcome,
    ContainerJobActivityRequest,
    ContainerJobBackendError,
    ContainerJobFailureClass,
    ContainerJobSpec,
    ContainerJobSubmitRequest,
)
from moonmind.workflows.temporal import container_job_attachments as attachments
from moonmind.workflows.temporal.container_job_backend import DockerContainerJobBackend

JOB_ID = "container-job:0123456789abcdef0123456789abcdef"
SIBLING_ID = "container-job:fedcba9876543210fedcba9876543210"
SOURCE = {"name": "source", "workspacePath": "."}


def _spec(**overrides) -> dict:
    spec = {
        "image": "python:3.13",
        "workspaceRef": {"kind": "sandbox", "workspaceId": "run-1"},
        "command": ["scan"],
        "resources": {"cpuMillis": 1000, "memoryMiB": 512},
        "timeoutSeconds": 60,
        "inputAttachments": [SOURCE],
        "outputs": [{"name": "report", "relativePath": "reports/report.json"}],
    }
    spec.update(overrides)
    return spec


def _request(tmp_path, job_id=JOB_ID, **overrides) -> ContainerJobActivityRequest:
    workspace = tmp_path / "temporal_sandbox" / "run-1" / "repo"
    workspace.mkdir(parents=True, exist_ok=True)
    return ContainerJobActivityRequest.model_validate(
        {
            "jobId": job_id,
            "ownershipToken": f"{job_id}:v1",
            "request": {
                "idempotencyKey": "issue-5036",
                "source": {"source": "workflow", "workflowId": "mm:5036"},
                "spec": _spec(**overrides),
            },
            "resolvedWorkspaceRef": str(workspace),
            "resolvedImageRef": "sha256:" + "a" * 64,
        }
    )


def _runner(commands, *, container_present=False):
    async def runner(args):
        args = tuple(args)
        commands.append(args)
        if args[:3] == ("inspect", "--format", "{{json .Config.Labels}}"):
            if container_present:
                return (
                    0,
                    b'{"moonmind.ownership":"' + f"{JOB_ID}:v1".encode() + b'"}',
                    b"",
                )
            return 1, b"", b"no such container"
        if args[0] == "logs":
            return 0, b"done\n", b""
        return 0, b"", b""

    return runner


class _Publisher:
    def __init__(self, *, fail_on: str | None = None) -> None:
        self.calls: list[str] = []
        self.payloads: dict[str, bytes] = {}
        self.fail_on = fail_on

    async def __call__(self, request, name, payload):
        if self.fail_on is not None and self.fail_on in name:
            raise RuntimeError("artifact store unavailable")
        self.calls.append(name)
        ref = f"art_{len(self.calls):04d}"
        self.payloads[ref] = payload
        return ref


def _backend(tmp_path, commands, **kwargs) -> DockerContainerJobBackend:
    kwargs.setdefault("command_runner", _runner(commands))
    return DockerContainerJobBackend(workspace_root=tmp_path, **kwargs)


def _mounts(commands) -> list[str]:
    create = next(c for c in commands if c[0] == "create")
    return [create[i + 1] for i, item in enumerate(create) if item == "--mount"]


def _workspace(request) -> Path:
    return Path(request.resolved_workspace_ref)


# ------------------------------------------------------------------ contract


@pytest.mark.parametrize(
    "attachment",
    [
        {"name": "source"},
        {"name": "source", "workspacePath": ".", "artifactRef": "art_1"},
        {"name": "source", "workspacePath": "/etc"},
        {"name": "source", "workspacePath": "src/../.."},
        {"name": "source", "workspacePath": "./src"},
        {"name": "../source", "workspacePath": "."},
        {"name": "image", "workspacePath": ".", "fileName": "image.tar"},
        {"name": "image", "artifactRef": "/var/lib/docker/image.tar"},
        {"name": "source", "workspacePath": ".", "hostPath": "/srv/repo"},
        {"name": "source", "workspacePath": ".", "volume": "agent_workspaces"},
        {"name": "source", "workspacePath": ".", "dockerHost": "tcp://host"},
    ],
)
def test_attachments_refuse_host_paths_volumes_and_ambiguous_sources(attachment):
    with pytest.raises(ValueError):
        ContainerJobSubmitRequest.model_validate(
            {
                "idempotencyKey": "k",
                "source": {"source": "http"},
                "spec": _spec(inputAttachments=[attachment]),
            }
        )


def test_attachment_names_are_unique_and_caches_stay_outside_attachments():
    with pytest.raises(ValueError, match="unique"):
        ContainerJobSpec.model_validate(_spec(inputAttachments=[SOURCE, SOURCE]))
    for target in ("/outputs", "/inputs/source", "/tmp/cache"):
        with pytest.raises(ValueError, match="overlay"):
            ContainerJobSpec.model_validate(
                _spec(caches=[{"cacheRef": "pip", "target": target}])
            )


def test_workspace_only_jobs_keep_their_serialized_shape():
    spec = _spec()
    spec.pop("inputAttachments")
    validated = ContainerJobSpec.model_validate(spec)
    dumped = validated.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert "inputAttachments" not in dumped
    assert ContainerJobSpec.model_validate(dumped) == validated


# ------------------------------------------------------------- input capture


@pytest.mark.asyncio
@pytest.mark.parametrize("volume", [None, "agent_workspaces"])
async def test_launch_mounts_captured_input_read_only_and_owned_output(
    tmp_path, volume
):
    commands: list[tuple[str, ...]] = []
    request = _request(tmp_path)
    (_workspace(request) / "app.py").write_text("print('hi')\n")
    backend = _backend(tmp_path, commands, workspace_volume_name=volume)

    await backend.create_container(request)

    mounts = _mounts(commands)
    assert not any(
        "dst=/workspace" in m for m in mounts
    ), "live source is never mounted"
    source = next(m for m in mounts if "dst=/inputs/source" in m)
    output = next(m for m in mounts if "dst=/outputs" in m)
    scratch = next(m for m in mounts if "dst=/tmp" in m)
    assert source.endswith(",readonly")
    assert not output.endswith(",readonly") and not scratch.endswith(",readonly")
    if volume:
        assert source == (
            "type=volume,src=agent_workspaces,dst=/inputs/source,"
            "volume-subpath=.container-job-attachments/"
            "0123456789abcdef0123456789abcdef/inputs/source,readonly"
        )
        assert all(str(tmp_path) not in m for m in mounts)
    storage = attachments.storage_for(tmp_path, JOB_ID)
    assert (storage.inputs / "source" / "app.py").read_text() == "print('hi')\n"
    # Writable locations are siblings of the input, never inside it.
    assert not storage.outputs.is_relative_to(storage.inputs)


@pytest.mark.asyncio
async def test_upstream_edits_and_retries_never_change_the_captured_input(tmp_path):
    commands: list[tuple[str, ...]] = []
    request = _request(tmp_path)
    source = _workspace(request) / "app.py"
    source.write_text("v1")
    backend = _backend(tmp_path, commands)
    storage = attachments.storage_for(tmp_path, JOB_ID)

    await backend.create_container(request)
    identity = attachments.load_manifest(storage)["inputs"]["source"]["identity"]
    source.write_text("v2 concurrent edit")
    (_workspace(request) / "new.py").write_text("added later")
    # A retried launch after a lost acknowledgment reuses the admitted capture.
    await backend.create_container(request)

    captured = storage.inputs / "source"
    assert (captured / "app.py").read_text() == "v1"
    assert not (captured / "new.py").exists()
    assert (
        attachments.load_manifest(storage)["inputs"]["source"]["identity"] == identity
    )
    expected = json.dumps(
        [["app.py", hashlib.sha256(b"v1").hexdigest()]], separators=(",", ":")
    )
    assert identity == "sha256:" + hashlib.sha256(expected.encode()).hexdigest()


@pytest.mark.asyncio
async def test_interrupted_capture_is_captured_afresh(tmp_path):
    commands: list[tuple[str, ...]] = []
    request = _request(tmp_path)
    (_workspace(request) / "app.py").write_text("current")
    storage = attachments.storage_for(tmp_path, JOB_ID)
    attachments.claim(storage, request.ownership_token)
    (storage.staging / "source").mkdir(parents=True)
    (storage.staging / "source" / "partial.py").write_text("half")

    await _backend(tmp_path, commands).create_container(request)

    captured = storage.inputs / "source"
    assert sorted(p.name for p in captured.iterdir()) == ["app.py"]
    assert not storage.staging.exists()


@pytest.mark.asyncio
async def test_capture_omits_links_and_records_git_coverage(tmp_path):
    commands: list[tuple[str, ...]] = []
    request = _request(
        tmp_path,
        inputAttachments=[
            {"name": "source", "workspacePath": "."},
            {"name": "tree", "workspacePath": ".", "includeGit": False},
        ],
    )
    workspace = _workspace(request)
    secret = tmp_path / "host-secret"
    secret.write_text("host only")
    (workspace / "escape").symlink_to(secret)
    (workspace / "escape-dir").symlink_to(tmp_path)
    os.mkfifo(workspace / "pipe")
    (workspace / ".git").mkdir()
    (workspace / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (workspace / ".git" / "shallow").write_text("abc\n")
    (workspace / "app.py").write_text("ok")

    await _backend(tmp_path, commands).create_container(request)

    storage = attachments.storage_for(tmp_path, JOB_ID)
    manifest = attachments.load_manifest(storage)["inputs"]
    source = storage.inputs / "source"
    assert sorted(p.name for p in source.iterdir()) == [".git", "app.py"]
    assert manifest["source"]["coverage"]["git"] == "directory"
    assert manifest["source"]["coverage"]["shallow"] is True
    assert manifest["source"]["coverage"]["symlinksOmitted"] == 2
    assert manifest["source"]["coverage"]["specialFilesOmitted"] == 1
    assert "shallow_git_history" in manifest["source"]["coverage"]["limitations"]
    assert not (storage.inputs / "tree" / ".git").exists()
    assert manifest["tree"]["coverage"]["limitations"] == [
        "git_history_excluded",
        "special_files_omitted",
        "symlinks_omitted",
    ]


@pytest.mark.asyncio
async def test_capture_beyond_its_bound_fails_closed(tmp_path):
    commands: list[tuple[str, ...]] = []
    request = _request(tmp_path, inputAttachments=[{**SOURCE, "maxFiles": 1}])
    (_workspace(request) / "a").write_text("a")
    (_workspace(request) / "b").write_text("b")

    with pytest.raises(ContainerJobBackendError) as raised:
        await _backend(tmp_path, commands).create_container(request)

    assert raised.value.failure_class is ContainerJobFailureClass.WORKSPACE
    assert "admitted bound" in str(raised.value)
    assert not any(c[0] == "create" for c in commands)


@pytest.mark.skipif(
    not Path("/proc/self/fd").is_dir(), reason="needs per-process descriptor listing"
)
def test_failed_capture_releases_every_descriptor(tmp_path):
    workspace = tmp_path / "repo"
    (workspace / "pkg").mkdir(parents=True)
    (workspace / "pkg" / "a.txt").write_text("a")
    destination = tmp_path / "captured"
    destination.mkdir()  # an unusable destination fails after the source opens
    before = len(os.listdir("/proc/self/fd"))

    with pytest.raises(FileExistsError):
        attachments.capture_directory(
            workspace,
            ".",
            destination,
            include_git=False,
            max_files=10,
            max_bytes=1024,
        )

    assert len(os.listdir("/proc/self/fd")) == before


@pytest.fixture
def entry_dir(tmp_path):
    """A classified ``a.txt`` and the parent descriptor capture opens it through."""

    (tmp_path / "a.txt").write_text("classified")
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    yield fd, os.stat(tmp_path / "a.txt", follow_symlinks=False)
    os.close(fd)


def _track_descriptors(monkeypatch) -> tuple[list[int], list[int]]:
    """Record each descriptor ``_open_checked`` acquires and every close."""

    acquired: list[int] = []
    closed: list[int] = []
    real_open_at, real_close = attachments._open_at, os.close

    def open_at(name, flags, dir_fd):
        fd = real_open_at(name, flags, dir_fd)
        acquired.append(fd)
        return fd

    def close(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(attachments, "_open_at", open_at)
    monkeypatch.setattr(attachments.os, "close", close)
    return acquired, closed


@pytest.mark.parametrize("failure", ["fstat", "kind"])
def test_validation_failure_closes_the_acquired_descriptor_once(
    entry_dir, monkeypatch, failure
):
    dir_fd, expected = entry_dir
    acquired, closed = _track_descriptors(monkeypatch)
    injected = OSError(errno.EIO, "injected validation failure")
    real_fstat = os.fstat

    def fstat(fd):
        if fd in acquired:
            raise injected
        return real_fstat(fd)

    def kind(mode):
        raise injected

    if failure == "fstat":
        monkeypatch.setattr(attachments.os, "fstat", fstat)
    with pytest.raises(OSError) as raised:
        fd = attachments._open_checked(
            "a.txt",
            attachments._FILE_FLAGS,
            dir_fd,
            expected,
            kind if failure == "kind" else stat.S_ISREG,
        )
        if fd is not None:
            os.close(fd)  # a regression returned it; release it before failing
    monkeypatch.undo()

    assert raised.value is injected
    assert len(acquired) == 1
    assert closed.count(acquired[0]) == 1
    with pytest.raises(OSError) as released:
        os.fstat(acquired[0])
    assert released.value.errno == errno.EBADF


@pytest.mark.parametrize("mismatch", ["replaced", "wrong_kind"])
def test_mismatched_entry_is_closed_once_and_not_transferred(
    entry_dir, tmp_path, monkeypatch, mismatch
):
    dir_fd, expected = entry_dir
    if mismatch == "replaced":
        (tmp_path / "b.txt").write_text("replacement")
        os.replace(tmp_path / "b.txt", tmp_path / "a.txt")
    acquired, closed = _track_descriptors(monkeypatch)

    fd = attachments._open_checked(
        "a.txt",
        attachments._FILE_FLAGS,
        dir_fd,
        expected,
        stat.S_ISDIR if mismatch == "wrong_kind" else stat.S_ISREG,
    )
    if fd is not None:
        os.close(fd)  # a regression returned it; release it before failing

    assert fd is None
    assert len(acquired) == 1
    assert closed.count(acquired[0]) == 1


def test_validated_entry_is_transferred_open(entry_dir, monkeypatch):
    dir_fd, expected = entry_dir
    acquired, closed = _track_descriptors(monkeypatch)

    fd = attachments._open_checked(
        "a.txt", attachments._FILE_FLAGS, dir_fd, expected, stat.S_ISREG
    )

    assert fd is not None
    try:
        assert acquired == [fd]
        assert fd not in closed
        opened = os.fstat(fd)
        assert (opened.st_dev, opened.st_ino) == (expected.st_dev, expected.st_ino)
    finally:
        os.close(fd)


@pytest.mark.asyncio
async def test_input_cannot_escape_the_admitted_workspace(tmp_path):
    commands: list[tuple[str, ...]] = []
    request = _request(
        tmp_path, inputAttachments=[{"name": "other", "workspacePath": "link"}]
    )
    (tmp_path / "other-run").mkdir()
    (_workspace(request) / "link").symlink_to(tmp_path / "other-run")

    with pytest.raises(ContainerJobBackendError, match="escapes"):
        await _backend(tmp_path, commands).create_container(request)


def _swap_before_open(monkeypatch, name: str, swap) -> None:
    """Replace ``name`` right after capture classified it, before it is opened."""

    real_open_at = attachments._open_at
    swapped = []

    def open_at(entry, flags, dir_fd):
        if entry == name and not swapped:
            swapped.append(entry)
            swap()
        return real_open_at(entry, flags, dir_fd)

    monkeypatch.setattr(attachments, "_open_at", open_at)


def _stored_bytes(root: Path) -> bytes:
    return b"".join(
        path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["config.txt", "pkg"])
async def test_entries_swapped_for_links_during_capture_never_copy_host_bytes(
    tmp_path, monkeypatch, entry
):
    commands: list[tuple[str, ...]] = []
    request = _request(tmp_path)
    workspace = _workspace(request)
    outside = tmp_path / "host"
    outside.mkdir()
    (outside / "config.txt").write_text("host only")
    (outside / "mod.py").write_text("host only")
    (workspace / "app.py").write_text("ok")
    (workspace / "config.txt").write_text("workspace config")
    (workspace / "pkg").mkdir()
    (workspace / "pkg" / "mod.py").write_text("workspace module")
    target = outside / "config.txt" if entry == "config.txt" else outside

    def swap():
        os.rename(workspace / entry, tmp_path / f"moved-{entry}")
        (workspace / entry).symlink_to(target)

    _swap_before_open(monkeypatch, entry, swap)

    await _backend(tmp_path, commands).create_container(request)

    storage = attachments.storage_for(tmp_path, JOB_ID)
    coverage = attachments.load_manifest(storage)["inputs"]["source"]["coverage"]
    assert b"host only" not in _stored_bytes(storage.root)
    captured = {p.name for p in (storage.inputs / "source").iterdir()}
    assert captured == {"app.py", "config.txt", "pkg"} - {entry}
    assert coverage["filesChangedDuringCapture"] == 1
    assert "files_changed_during_capture" in coverage["limitations"]


@pytest.mark.asyncio
async def test_entries_removed_during_capture_are_counted_not_fatal(
    tmp_path, monkeypatch
):
    commands: list[tuple[str, ...]] = []
    request = _request(tmp_path)
    workspace = _workspace(request)
    (workspace / "app.py").write_text("ok")
    (workspace / "deleted.py").write_text("gone")
    real_scandir = os.scandir

    class _Listing:
        def __init__(self, fd):
            self._scan = real_scandir(fd)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._scan.close()

        def __iter__(self):
            for entry in self._scan:
                if entry.name == "deleted.py":
                    os.unlink(workspace / "deleted.py")
                yield entry

    monkeypatch.setattr(attachments.os, "scandir", _Listing)

    await _backend(tmp_path, commands).create_container(request)

    storage = attachments.storage_for(tmp_path, JOB_ID)
    coverage = attachments.load_manifest(storage)["inputs"]["source"]["coverage"]
    assert [p.name for p in (storage.inputs / "source").iterdir()] == ["app.py"]
    assert coverage["filesChangedDuringCapture"] == 1


@pytest.mark.asyncio
async def test_workspace_path_swapped_for_a_link_fails_closed(tmp_path, monkeypatch):
    commands: list[tuple[str, ...]] = []
    request = _request(
        tmp_path, inputAttachments=[{"name": "source", "workspacePath": "src/app"}]
    )
    workspace = _workspace(request)
    (workspace / "src" / "app").mkdir(parents=True)
    (tmp_path / "other-run").mkdir()
    (tmp_path / "other-run" / "secret").write_text("host only")

    def swap():
        os.rename(workspace / "src", tmp_path / "moved-src")
        (workspace / "src").symlink_to(tmp_path / "other-run")

    _swap_before_open(monkeypatch, "src", swap)

    with pytest.raises(ContainerJobBackendError, match="escapes"):
        await _backend(tmp_path, commands).create_container(request)

    storage = attachments.storage_for(tmp_path, JOB_ID)
    assert b"host only" not in _stored_bytes(storage.root)
    assert not any(c[0] == "create" for c in commands)


@pytest.mark.asyncio
async def test_another_jobs_storage_is_never_reused(tmp_path):
    commands: list[tuple[str, ...]] = []
    request = _request(tmp_path)
    storage = attachments.storage_for(tmp_path, JOB_ID)
    attachments.claim(storage, "another-token")

    with pytest.raises(ContainerJobBackendError, match="another job"):
        await _backend(tmp_path, commands).create_container(request)


@pytest.mark.asyncio
async def test_artifact_inputs_use_owner_authority(tmp_path):
    commands: list[tuple[str, ...]] = []
    reads: list[tuple[str, str]] = []

    async def reader(request, artifact_ref):
        reads.append((request.owner.principal_id, artifact_ref))
        return b"image-archive"

    request = _request(
        tmp_path,
        inputAttachments=[
            {"name": "image", "artifactRef": "art_01IMAGE", "fileName": "image.tar"}
        ],
    )
    await _backend(tmp_path, commands, artifact_reader=reader).create_container(request)

    storage = attachments.storage_for(tmp_path, JOB_ID)
    assert (storage.inputs / "image" / "image.tar").read_bytes() == b"image-archive"
    assert reads == [("container_job", "art_01IMAGE")]
    assert attachments.load_manifest(storage)["inputs"]["image"]["artifactRef"] == (
        "art_01IMAGE"
    )

    async def denied(request, artifact_ref):
        raise PermissionError("not readable")

    other = _request(
        tmp_path,
        job_id=SIBLING_ID,
        inputAttachments=[{"name": "image", "artifactRef": "art_01IMAGE"}],
    )
    with pytest.raises(ContainerJobBackendError) as raised:
        await _backend(tmp_path, commands, artifact_reader=denied).create_container(
            other
        )
    assert raised.value.failure_class is ContainerJobFailureClass.AUTHORIZATION


@pytest.mark.asyncio
async def test_attachment_storage_is_never_a_workspace(tmp_path):
    commands: list[tuple[str, ...]] = []
    await _backend(tmp_path, commands).create_container(_request(tmp_path))
    request = _request(
        tmp_path,
        workspaceRef={
            "kind": "external_state",
            "artifactRef": ".container-job-attachments",
        },
    )

    with pytest.raises(RuntimeError, match="unavailable"):
        await _backend(tmp_path, commands).resolve_workspace(request)


# --------------------------------------------------------- output collection


async def _launched(tmp_path, commands, **overrides):
    request = _request(tmp_path, **overrides)
    (_workspace(request) / "app.py").write_text("source")
    backend = _backend(tmp_path, commands)
    await backend.create_container(request)
    request.container_ref = DockerContainerJobBackend._name(request)
    request.terminal_state = "succeeded"
    return request, attachments.storage_for(tmp_path, JOB_ID)


@pytest.mark.asyncio
async def test_outputs_are_collected_from_the_owned_root_with_matching_hashes(
    tmp_path,
):
    commands: list[tuple[str, ...]] = []
    request, storage = await _launched(tmp_path, commands)
    (storage.outputs / "reports").mkdir()
    (storage.outputs / "reports" / "report.json").write_text('{"findings":[]}')
    # A same-named file in the live workspace is not the job's output.
    (_workspace(request) / "reports").mkdir()
    (_workspace(request) / "reports" / "report.json").write_text("forged")
    publisher = _Publisher()
    backend = _backend(tmp_path, commands, evidence_publisher=publisher)

    result = await backend.publish_evidence(request)

    page = json.loads(publisher.payloads[result.artifacts_ref])
    report = page["artifacts"][0]
    assert report["collectionStatus"] == "collected"
    published = publisher.payloads[report["artifactRef"]]
    assert published == b'{"findings":[]}'
    assert report["sha256"] == hashlib.sha256(published).hexdigest()
    diagnostics = json.loads(publisher.payloads[result.diagnostics_ref])
    captured = diagnostics["inputAttachments"]["source"]
    assert captured["identity"].startswith("sha256:") and captured["files"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prepare", "status", "detail"),
    [
        (lambda s: None, "missing", "not produced"),
        (
            lambda s: (
                (s.outputs / "reports").mkdir(),
                (s.outputs / "reports" / "report.json").symlink_to(
                    "../../inputs/source/app.py"
                ),
            ),
            "rejected",
            "escapes",
        ),
        (
            lambda s: (
                (s.outputs / "reports").mkdir(),
                os.mkfifo(s.outputs / "reports" / "report.json"),
            ),
            "rejected",
            "unsupported file type",
        ),
        (
            lambda s: (
                (s.outputs / "reports").mkdir(),
                (s.outputs / "reports" / "report.json").write_bytes(b"x" * 4096),
            ),
            "rejected",
            "ceiling",
        ),
    ],
)
async def test_owned_output_edge_cases_report_truthful_status(
    tmp_path, prepare, status, detail
):
    commands: list[tuple[str, ...]] = []
    request, storage = await _launched(tmp_path, commands)
    prepare(storage)
    publisher = _Publisher()
    backend = _backend(
        tmp_path,
        commands,
        evidence_publisher=publisher,
        settings=resolve_container_backend_settings(
            {"MOONMIND_CONTAINER_BACKEND_MAX_OUTPUT_TOTAL_BYTES": "1024"}
        ),
    )

    result = await backend.publish_evidence(request)

    report = json.loads(publisher.payloads[result.artifacts_ref])["artifacts"][0]
    assert report["collectionStatus"] == status
    assert detail in report["detail"]
    assert "artifactRef" not in report
    # Undeclared and input bytes are never published.
    assert b"source" not in b"".join(
        v for k, v in publisher.payloads.items() if k != result.diagnostics_ref
    )


@pytest.mark.asyncio
async def test_partial_publication_retry_reuses_confirmed_artifacts(tmp_path):
    commands: list[tuple[str, ...]] = []
    request, storage = await _launched(
        tmp_path,
        commands,
        outputs=[
            {"name": "report", "relativePath": "report.json"},
            {"name": "sbom", "relativePath": "sbom.json"},
        ],
    )
    (storage.outputs / "report.json").write_text("report")
    (storage.outputs / "sbom.json").write_text("sbom")
    failing = _Publisher(fail_on="output-sbom")

    with pytest.raises(RuntimeError, match="unavailable"):
        await _backend(tmp_path, commands, evidence_publisher=failing).publish_evidence(
            request
        )
    confirmed = list(failing.calls)
    assert f"{JOB_ID}-output-report.json" in confirmed

    retry = _Publisher()
    retry.calls = list(confirmed)  # continue numbering like one store
    result = await _backend(
        tmp_path, commands, evidence_publisher=retry
    ).publish_evidence(request)

    new = retry.calls[len(confirmed) :]
    assert f"{JOB_ID}-output-report.json" not in new
    assert f"{JOB_ID}-output-sbom.json" in new
    page = json.loads(retry.payloads[result.artifacts_ref])
    assert [a["collectionStatus"] for a in page["artifacts"]] == ["collected"] * 2


# -------------------------------------------------------------------- cleanup


@pytest.mark.asyncio
async def test_cleanup_removes_storage_after_publication(tmp_path):
    commands: list[tuple[str, ...]] = []
    request, storage = await _launched(tmp_path, commands)
    sibling = attachments.storage_for(tmp_path, SIBLING_ID)
    attachments.claim(sibling, f"{SIBLING_ID}:v1")
    request.publication = AuxiliaryOutcome(state="succeeded")

    result = await _backend(tmp_path, commands).cleanup(request)

    assert result.cleanup_succeeded is True
    assert not storage.root.exists()
    assert sibling.root.is_dir(), "another job's attachments are never removed"


@pytest.mark.asyncio
async def test_cleanup_retains_unpublished_outputs(tmp_path):
    commands: list[tuple[str, ...]] = []
    request, storage = await _launched(tmp_path, commands)
    (storage.outputs / "report.json").write_text("only copy")
    request.publication = AuxiliaryOutcome(state="failed")

    result = await _backend(tmp_path, commands).cleanup(request)

    assert result.cleanup_succeeded is False
    assert (storage.outputs / "report.json").read_text() == "only copy"
    assert not storage.inputs.exists() and not storage.scratch.exists()


@pytest.mark.asyncio
async def test_cleanup_retains_outputs_that_collection_rejected(tmp_path):
    commands: list[tuple[str, ...]] = []
    request, storage = await _launched(tmp_path, commands)
    (storage.outputs / "reports").mkdir()
    (storage.outputs / "reports" / "report.json").write_bytes(b"x" * 4096)
    publisher = _Publisher()
    backend = _backend(
        tmp_path,
        commands,
        evidence_publisher=publisher,
        settings=resolve_container_backend_settings(
            {"MOONMIND_CONTAINER_BACKEND_MAX_OUTPUT_TOTAL_BYTES": "1024"}
        ),
    )
    result = await backend.publish_evidence(request)
    report = json.loads(publisher.payloads[result.artifacts_ref])["artifacts"][0]
    assert report["collectionStatus"] == "rejected"
    # Publishing the manifest succeeded, but it holds no copy of the report.
    request.publication = AuxiliaryOutcome(state="succeeded")

    cleaned = await backend.cleanup(request)

    assert cleaned.cleanup_succeeded is False
    assert (storage.outputs / "reports" / "report.json").read_bytes() == b"x" * 4096
    assert not storage.inputs.exists() and not storage.scratch.exists()


@pytest.mark.asyncio
async def test_cleanup_keeps_storage_while_the_container_may_use_it(tmp_path):
    commands: list[tuple[str, ...]] = []
    request, storage = await _launched(tmp_path, commands)
    request.publication = AuxiliaryOutcome(state="succeeded")
    backend = _backend(
        tmp_path, commands, command_runner=_runner(commands, container_present=True)
    )

    result = await backend.cleanup(request)

    assert result.cleanup_succeeded is False
    assert (storage.inputs / "source" / "app.py").exists()


@pytest.mark.asyncio
async def test_interrupted_cleanup_completes_on_retry(tmp_path):
    commands: list[tuple[str, ...]] = []
    request, storage = await _launched(tmp_path, commands)
    request.publication = AuxiliaryOutcome(state="succeeded")
    # A previous attempt removed inputs and scratch before it was interrupted.
    attachments.release(
        storage, ownership_token=request.ownership_token, retain_outputs=True
    )

    result = await _backend(tmp_path, commands).cleanup(request)

    assert result.cleanup_succeeded is True
    assert not storage.root.exists()
    # Cleanup of a job that never captured inputs is a no-op success.
    assert (await _backend(tmp_path, commands).cleanup(request)).cleanup_succeeded


@pytest.mark.asyncio
async def test_cleanup_refuses_storage_claimed_by_another_job(tmp_path):
    commands: list[tuple[str, ...]] = []
    request = _request(tmp_path)
    storage = attachments.storage_for(tmp_path, JOB_ID)
    attachments.claim(storage, "another-token")
    request.publication = AuxiliaryOutcome(state="succeeded")

    result = await _backend(tmp_path, commands).cleanup(request)

    assert result.cleanup_succeeded is False
    assert storage.root.is_dir()


@pytest.mark.asyncio
async def test_canceled_job_publishes_partial_outputs_truthfully(tmp_path):
    commands: list[tuple[str, ...]] = []
    request, storage = await _launched(
        tmp_path,
        commands,
        outputs=[
            {"name": "partial", "relativePath": "partial.json"},
            {"name": "final", "relativePath": "final.json"},
        ],
    )
    (storage.outputs / "partial.json").write_text("first findings")
    request.terminal_state = "canceled"
    request.failure_class = "canceled"
    publisher = _Publisher()

    result = await _backend(
        tmp_path, commands, evidence_publisher=publisher
    ).publish_evidence(request)
    request.publication = AuxiliaryOutcome(state="succeeded")
    cleaned = await _backend(tmp_path, commands).cleanup(request)

    page = json.loads(publisher.payloads[result.artifacts_ref])
    status = {a["name"]: a["collectionStatus"] for a in page["artifacts"]}
    assert status == {"partial": "collected", "final": "missing"}
    partial = next(a for a in page["artifacts"] if a["name"] == "partial")
    assert publisher.payloads[partial["artifactRef"]] == b"first findings"
    assert cleaned.cleanup_succeeded is True and not storage.root.exists()


@pytest.mark.asyncio
async def test_job_canceled_before_capture_needs_no_storage(tmp_path):
    commands: list[tuple[str, ...]] = []
    request = _request(tmp_path)
    request.terminal_state = "canceled"
    publisher = _Publisher()

    result = await _backend(
        tmp_path, commands, evidence_publisher=publisher
    ).publish_evidence(request)
    request.publication = AuxiliaryOutcome(state="succeeded")
    cleaned = await _backend(tmp_path, commands).cleanup(request)

    page = json.loads(publisher.payloads[result.artifacts_ref])
    assert page["artifacts"][0]["collectionStatus"] == "missing"
    diagnostics = json.loads(publisher.payloads[result.diagnostics_ref])
    assert diagnostics["inputAttachments"] is None
    assert cleaned.cleanup_succeeded is True
    assert not attachments.storage_for(tmp_path, JOB_ID).root.exists()


@pytest.mark.asyncio
async def test_declared_bounded_scratch_replaces_disk_mount(tmp_path):
    commands = []
    request = _request(tmp_path, disposableScratch={"sizeMiB": 64, "regenerable": True})
    workspace = _workspace(request)
    (workspace / "required.bin").write_bytes(b"only copy")
    await _backend(tmp_path, commands).create_container(request)
    mounts = _mounts(commands)
    assert not any("dst=/tmp" in mount for mount in mounts)
    create = next(command for command in commands if command[0] == "create")
    assert create[create.index("--tmpfs") + 1] == "/tmp:rw,exec,nosuid,nodev,mode=1777,size=64m"
    assert (workspace / "required.bin").read_bytes() == b"only copy"
    assert any("dst=/outputs" in mount for mount in mounts)


@pytest.mark.parametrize("scratch", [
    {"sizeMiB": 0, "regenerable": True},
    {"sizeMiB": 512, "regenerable": True},
    {"sizeMiB": 64, "regenerable": False},
    {"sizeMiB": 64},
    {"sizeMiB": 64, "regenerable": True, "path": "../required.bin"},
])
def test_invalid_disposable_scratch_is_rejected(scratch):
    with pytest.raises(ValueError):
        ContainerJobSpec.model_validate(_spec(disposableScratch=scratch))


def test_disposable_scratch_requires_captured_inputs():
    with pytest.raises(ValueError, match="captured"):
        ContainerJobSpec.model_validate(_spec(inputAttachments=None, disposableScratch={"sizeMiB": 64, "regenerable": True}))


def _workspace_scratch_request(tmp_path, **overrides):
    import subprocess
    from moonmind.workflows.temporal.runtime.workspace_locators import (
        SandboxWorkspaceRecord, SandboxWorkspaceRecordStore,
    )
    request = _request(
        tmp_path, inputAttachments=None,
        disposableScratch={"regenerable": True, "workspacePath": "generated"},
        **overrides,
    )
    workspace = _workspace(request)
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    (workspace / "generated").mkdir(exist_ok=True)
    SandboxWorkspaceRecordStore(tmp_path).ensure(SandboxWorkspaceRecord(
        workspace_id="run-1", workflow_id="mm:5036", step_execution_id="step-1",
        relative_path="repo",
    ))
    return request


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_state", ["succeeded", "failed", "canceled"])
async def test_workspace_disk_scratch_releases_only_owned_data(tmp_path, terminal_state):
    commands = []
    request = _workspace_scratch_request(tmp_path)
    workspace = _workspace(request)
    (workspace / "asset.bin").write_bytes(b"required untracked")
    (workspace / "report.json").write_text("durable")
    backend = _backend(tmp_path, commands)
    await backend.create_container(request)
    assert any(
        "dst=/workspace/generated" in mount
        and ".container-job-attachments/" in mount
        for mount in _mounts(commands)
    )
    storage = attachments.storage_for(tmp_path, JOB_ID)
    (storage.scratch / "intermediate.bin").write_bytes(b"x" * 65536)
    assert attachments.scratch_allocated_bytes(storage) >= 65536
    request.terminal_state = terminal_state
    request.publication = AuxiliaryOutcome(state="failed")
    assert (await backend.cleanup(request)).cleanup_succeeded is False
    assert (storage.scratch / "intermediate.bin").exists()
    request.publication = AuxiliaryOutcome(state="succeeded")
    assert (await backend.cleanup(request)).cleanup_succeeded is True
    assert not storage.root.exists()
    assert (workspace / "asset.bin").read_bytes() == b"required untracked"
    assert (workspace / "report.json").read_text() == "durable"
    assert (workspace / "generated").is_dir()
    assert list((workspace / "generated").iterdir()) == []
    assert (await backend.cleanup(request)).cleanup_succeeded is True


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["existing", "tracked", "symlink"])
async def test_workspace_scratch_refuses_to_shadow_checkout(tmp_path, kind):
    import subprocess
    commands = []
    request = _workspace_scratch_request(tmp_path)
    workspace = _workspace(request)
    target = workspace / "generated"
    if kind == "symlink":
        target.rmdir()
        target.symlink_to(workspace / ".git", target_is_directory=True)
    else:
        file = target / "important.bin"
        file.write_bytes(b"keep")
        if kind == "tracked":
            subprocess.run(["git", "-C", str(workspace), "add", "generated"], check=True)
            file.unlink()
    with pytest.raises(attachments.AttachmentStorageError):
        await _backend(tmp_path, commands).create_container(request)
    assert not any(command[0] == "create" for command in commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("link_kind", ["symlink", "hardlink"])
async def test_workspace_scratch_link_protects_own_and_external_data(tmp_path, link_kind):
    commands = []
    request = _workspace_scratch_request(tmp_path)
    backend = _backend(tmp_path, commands)
    await backend.create_container(request)
    storage = attachments.storage_for(tmp_path, JOB_ID)
    required = _workspace(request) / "asset.bin"
    required.write_bytes(b"keep")
    link = storage.scratch / "link"
    if link_kind == "symlink":
        link.symlink_to(required)
    else:
        os.link(required, link)
    request.terminal_state = "succeeded"
    request.publication = AuxiliaryOutcome(state="succeeded")
    assert (await backend.cleanup(request)).cleanup_succeeded is False
    assert link.exists()
    assert required.read_bytes() == b"keep"


@pytest.mark.asyncio
async def test_disk_attachment_scratch_waits_for_publication(tmp_path):
    commands = []
    request, storage = await _launched(
        tmp_path, commands, disposableScratch={"regenerable": True}
    )
    (storage.scratch / "generated").write_bytes(b"temp")
    backend = _backend(tmp_path, commands)
    request.publication = AuxiliaryOutcome(state="failed")
    assert (await backend.cleanup(request)).cleanup_succeeded is False
    assert (storage.scratch / "generated").read_bytes() == b"temp"
    request.publication = AuxiliaryOutcome(state="succeeded")
    assert (await backend.cleanup(request)).cleanup_succeeded is True
    assert not storage.root.exists()


@pytest.mark.parametrize("workspace_path", ["../required", "/absolute", ".git/objects"])
def test_workspace_scratch_rejects_unsafe_declarations(workspace_path):
    with pytest.raises(ValueError):
        ContainerJobSpec.model_validate(_spec(
            inputAttachments=None, disposableScratch={
                "regenerable": True, "workspacePath": workspace_path,
            },
        ))


@pytest.mark.asyncio
async def test_workspace_scratch_keeps_data_until_all_job_containers_are_absent(tmp_path):
    commands = []
    request = _workspace_scratch_request(tmp_path)
    backend = _backend(tmp_path, commands)
    await backend.create_container(request)
    storage = attachments.storage_for(tmp_path, JOB_ID)
    (storage.scratch / "intermediate").write_bytes(b"temporary")
    request.terminal_state = "succeeded"
    request.publication = AuxiliaryOutcome(state="succeeded")

    async def consumer_present(args):
        if tuple(args)[:2] == ("ps", "-aq"):
            return 0, b"another-job-container-instance\n", b""
        return await _runner(commands)(args)

    assert (await _backend(
        tmp_path, commands, command_runner=consumer_present
    ).cleanup(request)).cleanup_succeeded is False
    assert (storage.scratch / "intermediate").exists()
    assert (await backend.cleanup(request)).cleanup_succeeded is True


@pytest.mark.parametrize("overrides", [
    {"outputs": [{"name": "evidence", "relativePath": "generated/required.json"}]},
    {"caches": [{"cacheRef": "shared", "target": "/workspace/generated/cache"}]},
    {"caches": [{"cacheRef": "shared", "target": "/workspace/./generated"}]},
])
def test_workspace_scratch_refuses_required_output_and_cache_overlap(overrides):
    with pytest.raises(ValueError, match="overlap"):
        ContainerJobSpec.model_validate(_spec(
            inputAttachments=None,
            disposableScratch={"regenerable": True, "workspacePath": "generated"},
            **overrides,
        ))


@pytest.mark.asyncio
async def test_stale_create_cannot_reopen_released_scratch(tmp_path):
    commands = []
    request = _workspace_scratch_request(tmp_path)
    backend = _backend(tmp_path, commands)
    await backend.create_container(request)
    request.terminal_state = "succeeded"
    request.publication = AuxiliaryOutcome(state="succeeded")
    assert (await backend.cleanup(request)).cleanup_succeeded
    with pytest.raises(attachments.AttachmentStorageError, match="already closed"):
        await backend.create_container(request)
    assert sum(command[0] == "create" for command in commands) == 1


@pytest.mark.asyncio
async def test_workspace_scratch_does_not_mount_if_another_claim_exists(tmp_path, monkeypatch):
    from moonmind.workflows.temporal.runtime.workspace_locators import SandboxWorkspaceRecordStore
    commands = []
    request = _workspace_scratch_request(tmp_path)
    monkeypatch.setattr(
        SandboxWorkspaceRecordStore, "active_claim_grantees",
        lambda self, workspace_id: ("other-workflow",),
    )
    with pytest.raises(attachments.AttachmentStorageError, match="exclusive owner"):
        await _backend(tmp_path, commands).create_container(request)
    assert not any(command[0] == "create" for command in commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("volume", [None, "agent_workspaces"])
async def test_workspace_scratch_uses_independent_attachment_mount_and_restart_fence(
    tmp_path, volume
):
    import subprocess
    import sys

    commands = []
    request = _workspace_scratch_request(tmp_path)
    backend = _backend(tmp_path, commands, workspace_volume_name=volume)
    await backend.create_container(request)
    storage = attachments.storage_for(tmp_path, JOB_ID)
    workspace = _workspace(request)
    mounts = _mounts(commands)
    if volume:
        assert f"type=volume,src={volume},dst=/workspace,volume-subpath=temporal_sandbox/run-1/repo" in mounts
        assert f"type=volume,src={volume},dst=/workspace/generated,volume-subpath={storage.relative}/scratch" in mounts
    else:
        assert f"type=bind,src={workspace},dst=/workspace" in mounts
        assert f"type=bind,src={storage.scratch},dst=/workspace/generated" in mounts
    (storage.scratch / "intermediate").write_bytes(b"derived")
    request.terminal_state = "succeeded"
    request.publication = AuxiliaryOutcome(state="succeeded")
    assert (await backend.cleanup(request)).cleanup_succeeded is True
    # A fresh interpreter has no in-process lock state. It must observe the
    # persisted terminal barrier rather than re-admitting stale launch work.
    code = """
import asyncio
from pathlib import Path
import sys
from moonmind.workflows.temporal import container_job_attachments as attachments
async def check():
    storage = attachments.storage_for(Path(sys.argv[1]), sys.argv[2])
    async with attachments.scratch_locked(storage) as fence:
        try:
            attachments.ensure_scratch_open(fence)
        except attachments.AttachmentStorageError:
            return
        raise AssertionError("closed scratch reopened after restart")
asyncio.run(check())
"""
    subprocess.run([sys.executable, "-c", code, str(tmp_path), JOB_ID], check=True)
    assert not storage.root.exists()
    assert (workspace / "generated").is_dir()


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace", [False, True])
@pytest.mark.parametrize("size", [None, 64])
async def test_terminal_cancel_before_creation_fences_stale_launch(tmp_path, workspace, size):
    commands = []
    if workspace:
        request = _workspace_scratch_request(tmp_path)
        if size is not None:
            request.request.spec.disposable_scratch.size_mib = size
    else:
        declaration = {"regenerable": True}
        if size is not None:
            declaration["sizeMiB"] = size
        request = _request(tmp_path, disposableScratch=declaration)
    request.terminal_state = "canceled"
    request.publication = AuxiliaryOutcome(state="failed")
    backend = _backend(tmp_path, commands)
    assert not attachments.storage_for(tmp_path, JOB_ID).root.exists()
    assert (await backend.cleanup(request)).cleanup_succeeded is True
    with pytest.raises(attachments.AttachmentStorageError, match="already closed"):
        await backend.create_container(request)
    assert not any(command[0] == "create" for command in commands)


@pytest.mark.asyncio
async def test_tmpfs_attachment_terminal_cleanup_also_fences_stale_launch(tmp_path):
    commands = []
    request, _ = await _launched(
        tmp_path, commands, disposableScratch={"regenerable": True, "sizeMiB": 64}
    )
    request.publication = AuxiliaryOutcome(state="succeeded")
    backend = _backend(tmp_path, commands)
    assert (await backend.cleanup(request)).cleanup_succeeded is True
    with pytest.raises(attachments.AttachmentStorageError, match="already closed"):
        await backend.create_container(request)


@pytest.mark.asyncio
async def test_workspace_claim_mutex_stays_held_during_daemon_create(tmp_path):
    import fcntl
    from moonmind.workflows.temporal.runtime.workspace_locators import SandboxWorkspaceRecordStore
    commands = []
    request = _workspace_scratch_request(tmp_path)
    store = SandboxWorkspaceRecordStore(tmp_path)
    lock_path = store._claims_dir("run-1").with_suffix(".claims.lock")

    async def probe(args):
        if args[0] == "create":
            fd = os.open(lock_path, os.O_RDWR)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
        return await _runner(commands)(args)

    await _backend(tmp_path, commands, command_runner=probe).create_container(request)
    assert any(command[0] == "create" for command in commands)


@pytest.mark.asyncio
async def test_late_workspace_data_refuses_nested_mount(tmp_path, monkeypatch):
    commands = []
    request = _workspace_scratch_request(tmp_path)
    backend = _backend(tmp_path, commands)
    original = backend._prepare_workspace_scratch

    def late_entry(request):
        storage = original(request)
        (_workspace(request) / "generated" / "late.bin").write_bytes(b"keep")
        return storage

    monkeypatch.setattr(backend, "_prepare_workspace_scratch", late_entry)
    with pytest.raises(attachments.AttachmentStorageError, match="empty"):
        await backend.create_container(request)
    assert not any(command[0] == "create" for command in commands)
    assert (_workspace(request) / "generated" / "late.bin").read_bytes() == b"keep"


@pytest.mark.asyncio
async def test_same_workspace_scratch_creates_serialize_without_blocking_loop(tmp_path):
    import asyncio

    commands = []
    first = _workspace_scratch_request(tmp_path)
    second = first.model_copy(deep=True, update={
        "job_id": SIBLING_ID, "ownership_token": f"{SIBLING_ID}:v1",
    })
    entered = asyncio.Event()

    async def first_runner(args):
        if args[0] == "create":
            entered.set()
            await asyncio.sleep(0.05)
        return await _runner(commands)(args)

    launch_one = asyncio.create_task(
        _backend(tmp_path, commands, command_runner=first_runner).create_container(first)
    )
    await entered.wait()
    launch_two = asyncio.create_task(_backend(tmp_path, commands).create_container(second))
    await asyncio.gather(launch_one, launch_two)
    assert sum(command[0] == "create" for command in commands) == 2


@pytest.mark.asyncio
async def test_cancelled_scratch_claim_waiter_does_not_orphan_workspace_lock(tmp_path):
    import asyncio

    commands = []
    first = _workspace_scratch_request(tmp_path)
    second = first.model_copy(deep=True, update={
        "job_id": SIBLING_ID, "ownership_token": f"{SIBLING_ID}:v1",
    })
    entered = asyncio.Event()
    release = asyncio.Event()

    async def held_runner(args):
        if args[0] == "create":
            entered.set()
            await release.wait()
        return await _runner(commands)(args)

    held = asyncio.create_task(
        _backend(tmp_path, commands, command_runner=held_runner).create_container(first)
    )
    await entered.wait()
    waiter = asyncio.create_task(_backend(tmp_path, commands).create_container(second))
    await asyncio.sleep(0.02)
    waiter.cancel()
    release.set()
    await held
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert sum(command[0] == "create" for command in commands) == 1
    # A fresh attempt still acquires the original lock; cancellation did not
    # leave the acquisition thread able to claim it in the background.
    await _backend(tmp_path, commands).create_container(second)
    assert sum(command[0] == "create" for command in commands) == 2
