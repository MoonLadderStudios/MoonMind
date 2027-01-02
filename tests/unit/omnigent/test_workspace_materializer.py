"""Generic Omnigent workspace materialization rules."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
import tarfile
from types import SimpleNamespace

import pytest

from moonmind.auth.bound_acquisition import EphemeralCredential
from moonmind.omnigent.harness_platform.failures import HarnessPlatformError
from moonmind.omnigent.host_services.workspace import (
    OmnigentWorkspaceMaterializer,
    build_daemon_git_clone_argv,
    build_daemon_workspace_chown_argv,
    normalize_github_clone_source,
)
from moonmind.omnigent.workspace_artifacts import WorkspaceArtifactProjector
from moonmind.schemas.workspace_locator_models import SandboxWorkspaceLocator
from moonmind.workflows.executions.repository_contract import RepositoryIdentity
from moonmind.workflows.temporal.runtime.workspace_locators import (
    SandboxWorkspaceRecord,
    SandboxWorkspaceRecordStore,
    resolve_sandbox_workspace_locator,
)

# Controlled clone commands write as this process; root runners can hand off
# to the normal positive runtime identity without relaxing the production gate.
_CONTROLLED_UID = os.getuid() or 1000
_CONTROLLED_GID = os.getgid() or 1000


class _SelectedRepositoryCredentials:
    """Isolate clone transport/retry tests from acquisition (covered in #4009 journeys)."""

    def __init__(self, resolve):
        self._resolve = resolve

    async def admitted_repository_identity(self, *, repository, **_kwargs):
        return RepositoryIdentity(
            endpoint="https://github.com",
            canonicalRemote=normalize_github_clone_source(repository),
            displayName=repository,
        )

    async def acquire_repository_use(self, *, role, operation, **_kwargs):
        assert role == "source_read" and operation == "read"
        return SimpleNamespace(
            credential=EphemeralCredential((await self._resolve()).encode())
        )


def _request(spec: dict) -> SimpleNamespace:
    return SimpleNamespace(
        workspace_spec=spec,
        parameters={},
        input_refs=[],
        step_execution=None,
        correlation_id="workflow-1",
        idempotency_key="step-1",
    )


def _workspace_id() -> str:
    return hashlib.sha256(b"workflow-1:step-1").hexdigest()[:24]


def test_normalize_github_clone_source_accepts_owner_repo_and_https():
    assert (
        normalize_github_clone_source("MoonLadderStudios/MoonMind")
        == "https://github.com/MoonLadderStudios/MoonMind.git"
    )
    assert normalize_github_clone_source(
        "https://github.com/MoonLadderStudios/MoonMind"
    )
    assert normalize_github_clone_source("not a repo ref") is None
    assert normalize_github_clone_source("file:///etc/passwd") is None


def test_daemon_git_clone_argv_pins_target():
    argv = build_daemon_git_clone_argv(
        volume="agent_workspaces",
        target_in_volume="ws-1/repo",
        source="https://github.com/org/repo.git",
        branch="feature/branch",
        image="alpine/git:v2.43.0",
        git_user_name="MoonMind Worker",
        git_user_email="moonmind-worker@users.noreply.github.com",
    )
    assert argv[:4] == ["docker", "run", "--rm", "-i"]
    assert "agent_workspaces:/work" in argv
    assert argv[-5:] == [
        "feature/branch",
        "https://github.com/org/repo.git",
        "/work/ws-1/repo",
        "MoonMind Worker",
        "moonmind-worker@users.noreply.github.com",
    ]
    assert "alpine/git:v2.43.0" in argv
    joined = " ".join(argv)
    assert " clone " in joined and "--single-branch" in joined
    assert 'git check-ref-format --branch "$1"' in joined
    assert "--entrypoint" in argv
    assert all("x-access-token:tok" not in part for part in argv)


def test_daemon_git_clone_argv_configures_repo_local_commit_identity():
    """The clone leaves behind a repository able to author a commit.

    The shared host image carries a credential helper and no ``[user]``
    section, so a repository-local identity written at clone time is what
    lets a commit-capable skill commit instead of stopping as blocked.
    """

    argv = build_daemon_git_clone_argv(
        volume="agent_workspaces",
        target_in_volume="ws-1/repo",
        source="https://github.com/org/repo.git",
        branch="feature/branch",
        image="alpine/git:v2.43.0",
        git_user_name="MoonMind Worker",
        git_user_email="moonmind-worker@users.noreply.github.com",
    )

    script = argv[argv.index("-ceu") + 1]
    assert 'git -C "$3" config --local user.name "$4"' in script
    assert 'git -C "$3" config --local user.email "$5"' in script
    # Identity is data, never interpolated into the executed script.
    assert "MoonMind Worker" not in script


@pytest.mark.parametrize(
    ("name", "email"),
    [("", "worker@example.test"), ("MoonMind Worker", "   ")],
)
def test_daemon_git_clone_argv_rejects_incomplete_commit_identity(
    name: str, email: str
):
    with pytest.raises(HarnessPlatformError, match="commit identity"):
        build_daemon_git_clone_argv(
            volume="agent_workspaces",
            target_in_volume="ws-1/repo",
            source="https://github.com/org/repo.git",
            branch="feature/branch",
            image="alpine/git:v2.43.0",
            git_user_name=name,
            git_user_email=email,
        )


@pytest.mark.parametrize(
    "branch",
    ["feature/foo!bar", "feature/foo=bar", "développement"],
)
def test_daemon_git_clone_argv_preserves_git_valid_branch_names(branch: str):
    argv = build_daemon_git_clone_argv(
        volume="agent_workspaces",
        target_in_volume="ws-1/repo",
        source="https://github.com/org/repo.git",
        branch=branch,
        image="alpine/git:v2.43.0",
        git_user_name="MoonMind Worker",
        git_user_email="moonmind-worker@users.noreply.github.com",
    )

    assert argv[-5] == branch


def test_daemon_git_clone_argv_rejects_credentialed_source():
    with pytest.raises(HarnessPlatformError, match="clone source"):
        build_daemon_git_clone_argv(
            volume="agent_workspaces",
            target_in_volume="ws-1/repo",
            source="https://x-access-token:fixture@github.com/org/repo.git",
            branch="feature/branch",
            image="alpine/git:v2.43.0",
            git_user_name="MoonMind Worker",
            git_user_email="moonmind-worker@users.noreply.github.com",
        )


@pytest.mark.parametrize("github_host", ["github.com", "github.enterprise.test"])
def test_clone_helper_delivers_credentials_only_to_selected_host_and_path(
    tmp_path, monkeypatch, github_host
):
    from moonmind.config.settings import settings

    monkeypatch.setattr(settings.github, "github_trusted_api_hosts", github_host)
    result_file = tmp_path / "credentials.json"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_git = bin_dir / "git"
    queries = [
        f"protocol=https\nhost={github_host}\npath=owner/repo.git\n\n",
        "protocol=https\nhost=another.host\npath=owner/repo.git\n\n",
        f"protocol=https\nhost={github_host}\npath=another/repo.git\n\n",
        f"protocol=http\nhost={github_host}\npath=owner/repo.git\n\n",
    ]
    fake_git.write_text(
        "#!/usr/bin/env python3\n"
        "import json, subprocess, sys\n"
        "from pathlib import Path\n"
        "if 'clone' in sys.argv:\n"
        " helper = next(argument for argument in sys.argv if argument.startswith('credential.helper=!'))\n"
        " command = helper.removeprefix('credential.helper=!') + ' get'\n"
        f" queries = {queries!r}\n"
        " results = [subprocess.run(['sh', '-c', command], input=query, text=True, "
        "capture_output=True, check=True).stdout for query in queries]\n"
        f" Path({str(result_file)!r}).write_text(json.dumps(results))\n"
    )
    fake_git.chmod(0o755)
    argv = build_daemon_git_clone_argv(
        volume="agent_workspaces",
        target_in_volume="ws-1/repo",
        source=f"https://{github_host}/owner/repo.git",
        endpoint=f"https://{github_host}",
        branch="main",
        image="git-image",
        git_user_name="Test Operator",
        git_user_email="operator@example.test",
    )
    script = argv[argv.index("-ceu") + 1]
    subprocess.run(
        ["sh", "-ceu", script, "--", *argv[-5:]],
        input=b"selected-canary",
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        check=True,
    )
    assert json.loads(result_file.read_text()) == [
        "username=x-access-token\npassword=selected-canary\n",
        "",
        "",
        "",
    ]


def test_daemon_workspace_chown_argv_pins_target_and_runtime_owner():
    argv = build_daemon_workspace_chown_argv(
        volume="agent_workspaces",
        target_in_volume="temporal_sandbox/ws-1/repo",
        runtime_uid=1000,
        runtime_gid=1000,
        image="alpine/git:v2.43.0",
    )

    assert argv == [
        "docker",
        "run",
        "--rm",
        "-v",
        "agent_workspaces:/work",
        "--entrypoint",
        "/bin/chown",
        "alpine/git:v2.43.0",
        "-R",
        "--",
        "1000:1000",
        "/work/temporal_sandbox/ws-1/repo",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "locator",
    [None, {"kind": "sandbox"}, {"kind": "sandbox", "workspaceId": "../bad"}],
)
async def test_repository_clone_invalid_locator_reports_launch_failure(tmp_path, locator):
    async def no_clone(*args, **kwargs):
        raise AssertionError("invalid locator must fail before clone")

    materializer = OmnigentWorkspaceMaterializer(
        command_runner=no_clone, workspace_root=tmp_path,
    )
    request = _request({"workspaceLocator": locator, "repository": "owner/repo"})
    request.step_execution = SimpleNamespace(workflow_id="workflow-1", step_execution_id="step-1")
    with pytest.raises(HarnessPlatformError, match="workspace locator"):
        await materializer.materialize(request, plan=SimpleNamespace(payload=SimpleNamespace()))


@pytest.mark.asyncio
async def test_materializer_clones_missing_sandbox_workspace_via_daemon(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """A fresh sandbox locator materializes by cloning the requested branch."""

    captured: list[tuple[list[str], bytes | None]] = []

    async def runner(argv, input_bytes=None):
        captured.append((argv, input_bytes))
        if input_bytes is None:
            return 0, "", ""
        # Simulate git creating the checkout inside the volume.
        target = argv[-3]
        assert target.startswith("/work/")
        import pathlib

        local = tmp_path / pathlib.Path(target.removeprefix("/work/"))
        local.mkdir(parents=True, exist_ok=True)
        (local / "README.md").write_text("cloned", encoding="utf-8")
        return 0, "", ""

    async def fake_token(*args, **kwargs):
        return "tok" + "e" * 10

    repository_credentials = _SelectedRepositoryCredentials(fake_token)

    materializer = OmnigentWorkspaceMaterializer(
        command_runner=runner,
        workspace_root=tmp_path,
        repository_credential_service=repository_credentials,
    )
    workspace_id = _workspace_id()
    workspace = await materializer.materialize(
        _request(
            {
                "workspaceLocator": {
                    "kind": "sandbox",
                    "workspaceId": workspace_id,
                    "relativePath": "repo",
                },
                "repository": "MoonLadderStudios/MoonMind",
                "branch": "dependabot/npm_and_yarn/multi-2181bdc769",
            }
        ),
        plan=object(),
        runtime_uid=_CONTROLLED_UID,
        runtime_gid=_CONTROLLED_GID,
    )

    assert workspace["kind"] == "bind"
    assert len(captured) == 2
    argv, clone_input = captured[0]
    assert argv[0] == "docker"
    assert f"{materializer._workspace_volume}:/work" in argv
    clone_target = argv[-3]
    assert clone_target.startswith(f"/work/temporal_sandbox/{workspace_id}/")
    assert clone_target != f"/work/temporal_sandbox/{workspace_id}/repo"
    joined = " ".join(argv)
    assert "https://x-access-token:" not in joined
    assert "https://github.com/MoonLadderStudios/MoonMind.git" in joined
    assert clone_input == b"tokeeeeeeeeee"
    assert "dependabot/npm_and_yarn/multi-2181bdc769" in joined
    assert captured[1][0][-2:] == [
        f"{_CONTROLLED_UID}:{_CONTROLLED_GID}",
        clone_target,
    ]
    assert captured[1][1] is None
    record = SandboxWorkspaceRecordStore(tmp_path).load(workspace_id)
    assert record == SandboxWorkspaceRecord(
        workspace_id=workspace_id,
        workflow_id="workflow-1",
        step_execution_id="step-1",
        relative_path="repo",
    )
    assert resolve_sandbox_workspace_locator(
        SandboxWorkspaceLocator(workspaceId=workspace_id),
        workspace_root=tmp_path,
        expected_workspace_id=workspace_id,
        owner_record=record,
        expected_workflow_id="workflow-1",
        expected_step_execution_id="step-1",
    ) == tmp_path / "temporal_sandbox" / workspace_id / "repo"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        (
            ("Deployment Operator", "operator@example.test"),
            ("Deployment Operator", "operator@example.test"),
        ),
        (
            (None, None),
            ("MoonMind Worker", "moonmind-worker@users.noreply.github.com"),
        ),
    ],
)
async def test_materializer_provisions_commit_identity_for_the_clone(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    configured: tuple[str | None, str | None],
    expected: tuple[str, str],
):
    """A materialized repository can author a commit without operator setup.

    Agent-owned publication skills commit inside the host, where no global
    identity exists. An undeclared identity resolves to the documented
    default rather than blocking the run.
    """

    from moonmind.config.settings import settings

    monkeypatch.setattr(settings.workflow, "git_user_name", configured[0])
    monkeypatch.setattr(settings.workflow, "git_user_email", configured[1])

    captured: list[list[str]] = []

    async def runner(argv, input_bytes=None):
        captured.append(argv)
        if input_bytes is None:
            return 0, "", ""
        import pathlib

        local = tmp_path / pathlib.Path(argv[-3].removeprefix("/work/"))
        local.mkdir(parents=True, exist_ok=True)
        return 0, "", ""

    async def fake_token(*args, **kwargs):
        return "tok" + "e" * 10

    repository_credentials = _SelectedRepositoryCredentials(fake_token)

    materializer = OmnigentWorkspaceMaterializer(
        command_runner=runner,
        workspace_root=tmp_path,
        repository_credential_service=repository_credentials,
    )
    await materializer.materialize(
        _request(
            {
                "workspaceLocator": {
                    "kind": "sandbox",
                    "workspaceId": _workspace_id(),
                    "relativePath": "repo",
                },
                "repository": "MoonLadderStudios/MoonMind",
                "branch": "codex/automated-verification-handoffs",
            }
        ),
        plan=object(),
        runtime_uid=_CONTROLLED_UID,
        runtime_gid=_CONTROLLED_GID,
    )

    clone_argv = captured[0]
    assert clone_argv[-2:] == list(expected)
    script = clone_argv[clone_argv.index("-ceu") + 1]
    assert 'config --local user.name "$4"' in script
    assert 'config --local user.email "$5"' in script


@pytest.mark.asyncio
async def test_materializer_keeps_existing_authoritative_workspace(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    workspace_id = _workspace_id()
    existing = tmp_path / "temporal_sandbox" / workspace_id / "repo"
    existing.mkdir(parents=True)
    (existing / "KEEP").write_text("x", encoding="utf-8")

    async def fail_runner(argv):  # pragma: no cover - must not run
        raise AssertionError("clone must not run for an existing workspace")

    materializer = OmnigentWorkspaceMaterializer(
        command_runner=fail_runner, workspace_root=tmp_path
    )
    request = _request(
        {
            "workspaceLocator": {
                "kind": "sandbox",
                "workspaceId": workspace_id,
                "relativePath": "repo",
            },
            "repository": "MoonLadderStudios/MoonMind",
            "branch": "main",
        }
    )
    await materializer.materialize(
        request,
        runtime_uid=_CONTROLLED_UID,
        runtime_gid=_CONTROLLED_GID,
    )
    assert (existing / "KEEP").exists()

    from datetime import UTC, datetime

    store = SandboxWorkspaceRecordStore(tmp_path)
    store.mark_saved(workspace_id, recorded_at=datetime.now(UTC))
    assert store.save_is_current(workspace_id)
    await materializer.materialize(
        request,
        runtime_uid=_CONTROLLED_UID,
        runtime_gid=_CONTROLLED_GID,
    )
    assert not store.save_is_current(workspace_id)
    assert (existing / "KEEP").read_text() == "x"


@pytest.mark.asyncio
async def test_materializer_reapplies_commit_identity_to_existing_workspace(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """An existing workspace keeps a usable commit identity without a clone.

    Retries reuse the attempt workspace, so clone-time identity never runs
    for them. Materialization reapplies the resolved identity to the final
    writable Git workspace without discarding preserved work.
    """

    from moonmind.config.settings import settings

    monkeypatch.setattr(settings.workflow, "git_user_name", "Deployment Operator")
    monkeypatch.setattr(settings.workflow, "git_user_email", "operator@example.test")

    workspace_id = _workspace_id()
    existing = tmp_path / "temporal_sandbox" / workspace_id / "repo"
    (existing / ".git").mkdir(parents=True)
    (existing / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (existing / ".git" / "config").write_text(
        '[core]\n\trepositoryformatversion = 0\n', encoding="utf-8"
    )
    (existing / "KEEP").write_text("x", encoding="utf-8")

    async def fail_runner(argv):  # pragma: no cover - must not run
        raise AssertionError("clone must not run for an existing workspace")

    await OmnigentWorkspaceMaterializer(
        command_runner=fail_runner, workspace_root=tmp_path
    ).materialize(
        _request(
            {
                "workspaceLocator": {
                    "kind": "sandbox",
                    "workspaceId": workspace_id,
                    "relativePath": "repo",
                },
                "repository": "MoonLadderStudios/MoonMind",
                "branch": "main",
            }
        ),
        runtime_uid=os.getuid(),
        runtime_gid=os.getgid(),
    )

    assert (existing / "KEEP").read_text() == "x"
    config = (existing / ".git" / "config").read_text(encoding="utf-8")
    assert "repositoryformatversion = 0" in config
    assert "Deployment Operator" in config
    assert "operator@example.test" in config


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "admitted_identity",
    [None, {"name": "Original Operator", "email": "original@example.test"}],
)
async def test_materializer_reapplies_commit_identity_after_checkpoint_restore(
    tmp_path, monkeypatch: pytest.MonkeyPatch, admitted_identity
):
    """A checkpoint restore cannot leave a stale or missing commit identity.

    An authoritative restore replaces the cloned ``.git/config`` and an
    additive restore can overwrite it with the imported config, so the
    resolved identity is reapplied after projection while restored work
    is preserved.
    """

    from moonmind.config.settings import settings

    monkeypatch.setattr(settings.workflow, "git_user_name", "Deployment Operator")
    monkeypatch.setattr(settings.workflow, "git_user_email", "operator@example.test")

    workspace_id = _workspace_id()
    existing = tmp_path / "temporal_sandbox" / workspace_id / "repo"
    (existing / ".git").mkdir(parents=True)
    (existing / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (existing / ".git" / "config").write_text(
        '[core]\n\trepositoryformatversion = 0\n', encoding="utf-8"
    )
    (existing / "KEEP").write_text("x", encoding="utf-8")

    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as bundle:
        head = b"ref: refs/heads/main\n"
        member = tarfile.TarInfo(".git/HEAD")
        member.size = len(head)
        bundle.addfile(member, io.BytesIO(head))
        stale_config = (
            b'[core]\n\trepositoryformatversion = 0\n'
            b'[user]\n\tname = Stale Import\n\temail = stale@example.test\n'
        )
        member = tarfile.TarInfo(".git/config")
        member.size = len(stale_config)
        bundle.addfile(member, io.BytesIO(stale_config))
        payload = b"implementation checkpoint\n"
        member = tarfile.TarInfo("tracked.txt")
        member.size = len(payload)
        bundle.addfile(member, io.BytesIO(payload))

    class Artifacts:
        async def get_metadata(self, **_kwargs):
            return SimpleNamespace(size_bytes=len(archive.getvalue())), []

        async def read_chunks(self, **_kwargs):
            return SimpleNamespace(), iter((archive.getvalue(),))

    async def fail_runner(*_args, **_kwargs):  # pragma: no cover - must not run
        raise AssertionError("existing authoritative checkout must not be cloned")

    request = _request(
        {
            "workspaceLocator": {
                "kind": "sandbox",
                "workspaceId": workspace_id,
                "relativePath": "repo",
            },
            "repository": "MoonLadderStudios/MoonMind",
            "branch": "main",
            "workspaceCheckpointRestoreRef": "artifact://checkpoint",
        }
    )
    from tests.helpers.publication_identity import recorded_publication_identity

    recorded_publication_identity(monkeypatch, admitted_identity)
    if admitted_identity is not None:
        request.parameters["publicationGitIdentityAdmission"] = {"schemaVersion": "v1", "identity": admitted_identity}
    await OmnigentWorkspaceMaterializer(
        command_runner=fail_runner,
        workspace_root=tmp_path,
        artifact_service=Artifacts(),
    ).materialize(
        request,
        runtime_uid=os.getuid(),
        runtime_gid=os.getgid(),
    )

    assert (existing / "tracked.txt").read_text() == "implementation checkpoint\n"
    config = (existing / ".git" / "config").read_text(encoding="utf-8")
    assert "Stale Import" not in config
    assert "stale@example.test" not in config
    expected = admitted_identity or {
        "name": "Deployment Operator",
        "email": "operator@example.test",
    }
    assert expected["name"] in config
    assert expected["email"] in config


@pytest.mark.asyncio
async def test_materializer_projects_checkpoint_and_declared_inputs_before_mount(
    tmp_path,
):
    """The generic host must launch from the same workspace authority as Codex."""

    workspace_id = _workspace_id()
    existing = tmp_path / "temporal_sandbox" / workspace_id / "repo"
    (existing / ".git" / "info").mkdir(parents=True)
    (existing / "tracked.txt").write_text("base", encoding="utf-8")

    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as bundle:
        payload = b"implementation checkpoint\n"
        member = tarfile.TarInfo("tracked.txt")
        member.size = len(payload)
        bundle.addfile(member, io.BytesIO(payload))
        added = b"new candidate file\n"
        member = tarfile.TarInfo("candidate.txt")
        member.size = len(added)
        bundle.addfile(member, io.BytesIO(added))
        stale = b"prior verifier context"
        member = tarfile.TarInfo(".moonmind/attachments/stale-verifier")
        member.size = len(stale)
        bundle.addfile(member, io.BytesIO(stale))
        stale_restore = b"stale restore state"
        member = tarfile.TarInfo(".moonmind/restore/stale-restore")
        member.size = len(stale_restore)
        bundle.addfile(member, io.BytesIO(stale_restore))

    checkpoint_ref = "artifact://checkpoint"
    restore_ref = "artifact://restore"
    attachment_ref = "artifact://assessment"

    class ArtifactService:
        def __init__(self) -> None:
            self.reads: list[tuple[str, str]] = []
            self.payloads = {
                "checkpoint": archive.getvalue(),
                "restore": b"restore state",
                "assessment": b'{"verdict":"PARTIALLY_IMPLEMENTED"}',
            }

        async def get_metadata(self, *, artifact_id, access):
            principal = access.execution_principal or access.principal
            self.reads.append((artifact_id, principal))
            artifact = SimpleNamespace(size_bytes=len(self.payloads[artifact_id]))
            links = [SimpleNamespace(workflow_id="workflow-1")]
            return artifact, links

        async def read_chunks(
            self,
            *,
            artifact_id,
            access,
            chunk_size,
        ):
            principal = access.execution_principal or access.principal
            assert not access.is_operator and not access.operator_recovery
            self.reads.append((artifact_id, principal))
            return SimpleNamespace(), iter((self.payloads[artifact_id],))

    service = ArtifactService()

    async def fail_runner(*_args, **_kwargs):  # pragma: no cover - must not run
        raise AssertionError("existing authoritative checkout must not be cloned")

    request = _request(
        {
            "workspaceLocator": {
                "kind": "sandbox",
                "workspaceId": workspace_id,
                "relativePath": "repo",
            },
            "repository": "MoonLadderStudios/MoonMind",
            "branch": "main",
            "workspaceCheckpointRestoreRef": checkpoint_ref,
            "restoreInputRefs": [restore_ref],
        }
    )
    request.input_refs = [attachment_ref]

    await OmnigentWorkspaceMaterializer(
        command_runner=fail_runner,
        workspace_root=tmp_path,
        artifact_service=service,
    ).materialize(
        request,
        runtime_uid=os.getuid(),
        runtime_gid=os.getgid(),
    )

    assert (existing / "tracked.txt").read_text() == "implementation checkpoint\n"
    assert (existing / "candidate.txt").read_text() == "new candidate file\n"
    restore_path = existing / ".moonmind" / "restore" / hashlib.sha256(
        restore_ref.encode()
    ).hexdigest()[:24]
    attachment_path = existing / ".moonmind" / "attachments" / hashlib.sha256(
        attachment_ref.encode()
    ).hexdigest()[:24]
    assert restore_path.read_bytes() == b"restore state"
    assert attachment_path.read_bytes() == b'{"verdict":"PARTIALLY_IMPLEMENTED"}'
    assert not (existing / ".moonmind" / "attachments" / "stale-verifier").exists()
    assert not (existing / ".moonmind" / "restore" / "stale-restore").exists()
    assert stat.S_IMODE(restore_path.stat().st_mode) == 0o400
    assert stat.S_IMODE(attachment_path.stat().st_mode) == 0o400
    assert restore_path.stat().st_uid == os.getuid()
    assert restore_path.stat().st_gid == os.getgid()
    assert attachment_path.stat().st_uid == os.getuid()
    assert attachment_path.stat().st_gid == os.getgid()
    assert "/.moonmind/attachments/" in (
        existing / ".git" / "info" / "exclude"
    ).read_text()
    assert SandboxWorkspaceRecordStore(tmp_path).is_materialized(workspace_id)


@pytest.mark.asyncio
async def test_restored_publication_directory_uses_selected_runtime_owner(
    tmp_path,
    monkeypatch,
):
    """Replay mm:f23c3090: restored verifier output blocked the PR artifact."""
    workspace_id = _workspace_id()
    existing = tmp_path / "temporal_sandbox" / workspace_id / "repo"
    existing.mkdir(parents=True)
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as bundle:
        member = tarfile.TarInfo("artifacts/github-issue-implement-verify.json")
        payload = b'{"verdict":"FULLY_IMPLEMENTED"}'
        member.size = len(payload)
        bundle.addfile(member, io.BytesIO(payload))

    class Artifacts:
        async def get_metadata(self, **_kwargs):
            return SimpleNamespace(size_bytes=len(archive.getvalue())), []

        async def read_chunks(self, **_kwargs):
            return SimpleNamespace(), iter((archive.getvalue(),))

    selected_uid, selected_gid = os.getuid() + 1, os.getgid() + 1
    assigned = []
    assigned_roots = []
    monkeypatch.setattr(
        os,
        "fchown",
        lambda fd, uid, gid: assigned_roots.append((os.fstat(fd).st_ino, uid, gid)),
    )
    monkeypatch.setattr(
        os,
        "chown",
        lambda path, uid, gid, **kwargs: assigned.append((path, uid, gid, kwargs)),
    )

    await OmnigentWorkspaceMaterializer(
        command_runner=None,
        workspace_root=tmp_path,
        artifact_service=Artifacts(),
    ).materialize(
        _request(
            {
                "workspaceLocator": {
                    "kind": "sandbox",
                    "workspaceId": workspace_id,
                    "relativePath": "repo",
                },
                "workspaceCheckpointRestoreRef": "artifact://verifier-checkpoint",
            }
        ),
        runtime_uid=selected_uid,
        runtime_gid=selected_gid,
    )
    assert assigned_roots == [(existing.stat().st_ino, selected_uid, selected_gid)]
    expected = {
        existing / "artifacts",
        existing / "artifacts/github-issue-implement-verify.json",
    }
    assert {
        path
        for path, uid, gid, options in assigned
        if (uid, gid) == (selected_uid, selected_gid)
        and options == {"follow_symlinks": False}
    } == expected
    assert (
        existing / "artifacts/github-issue-implement-verify.json"
    ).read_bytes() == payload


def test_runtime_input_ownership_handoff_targets_selected_identity(
    tmp_path, monkeypatch
):
    target = tmp_path / "restore-input"
    target.write_bytes(b"restore state")
    selected_uid = os.getuid() + 1
    selected_gid = os.getgid() + 1
    chown_calls: list[tuple[object, int, int, bool]] = []

    def record_chown(path, uid, gid, *, follow_symlinks):
        chown_calls.append((path, uid, gid, follow_symlinks))

    monkeypatch.setattr(os, "chown", record_chown)

    WorkspaceArtifactProjector._make_runtime_readable(
        target,
        runtime_uid=selected_uid,
        runtime_gid=selected_gid,
        noun="restore inputs",
    )

    assert chown_calls == [(target, selected_uid, selected_gid, False)]
    assert stat.S_IMODE(target.stat().st_mode) == 0o400


@pytest.mark.asyncio
async def test_materializer_fails_closed_on_unsafe_branch(tmp_path):
    async def runner(argv):
        return 0, "", ""

    materializer = OmnigentWorkspaceMaterializer(
        command_runner=runner, workspace_root=tmp_path
    )
    with pytest.raises(HarnessPlatformError, match="safe branch"):
        await materializer.materialize(
            _request(
                {
                    "workspaceLocator": {
                        "kind": "sandbox",
                        "workspaceId": _workspace_id(),
                        "relativePath": "repo",
                    },
                    "repository": "MoonLadderStudios/MoonMind",
                    "branch": "b" * 401,
                }
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("canonical_suffix", [".git", ""])
async def test_materializer_clones_remote_default_branch_when_branch_is_omitted(
    tmp_path, canonical_suffix,
):
    """An omitted branch follows the remote's actual default, not ``main``."""

    captured: list[list[str]] = []

    async def runner(argv, input_bytes=None):
        captured.append(argv)
        if input_bytes is not None:
            import pathlib

            local = tmp_path / pathlib.Path(argv[-3].removeprefix("/work/"))
            local.mkdir(parents=True, exist_ok=True)
        return 0, "", ""

    async def fake_token(*args, **kwargs):
        return "selected-token"

    class Credentials(_SelectedRepositoryCredentials):
        async def admitted_repository_identity(self, **_kwargs):
            return RepositoryIdentity(
                endpoint="https://github.com", displayName="MoonLadderStudios/MoonMind",
                canonicalRemote="https://github.com/MoonLadderStudios/MoonMind" + canonical_suffix,
            )

    materializer = OmnigentWorkspaceMaterializer(
        command_runner=runner,
        workspace_root=tmp_path,
        repository_credential_service=Credentials(fake_token),
    )
    await materializer.materialize(
        _request(
            {
                "workspaceLocator": {
                    "kind": "sandbox",
                    "workspaceId": _workspace_id(),
                    "relativePath": "repo",
                },
                "repository": "MoonLadderStudios/MoonMind",
            }
        ),
        plan=object(),
        runtime_uid=_CONTROLLED_UID,
        runtime_gid=_CONTROLLED_GID,
    )

    clone_argv = captured[0]
    assert clone_argv[-5] == ""
    assert "https://github.com/MoonLadderStudios/MoonMind.git" in clone_argv


@pytest.mark.parametrize(
    ("branch", "expected_options"),
    [
        ("", ["--single-branch"]),
        ("feature/foo!bar", ["--branch", "feature/foo!bar", "--single-branch"]),
    ],
)
def test_daemon_git_clone_script_selects_branch_or_remote_default(
    tmp_path, branch: str, expected_options: list[str]
):
    """An omitted branch lets Git check out the remote HEAD it advertises."""

    result_file = tmp_path / "clone-args.json"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_git = bin_dir / "git"
    fake_git.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if 'clone' in args:\n"
        "    clone = args[args.index('clone') + 1:]\n"
        f"    Path({str(result_file)!r}).write_text(json.dumps(clone))\n"
        "if args[:1] == ['check-ref-format'] and args[-1] == '':\n"
        "    sys.exit(1)\n"
    )
    fake_git.chmod(0o755)
    argv = build_daemon_git_clone_argv(
        volume="agent_workspaces",
        target_in_volume="ws-1/repo",
        source="https://github.com/owner/repo.git",
        branch=branch,
        image="git-image",
        git_user_name="Test Operator",
        git_user_email="operator@example.test",
        authenticated=False,
    )
    script = argv[argv.index("-ceu") + 1]
    subprocess.run(
        ["sh", "-ceu", script, "--", *argv[-5:]],
        env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        check=True,
    )

    assert json.loads(result_file.read_text()) == [
        *expected_options,
        "--",
        "https://github.com/owner/repo.git",
        "/work/ws-1/repo",
    ]


@pytest.mark.asyncio
async def test_materializer_rejects_missing_authored_path_and_failed_clone(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    materializer = OmnigentWorkspaceMaterializer(
        command_runner=None, workspace_root=tmp_path  # type: ignore[arg-type]
    )

    # Raw workspacePath aliases are rejected as a normal authoring route
    # (MoonLadderStudios/MoonMind#4014); an existing workspace needs a
    # server-issued ownership/use grant instead of a bare path.
    with pytest.raises(HarnessPlatformError, match="workspacePath"):
        await materializer.materialize(
            _request({"workspacePath": "/tmp/nowhere"}), plan=object()
        )

    calls: list[list[str]] = []

    async def failing_runner(argv, input_bytes=None):
        calls.append(argv)
        assert input_bytes == b"toktoktoktoktok"
        return 128, "", "fatal: repository not found"

    object.__setattr__(materializer, "_runner", failing_runner)

    async def fake_token(*args, **kwargs):
        return "tok" * 5

    materializer._repository_credentials = _SelectedRepositoryCredentials(fake_token)
    with pytest.raises(HarnessPlatformError, match="clone failed"):
        await materializer.materialize(
            _request(
                {
                    "workspaceLocator": {
                        "kind": "sandbox",
                        "workspaceId": _workspace_id(),
                        "relativePath": "repo",
                    },
                    "repository": "MoonLadderStudios/MoonMind",
                    "branch": "does-not-exist",
                }
            ),
            plan=object(),
        )
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_materializer_retries_transient_clone_dns_failure(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """A transient DNS blip during clone retries instead of failing the run.

    Regression for mm:68d074f1-...-2026-09-22T00:00:00Z, which failed with
    ``Could not resolve host: github.com`` on its first clone attempt.
    """
    import asyncio

    _real_sleep = asyncio.sleep

    async def _no_sleep(_delay: float) -> None:
        await _real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    materializer = OmnigentWorkspaceMaterializer(
        command_runner=None, workspace_root=tmp_path  # type: ignore[arg-type]
    )

    calls: list[list[str]] = []

    async def flaky_runner(argv, input_bytes=None):
        calls.append(argv)
        if input_bytes is not None:
            # First clone attempt hits the observed transient DNS failure.
            if len([c for c in calls if c[0] == "docker"]) == 1:
                return (
                    128,
                    "",
                    "Cloning into '/work/temporal_sandbox/abc/repo'...\n"
                    "fatal: unable to access "
                    "'https://github.com/MoonLadderStudios/MoonMind.git/': "
                    "Could not resolve host: github.com",
                )
            import pathlib

            local = tmp_path / pathlib.Path(argv[-3].removeprefix("/work/"))
            local.mkdir(parents=True, exist_ok=True)
            (local / "README.md").write_text("cloned", encoding="utf-8")
            return 0, "", ""
        return 0, "", ""

    object.__setattr__(materializer, "_runner", flaky_runner)

    async def fake_token(*args, **kwargs):
        return "tok" * 5

    materializer._repository_credentials = _SelectedRepositoryCredentials(fake_token)
    workspace = await materializer.materialize(
        _request(
            {
                "workspaceLocator": {
                    "kind": "sandbox",
                    "workspaceId": _workspace_id(),
                    "relativePath": "repo",
                },
                "repository": "MoonLadderStudios/MoonMind",
                "branch": "main",
            }
        ),
        plan=object(),
        runtime_uid=_CONTROLLED_UID,
        runtime_gid=_CONTROLLED_GID,
    )

    assert workspace["kind"] == "bind"
    # Two clone attempts plus the ownership handoff.
    assert len(calls) == 3
    assert (
        tmp_path / "temporal_sandbox" / _workspace_id() / "repo" / "README.md"
    ).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True])
async def test_materializer_retries_clone_timeout_without_reusing_partial_head(
    tmp_path, monkeypatch, persistent,
):
    import asyncio

    targets = []
    delays = []
    candidate = tmp_path / "temporal_sandbox" / _workspace_id() / "repo"

    async def sleep(seconds):
        delays.append(seconds)

    async def runner(argv, input_bytes=None):
        if input_bytes is None:
            return 0, "", ""
        target = tmp_path / argv[-3].removeprefix("/work/")
        targets.append(target)
        (target / ".git").mkdir(parents=True)
        (target / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        if persistent or len(targets) == 1:
            raise TimeoutError
        # The Docker client died on the first attempt. A late write by
        # that container must never land in the published checkout.
        if targets[0].exists():
            (targets[0] / "late").write_text("incomplete")
        (target / "complete").write_text("ready")
        return 0, "", ""

    async def fake_token():
        return "selected-token"

    monkeypatch.setattr(asyncio, "sleep", sleep)
    materializer = OmnigentWorkspaceMaterializer(
        command_runner=runner, workspace_root=tmp_path,
        repository_credential_service=_SelectedRepositoryCredentials(fake_token),
    )
    request = _request({
        "workspaceLocator": {
            "kind": "sandbox", "workspaceId": _workspace_id(), "relativePath": "repo",
        },
        "repository": "MoonLadderStudios/MoonMind",
        "branch": "main",
    })
    launch = materializer.materialize(
        request, plan=object(), runtime_uid=_CONTROLLED_UID, runtime_gid=_CONTROLLED_GID,
    )
    if persistent:
        with pytest.raises(HarnessPlatformError, match="clone.*timed out"):
            await launch
        assert not candidate.exists()
        assert delays == [2, 4, 8]
    else:
        await launch
        assert (candidate / "complete").read_text() == "ready"
        assert not (candidate / "late").exists()
        assert delays == [2]
    assert len(set(targets)) == len(delays) + 1
    assert all(not target.exists() for target in targets)


@pytest.mark.asyncio
async def test_materializer_retries_clone_interrupted_mid_transfer(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """A clone cut off mid-transfer retries instead of failing the run.

    Regression for a Batch PR Resolver run whose initial clone died with an
    HTTP/2 stream cancel and ``early EOF``. Each retry starts from a fresh target.
    """
    import asyncio
    import pathlib

    _real_sleep = asyncio.sleep

    async def _no_sleep(_delay: float) -> None:
        await _real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    materializer = OmnigentWorkspaceMaterializer(
        command_runner=None, workspace_root=tmp_path  # type: ignore[arg-type]
    )

    calls: list[list[str]] = []

    async def flaky_runner(argv, input_bytes=None):
        calls.append(argv)
        if input_bytes is not None:
            local = tmp_path / pathlib.Path(argv[-3].removeprefix("/work/"))
            if len([c for c in calls if c[0] == "docker"]) == 1:
                # Git creates HEAD before receiving the advertised objects.
                (local / ".git" / "objects").mkdir(parents=True, exist_ok=True)
                (local / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
                return (
                    128,
                    "",
                    "Cloning into '/work/temporal_sandbox/abc/repo'...\n"
                    "error: RPC failed; curl 92 HTTP/2 stream 5 was not closed "
                    "cleanly: CANCEL (err 8)\n"
                    "error: 11862 bytes of body are still expected\n"
                    "fetch-pack: unexpected disconnect while reading sideband packet\n"
                    "fatal: early EOF\n"
                    "fatal: fetch-pack: invalid index-pack output",
                )
            assert not local.exists(), "retry must never reuse the partial clone"
            local.mkdir(parents=True, exist_ok=True)
            (local / "README.md").write_text("cloned", encoding="utf-8")
            return 0, "", ""
        return 0, "", ""

    object.__setattr__(materializer, "_runner", flaky_runner)

    async def fake_token(*args, **kwargs):
        return "tok" * 5

    materializer._repository_credentials = _SelectedRepositoryCredentials(fake_token)
    workspace = await materializer.materialize(
        _request(
            {
                "workspaceLocator": {
                    "kind": "sandbox",
                    "workspaceId": _workspace_id(),
                    "relativePath": "repo",
                },
                "repository": "MoonLadderStudios/MoonMind",
                "branch": "main",
            }
        ),
        plan=object(),
        runtime_uid=_CONTROLLED_UID,
        runtime_gid=_CONTROLLED_GID,
    )

    assert workspace["kind"] == "bind"
    # Two clone attempts plus the ownership handoff.
    assert len(calls) == 3


@pytest.mark.parametrize(
    "stderr",
    [
        "fatal: Authentication failed for 'https://github.com/o/r.git/'",
        "error: RPC failed; HTTP 401 curl 22 The requested URL returned error: 401",
        "fatal: Remote branch does-not-exist not found in upstream origin",
        (
            "fatal: unable to access 'https://github.com/o/r.git/': "
            "SSL certificate problem: unable to get local issuer certificate"
        ),
        "error: RPC failed; curl 60 SSL peer certificate was not OK",
        "error: RPC failed; curl 67 Login denied",
        "error: RPC failed; curl 77 Problem with the SSL CA cert",
    ],
)
def test_clone_failure_classification_keeps_deterministic_errors_fail_closed(
    stderr: str,
):
    from moonmind.omnigent.host_services.workspace import _is_transient_clone_failure

    assert not _is_transient_clone_failure(stderr)


@pytest.mark.asyncio
async def test_materializer_gives_up_after_repeated_transient_clone_failures(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """Persistent DNS failures still fail closed with the original detail."""
    import asyncio

    _real_sleep = asyncio.sleep

    async def _no_sleep(_delay: float) -> None:
        await _real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    materializer = OmnigentWorkspaceMaterializer(
        command_runner=None, workspace_root=tmp_path  # type: ignore[arg-type]
    )

    calls: list[list[str]] = []

    async def always_dns_failure(argv, input_bytes=None):
        calls.append(argv)
        if input_bytes is not None:
            return (
                128,
                "",
                "Cloning into '/work/temporal_sandbox/abc/repo'...\n"
                "fatal: unable to access "
                "'https://github.com/MoonLadderStudios/MoonMind.git/': "
                "Could not resolve host: github.com",
            )
        return 0, "", ""

    object.__setattr__(materializer, "_runner", always_dns_failure)

    async def fake_token(*args, **kwargs):
        return "tok" * 5

    materializer._repository_credentials = _SelectedRepositoryCredentials(fake_token)
    with pytest.raises(HarnessPlatformError, match="Could not resolve host"):
        await materializer.materialize(
            _request(
                {
                    "workspaceLocator": {
                        "kind": "sandbox",
                        "workspaceId": _workspace_id(),
                        "relativePath": "repo",
                    },
                    "repository": "MoonLadderStudios/MoonMind",
                    "branch": "main",
                }
            ),
            plan=object(),
        )
    # Bounded retries: more than one attempt, but not unbounded.
    clone_attempts = len([c for c in calls if c[0] == "docker"])
    assert 2 <= clone_attempts <= 5


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_writer", [False, True])
async def test_materializer_reuses_overlapping_completed_checkout(tmp_path, foreign_writer):
    """Serialize sibling preparations and protect an unexpected destination."""
    import asyncio

    candidate = tmp_path / "temporal_sandbox" / _workspace_id() / "repo"
    calls = []
    cloning = asyncio.Event()
    finish = asyncio.Event()

    async def racing_runner(argv, input_bytes=None):
        calls.append(argv)
        if input_bytes is not None:
            target = tmp_path / argv[-3].removeprefix("/work/")
            (target / ".git").mkdir(parents=True)
            (target / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
            cloning.set()
            await finish.wait()
            (target / "README.md").write_text("ours")
        return 0, "", ""

    async def fake_token():
        return "selected-token"

    materializer = OmnigentWorkspaceMaterializer(
        command_runner=racing_runner, workspace_root=tmp_path,
        repository_credential_service=_SelectedRepositoryCredentials(fake_token),
    )
    request = _request({
        "workspaceLocator": {
            "kind": "sandbox", "workspaceId": _workspace_id(), "relativePath": "repo",
        },
        "repository": "MoonLadderStudios/MoonMind",
        "branch": "main",
    })

    async def prepare():
        return await materializer.materialize(
            request, plan=object(), runtime_uid=_CONTROLLED_UID, runtime_gid=_CONTROLLED_GID,
        )

    first = asyncio.create_task(prepare())
    await asyncio.wait_for(cloning.wait(), timeout=5)
    if foreign_writer:
        (candidate / ".git").mkdir(parents=True, exist_ok=True)
        (candidate / ".git" / "HEAD").write_text("ref: refs/heads/other\n")
        (candidate / "README.md").write_text("theirs")
        finish.set()
        with pytest.raises(HarnessPlatformError, match="destination already exists"):
            await first
        assert (candidate / "README.md").read_text() == "theirs"
        assert (candidate / ".git" / "HEAD").read_text() == "ref: refs/heads/other\n"
    else:
        second = asyncio.create_task(prepare())
        await asyncio.sleep(0)
        finish.set()
        for workspace in await asyncio.gather(first, second):
            assert workspace["kind"] == "bind"
        assert (candidate / "README.md").read_text() == "ours"
        assert (candidate / ".git" / "HEAD").exists()
    # One successful clone and ownership handoff, even for overlapping calls.
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('separate_remaining_work', [False, True])
async def test_historical_remediation_request_materializes_named_evidence_and_reuses_candidate(
    tmp_path, separate_remaining_work,
):
    """Replay the recurring request: gate refs existed only in parameters."""
    workspace = tmp_path / 'temporal_sandbox' / _workspace_id() / 'repo'
    (workspace / '.git' / 'info').mkdir(parents=True)
    (workspace / 'candidate.txt').write_text('uncommitted candidate')
    payloads = {
        'brief': b'issue brief',
        'gate': b'{"verdict":"ADDITIONAL_WORK_NEEDED","remainingWork":["fix"]}',
        'remaining': b'["fix"]',
    }

    class Artifacts:

        async def get_metadata(self, *, artifact_id, access):
            assert access.execution_principal == "workflow:workflow-1"
            return (SimpleNamespace(size_bytes=len(payloads[artifact_id])),
                    [SimpleNamespace(workflow_id='workflow-1')])

        async def read_chunks(self, *, artifact_id, **kwargs):
            assert kwargs["access"].execution_principal == "workflow:workflow-1"
            return SimpleNamespace(), iter((payloads[artifact_id],))

    async def no_clone(*args, **kwargs):
        raise AssertionError('must preserve the existing candidate')

    request = _request({
        'workspaceLocator': {'kind': 'sandbox', 'workspaceId': _workspace_id(),
                             'relativePath': 'repo'},
        'repository': 'MoonLadderStudios/MoonMind', 'branch': 'main',
    })
    request.input_refs = ['artifact://brief']
    request.parameters = {
        'gateResultRef': 'artifact://gate',
        'remainingWorkRef': 'artifact://remaining' if separate_remaining_work else 'artifact://gate',
    }
    materializer = OmnigentWorkspaceMaterializer(
        command_runner=no_clone, workspace_root=tmp_path, artifact_service=Artifacts(),
    )
    # A historical ready workspace may contain only the issue brief. Admission
    # of the current evidence must not depend on replaying a new workflow patch.
    historical = _request(request.workspace_spec)
    historical.input_refs = request.input_refs
    await materializer.materialize(historical, runtime_uid=os.getuid(), runtime_gid=os.getgid())
    for _ in range(2):
        attachment = await materializer.materialize(request, runtime_uid=os.getuid(), runtime_gid=os.getgid())
        paths = attachment['materializedInputPaths']
        assert (workspace / paths['gateResultPath']).read_bytes() == payloads['gate']
        assert (workspace / paths['remainingWorkPath']).read_bytes() == payloads['remaining' if separate_remaining_work else 'gate']
        assert (paths['gateResultPath'] != paths['remainingWorkPath']) is separate_remaining_work
        assert (workspace / 'candidate.txt').read_text() == 'uncommitted candidate'


@pytest.mark.asyncio
async def test_materializer_reuses_packs_only_after_private_clone(tmp_path, monkeypatch):
    from moonmind.omnigent.host_services import git_pack_reuse

    events = []

    class Credentials(_SelectedRepositoryCredentials):
        async def acquire_repository_use(self, **kwargs):
            events.append("admitted")
            acquired = await super().acquire_repository_use(**kwargs)
            acquired.binding = SimpleNamespace(
                endpoint="https://github.com", route_id="id:github#123",
                principal_ref="principal", scope_type="workspace", scope_ref="x",
                connection_id="connection", policy_revision=1, connection_revision=1,
                credential_revision=1, role="source_read", operations=("read",),
            )
            return acquired

    async def fake_token():
        return "fixture-token"

    async def actor():
        return "fixture-owner"

    async def runner(argv, input_bytes=None):
        if input_bytes:
            events.append("cloned")
            local = tmp_path / argv[-3].removeprefix("/work/")
            local.mkdir(parents=True)
            (local / "README.md").write_text("private clone")
            (local / ".git" / "objects").mkdir(parents=True)
            (local / ".git" / "HEAD").write_text("ref: refs/heads/main")
        elif "--network" in argv:
            assert "none" in argv
            events.append("seeded")
            seed = tmp_path / argv[-1].removeprefix("/work/")
            seed.mkdir(mode=0o700)
            (seed / "objects").mkdir()
            (seed / "HEAD").write_text("ref: refs/heads/main")
        return 0, "", ""

    def reuse(reference, checkout):
        assert events == ["admitted", "cloned", "seeded"]
        assert (checkout / "README.md").read_text() == "private clone"
        assert reference.parent == tmp_path / ".moonmind-git-references"
        assert len(reference.name) == 64
        events.append("reuse")
        return git_pack_reuse.PackReuseReceipt()

    monkeypatch.setenv("MOONMIND_GIT_PACK_REUSE", "1")
    monkeypatch.setattr("moonmind.omnigent.host_services.workspace.current_owner_id", actor)
    monkeypatch.setattr(git_pack_reuse, "reuse_git_packs", reuse)
    materializer = OmnigentWorkspaceMaterializer(
        command_runner=runner,
        workspace_root=tmp_path,
        repository_credential_service=Credentials(fake_token),
    )
    await materializer.materialize(
        _request({
            "workspaceLocator": {"kind": "sandbox", "workspaceId": _workspace_id(), "relativePath": "repo"},
            "repository": "owner/repo", "branch": "main",
        }),
        plan=object(), runtime_uid=_CONTROLLED_UID, runtime_gid=_CONTROLLED_GID,
    )
    assert events == ["admitted", "cloned", "seeded", "reuse"]


@pytest.mark.asyncio
async def test_reference_failure_uses_fresh_private_clone_after_same_admission(tmp_path, monkeypatch):
    from moonmind.omnigent.host_services import git_pack_reuse, git_reference_cache
    from contextlib import contextmanager

    events = []

    class Credentials(_SelectedRepositoryCredentials):
        async def acquire_repository_use(self, **kwargs):
            events.append("admitted")
            acquired = await super().acquire_repository_use(**kwargs)
            acquired.binding = SimpleNamespace(
                endpoint="https://github.com", route_id="id:github#123",
                principal_ref="principal", scope_type="workspace", scope_ref="x",
                connection_id="connection", policy_revision=1, connection_revision=1,
                credential_revision=1, role="source_read", operations=("read",),
            )
            return acquired

    async def token():
        return "same-fixture-token"

    async def actor():
        return "owner"

    @contextmanager
    def borrow(cache, scope):
        if events == ["admitted"]:
            events.append("borrow")
            yield True
        else:
            assert events[-1] == "private"
            yield False

    def discard(cache, scope):
        events.append("discard")

    async def runner(argv, input_bytes=None):
        if input_bytes:
            assert input_bytes == b"same-fixture-token"
            target = tmp_path / argv[-3].removeprefix("/work/")
            target.mkdir(parents=True)
            script = argv[argv.index("-ceu")+1]
            if "--reference" in script:
                events.append("failed_reference")
                (target / "README.md").write_text("do not promote")
                return 1, "", "broken cache"
            events.append("private")
            (target / "README.md").write_text("fresh from origin")
        return 0, "", ""

    monkeypatch.setenv("MOONMIND_GIT_PACK_REUSE", "1")
    monkeypatch.setattr("moonmind.omnigent.host_services.workspace.current_owner_id", actor)
    monkeypatch.setattr(git_reference_cache.GitReferenceCache, "borrow", borrow)
    monkeypatch.setattr(git_reference_cache.GitReferenceCache, "discard", discard)
    monkeypatch.setattr(git_pack_reuse, "reuse_git_packs", lambda *args: git_pack_reuse.PackReuseReceipt())
    materializer = OmnigentWorkspaceMaterializer(
        command_runner=runner, workspace_root=tmp_path,
        repository_credential_service=Credentials(token),
    )
    await materializer.materialize(
        _request({"workspaceLocator": {"kind": "sandbox", "workspaceId": _workspace_id(), "relativePath": "repo"},
                  "repository": "owner/repo", "branch": "main"}),
        plan=object(), runtime_uid=_CONTROLLED_UID, runtime_gid=_CONTROLLED_GID,
    )
    assert events == ["admitted", "borrow", "failed_reference", "discard", "private"]
    assert (tmp_path/"temporal_sandbox"/_workspace_id()/"repo"/"README.md").read_text() == "fresh from origin"


@pytest.mark.asyncio
async def test_reference_cache_never_consulted_after_revoked_repository_access(tmp_path, monkeypatch):
    from moonmind.omnigent.host_services import git_reference_cache

    class Revoked(_SelectedRepositoryCredentials):
        async def acquire_repository_use(self, **kwargs):
            raise ValueError("repository access revoked")

    async def no_clone(*args, **kwargs):
        raise AssertionError("revoked repository must not clone")

    def no_lookup(*args, **kwargs):
        raise AssertionError("revoked repository must not consult cache")

    monkeypatch.setenv("MOONMIND_GIT_PACK_REUSE", "1")
    monkeypatch.setattr(git_reference_cache.GitReferenceCache, "borrow", no_lookup)
    materializer = OmnigentWorkspaceMaterializer(
        command_runner=no_clone, workspace_root=tmp_path,
        repository_credential_service=Revoked(no_clone),
    )
    with pytest.raises(ValueError, match="revoked"):
        await materializer.materialize(
            _request({"workspaceLocator": {"kind": "sandbox", "workspaceId": _workspace_id(), "relativePath": "repo"},
                      "repository": "owner/repo", "branch": "main"}),
            plan=object(), runtime_uid=_CONTROLLED_UID, runtime_gid=_CONTROLLED_GID,
        )
