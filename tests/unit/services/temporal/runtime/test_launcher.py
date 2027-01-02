import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from moonmind.auth.github_credentials import ResolvedGitHubCredential
from moonmind.config.settings import settings
from moonmind.schemas.agent_runtime_models import (
    AgentExecutionRequest,
    ManagedRuntimeProfile,
    RuntimeCommandRenderResult,
    resolve_execution_budget,
)
from moonmind.security.execution_fanout_capabilities import (
    ExecutionFanoutCapabilityError,
    verify_execution_fanout_capability,
)
from moonmind.security.mcp_tool_capabilities import verify_mcp_tool_capability
from moonmind.workflows.executions.repository_contract import (
    RepositoryClientEvidence,
    RepositoryClientPolicy,
    RepositoryConnection,
    RepositoryContractError,
    compile_repository_target,
    materialize_resolved_repository_target,
    persist_repository_connection,
)
from moonmind.workflows.temporal.artifacts import ArtifactAccessContext
from moonmind.workflows.temporal.runtime.github_auth_broker import (
    GitHubAuthBrokerManager,
)
from moonmind.workflows.temporal.runtime.launcher import ManagedRuntimeLauncher
from moonmind.workflows.temporal.runtime.lore_repository_adapter import (
    LoreCliReadinessAdapter,
)
from moonmind.workflows.temporal.runtime.store import ManagedRunStore
from tests.helpers.repository_connections import (
    github_app_provider_edge as _app_provider_edge,
)
from tests.helpers.repository_connections import (
    serve_repository_connections as _record_connections,
)


@pytest.fixture
def record_workspace_chown(monkeypatch):
    """Keep existing launch assertions as ownership-intent spies.

    Descriptor traversal itself is covered with real files in test_workspace_paths.
    """
    async def record(self, path):
        await self._run_checked_command("chown", "-R", "app:app", str(path))
    monkeypatch.setattr(ManagedRuntimeLauncher, "_chown_workspace_to_runtime_user", record)

@pytest.fixture(autouse=True)
def _no_recorded_repository_connections(monkeypatch):
    """Unit tests have no database: no connection or GitHub secret is recorded."""

    async def _absent(_connection_ref: str, **_kwargs):
        return None

    async def _no_secret():
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.managed_api_key_resolve."
        "load_repository_connection_for_launch",
        _absent,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.managed_api_key_resolve."
        "load_active_managed_github_secret_slug",
        _no_secret,
    )


def _make_profile(**overrides) -> ManagedRuntimeProfile:
    defaults = dict(
        runtime_id="codex-cli",
        provider_id="openai",
        auth_mode="none",
        credential_source="none",
        runtime_materialization_mode="composite",
        clear_env_keys=[],
        command_template=["codex", "run"],
        default_model="o4-mini",
        default_effort="medium",
        model_tiers=[{"label": "Runtime default"}],
        default_timeout_seconds=3600,
        workspace_mode="tempdir",
        env_overrides={},
    )
    defaults.update(overrides)
    return ManagedRuntimeProfile(**defaults)

def _make_request(**overrides) -> AgentExecutionRequest:
    defaults = dict(
        agent_kind="managed",
        agent_id="agent-1",
        execution_profile_ref="default-managed",
        correlation_id="test-corr-1",
        idempotency_key="run-1",
    )
    defaults.update(overrides)
    return AgentExecutionRequest(**defaults)


@pytest.mark.asyncio
@pytest.mark.parametrize("target_branch", [None, "feature/authored-checkout"])
async def test_work_branch_metadata_does_not_select_the_physical_checkout(
    tmp_path, target_branch
):
    source = tmp_path / "source"
    subprocess.run(["git", "init", "-b", "main", str(source)], check=True, capture_output=True)
    (source / "accepted.txt").write_text("accepted baseline")
    subprocess.run(["git", "-C", str(source), "add", "accepted.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(source), "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-m", "Baseline"],
        check=True, capture_output=True,
    )
    workspace = {"repository": str(source), "startingBranch": "main"}
    if target_branch:
        workspace["targetBranch"] = target_branch
    request = _make_request(
        workspace_spec=workspace,
        parameters={"workBranch": "review-metadata-only", "workBranchId": "refs/heads/review-metadata-only", "workBranchOrigin": "review_mapping"},
    )
    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path / "managed_runs"))
    prepared = await launcher._prepare_workspace_path(
        run_id="native-branch-parity", request=request, workspace_path=None,
    )
    current_branch = subprocess.check_output(["git", "-C", prepared, "branch", "--show-current"], text=True).strip()
    local_heads = subprocess.check_output(["git", "-C", prepared, "show-ref", "--heads"], text=True)
    assert current_branch == (target_branch or "main")
    assert "review-metadata-only" not in local_heads
    assert request.parameters["workBranch"] == "review-metadata-only"


@pytest.mark.asyncio
async def test_prepare_workspace_does_not_select_an_unrelated_checkout(tmp_path):
    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)
    unrelated = tmp_path / "workspaces" / "other-run" / "repo" / ".git"
    unrelated.mkdir(parents=True)

    resolved = await launcher._prepare_workspace(
        run_id="current-run",
        request=_make_request(workspace_spec={}),
        workspace_path=None,
    )

    assert resolved is None
    assert not (tmp_path / "workspaces" / "current-run").exists()


@pytest.mark.asyncio
async def test_prepare_workspace_clones_candidate_and_checks_out_pinned_revision(
    tmp_path,
):
    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)
    head_sha = "1da4e5fed31bb7821999af47c6f04c2865a8c2e5"
    checked_calls: list[tuple[object, ...]] = []
    run_calls: list[tuple[object, ...]] = []

    async def fake_checked(*args, **_kwargs):
        checked_calls.append(args)
        if args[:2] == ("git", "clone"):
            Path(str(args[-1])).mkdir(parents=True)

    async def fake_run(*args, **_kwargs):
        run_calls.append(args)
        if args[-2:] == ("rev-parse", "HEAD"):
            return 0, f"{head_sha}\n", ""
        return 0, "", ""

    launcher._run_checked_command = fake_checked
    launcher._run_command = fake_run
    request = _make_request(
        workspace_spec={
            "repository": "MoonLadderStudios/Tactics",
            "repositoryTarget": {
                "provider": "git",
                "repository": {"name": "MoonLadderStudios/Tactics"},
                "branch": {"name": "feature/remediation"},
                "revision": {"kind": "git_commit", "commitSha": head_sha},
            },
            "resolvedRepositoryTarget": {
                "remoteTipExpectation": {"kind": "read_only"},
                "preparedRevision": {"kind": "git_commit", "commitSha": head_sha},
            },
            "startingBranch": "main",
            "targetBranch": "feature/remediation",
        }
    )

    resolved = await launcher._prepare_workspace_path(
        run_id="pinned-candidate",
        request=request,
        workspace_path=None,
    )

    clone_call = next(call for call in checked_calls if call[:2] == ("git", "clone"))
    assert clone_call[2:5] == ("--branch", "feature/remediation", "--single-branch")
    assert any(
        call[-4:] == ("checkout", "-B", "feature/remediation", head_sha)
        for call in checked_calls
    )
    assert any(call[-2:] == ("checkout", "feature/remediation") for call in run_calls)
    assert resolved == str(
        (tmp_path / "workspaces" / "pinned-candidate" / "repo").resolve()
    )


@pytest.mark.asyncio
async def test_prepare_workspace_trusts_reused_runtime_owned_repository(tmp_path):
    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)
    run_id = "reused-workspace"
    repo_path = (tmp_path / "workspaces" / run_id / "repo").resolve()
    repo_path.mkdir(parents=True)
    head_sha = "49ed3d9af7e54e047a47bc9a0e3be8b8c33284d0"
    checked_calls: list[tuple[object, ...]] = []
    run_calls: list[tuple[object, ...]] = []

    async def fake_checked(*args, **_kwargs):
        checked_calls.append(args)

    async def fake_run(*args, **_kwargs):
        run_calls.append(args)
        return 0, f"{head_sha}\n", ""

    launcher._run_checked_command = fake_checked
    launcher._run_command = fake_run
    request = _make_request(
        workspace_spec={
            "repository": "MoonLadderStudios/MoonMind",
            "targetBranch": "github-issue-implement-moonladderstudios-97b98c29",
            "resolvedRepositoryTarget": {
                "remoteTipExpectation": {"kind": "read_only"},
                "preparedRevision": {
                    "kind": "git_commit",
                    "commitSha": head_sha,
                },
            },
        }
    )

    resolved = await launcher._prepare_workspace_path(
        run_id=run_id,
        request=request,
        workspace_path=None,
    )

    safe_prefix = (
        "git",
        "-c",
        f"safe.directory={repo_path}",
        "-C",
        str(repo_path),
    )
    assert checked_calls == [
        (
            *safe_prefix,
            "checkout",
            "-B",
            "github-issue-implement-moonladderstudios-97b98c29",
            head_sha,
        )
    ]
    assert run_calls == [(*safe_prefix, "rev-parse", "HEAD")]
    assert resolved == str(repo_path)


@pytest.mark.asyncio
async def test_repository_readiness_blocks_before_workspace_mutation(tmp_path):
    store = ManagedRunStore(tmp_path / "managed_runs")
    readiness = AsyncMock(
        side_effect=RepositoryContractError(
            "REPOSITORY_CLIENT_MISMATCH",
            "observed client does not match deployment policy",
        )
    )
    launcher = ManagedRuntimeLauncher(
        store,
        repository_readiness_boundary=readiness,
    )
    request = _make_request(
        workspace_spec={
            "repository": "file:///tmp/readiness-test-repository",
            "repositoryTarget": {
                "provider": "git",
                "connectionRef": "repository-connection:git-default",
                "repository": {"name": "MoonLadderStudios/MoonMind"},
                "branch": {"name": "main"},
            },
        },
        parameters={"publishMode": "pr"},
    )

    with pytest.raises(RepositoryContractError, match="REPOSITORY_CLIENT_MISMATCH"):
        await launcher.launch(
            run_id="readiness-blocked",
            request=request,
            profile=_make_profile(command_template=["echo", "hello"]),
        )

    readiness.assert_awaited_once()
    assert not (tmp_path / "workspaces").exists()


def _repository_readiness_request(
    *, publish_mode: str = "pr", skill_capabilities: list[str] | None = None
) -> AgentExecutionRequest:
    return _make_request(
        workspace_spec={
            "repository": "MoonLadderStudios/MoonMind",
            "repositoryTarget": {
                "provider": "git",
                "connectionRef": "repository-connection:git-default",
                "repository": {"name": "MoonLadderStudios/MoonMind"},
                "branch": {"name": "main"},
            },
        },
        parameters={"publishMode": publish_mode},
        skill={"requiredCapabilities": skill_capabilities or []},
    )


@pytest.mark.asyncio
async def test_default_repository_readiness_requires_deployment_client_policy(tmp_path):
    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path / "managed_runs"))
    launcher._observe_git_client = AsyncMock()

    with pytest.raises(
        RepositoryContractError, match="REPOSITORY_CONNECTION_UNAVAILABLE"
    ):
        await launcher._ensure_repository_ready_for_launch(
            _repository_readiness_request(publish_mode="none"), None
        )

    launcher._observe_git_client.assert_not_awaited()


@pytest.mark.asyncio
async def test_default_repository_readiness_does_not_compare_git_client_identity(
    tmp_path,
):
    """Git is the worker's own client, so a recorded version is not a contract."""

    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(
        store,
        repository_client_policy=RepositoryClientPolicy(
            pinnedVersion="2.46.0",
            toolBundleRef="repository-client:git-system",
            executableSha256="sha256:recorded",
        ),
    )
    observed = RepositoryClientEvidence(
        toolBundleRef="repository-client:git-system",
        clientVersion="2.47.0",
    )
    launcher._observe_git_client = AsyncMock(return_value=observed)
    launcher._observe_git_remote_tip = AsyncMock(return_value="abcdef0123456789")

    with patch(
        "moonmind.auth.github_credentials.resolve_github_credential",
        AsyncMock(return_value=ResolvedGitHubCredential(token="test-token")),
    ):
        resolved = await launcher._ensure_repository_ready_for_launch(
            _repository_readiness_request(publish_mode="none"), None
        )

    assert resolved.client_evidence == observed


@pytest.fixture
def _git_launch_spies(monkeypatch):
    """Record any hash or read of the git executable during a launch."""

    git_executable = shutil.which("git")
    assert git_executable, "these launch tests need git on PATH"
    git_paths = {Path(git_executable), Path(git_executable).resolve()}
    hashes: list[object] = []
    git_reads: list[Path] = []

    class _RecordingHashlib:
        def __getattr__(self, name):
            return getattr(hashlib, name)

        @staticmethod
        def sha256(*args, **kwargs):
            hashes.append(args)
            return hashlib.sha256(*args, **kwargs)

    real_read_bytes = Path.read_bytes

    def _recording_read_bytes(self):
        if self in git_paths or self.resolve() in git_paths:
            git_reads.append(self)
        return real_read_bytes(self)

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.hashlib", _RecordingHashlib()
    )
    monkeypatch.setattr(Path, "read_bytes", _recording_read_bytes)
    return hashes, git_reads


@pytest.mark.asyncio
async def test_launch_readiness_with_git_present_does_not_hash_git(
    tmp_path, monkeypatch, _git_launch_spies
):
    """The launch's own git probe proves git runs without hashing it."""

    from moonmind.workflows.temporal.runtime.launcher import (
        resolve_deployment_git_client_policy,
    )

    hashes, git_reads = _git_launch_spies
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-local-readiness")
    launcher = ManagedRuntimeLauncher(
        ManagedRunStore(tmp_path / "managed_runs"),
        repository_client_policy=resolve_deployment_git_client_policy(),
    )
    launcher._observe_git_remote_tip = AsyncMock(return_value="abcdef0123456789")
    request = _repository_readiness_request(publish_mode="none")

    # The same sequence launch() runs: one selection read, then readiness.
    selected = await launcher._select_request_github_access(request)
    resolved = await launcher._repository_readiness_boundary(request, None, selected)

    installed = subprocess.run(
        ["git", "--version"], check=True, capture_output=True, text=True
    ).stdout
    assert resolved is not None
    assert installed.strip() == f"git version {resolved.client_evidence.client_version}"
    assert resolved.client_evidence.executable_sha256 is None
    assert hashes == []
    assert git_reads == []


def _fake_git_bin(tmp_path: Path, script: str | None) -> Path:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    if script is not None:
        git = bin_dir / "git"
        git.write_text(script)
        git.chmod(0o755)
    return bin_dir


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "diagnostic"),
    [
        (None, "Git executable is unavailable"),
        (
            "#!/bin/sh\necho 'fatal: broken git install' >&2\nexit 3\n",
            "git --version exited 3: fatal: broken git install",
        ),
        # No interpreter line and not a binary: exec fails with ENOEXEC.
        ("not an executable format\n", "could not run"),
    ],
    ids=["missing", "nonzero-exit", "exec-error"],
)
async def test_launch_fails_with_git_diagnostic_when_git_is_missing_or_broken(
    tmp_path, monkeypatch, script, diagnostic
):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    # A resolvable credential lets the launch reach its git readiness check.
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-local-readiness")
    monkeypatch.setenv("PATH", str(_fake_git_bin(tmp_path, script)))
    launcher = ManagedRuntimeLauncher(
        ManagedRunStore(tmp_path / "managed_runs"),
        repository_client_policy=RepositoryClientPolicy(
            pinnedVersion="2.46.0",
            toolBundleRef="repository-client:git-system",
        ),
    )

    with pytest.raises(RepositoryContractError) as raised:
        await launcher.launch(
            run_id="git-not-ready",
            request=_repository_readiness_request(publish_mode="none"),
            profile=_make_profile(command_template=["echo", "hello"]),
        )

    assert raised.value.code == "REPOSITORY_CLIENT_UNAVAILABLE"
    assert diagnostic in str(raised.value)
    assert not (tmp_path / "workspaces").exists()


@pytest.mark.asyncio
async def test_default_repository_readiness_rejects_unknown_skill_capability(tmp_path):
    store = ManagedRunStore(tmp_path / "managed_runs")
    evidence = RepositoryClientEvidence(
        toolBundleRef="repository-client:git-system",
        clientVersion="2.46.0",
        executableSha256="sha256:git",
    )
    launcher = ManagedRuntimeLauncher(
        store,
        repository_client_policy=RepositoryClientPolicy(
            pinnedVersion=evidence.client_version,
            toolBundleRef=evidence.tool_bundle_ref,
            executableSha256=evidence.executable_sha256,
        ),
    )
    launcher._observe_git_client = AsyncMock(return_value=evidence)

    with pytest.raises(RepositoryContractError, match="REPOSITORY_CAPABILITY_UNKNOWN"):
        await launcher._ensure_repository_ready_for_launch(
            _repository_readiness_request(
                publish_mode="none", skill_capabilities=["unknown.repository.tool"]
            ),
            None,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("work_branch_metadata", [
    {},
    {"workBranch": "review-metadata-only", "workBranchId": "refs/heads/review-metadata-only", "workBranchOrigin": " REVIEW_MAPPING "},
])
async def test_default_repository_readiness_returns_exact_resolved_metadata(tmp_path, work_branch_metadata):
    evidence = RepositoryClientEvidence(
        toolBundleRef="repository-client:git-system",
        clientVersion="2.46.0",
        executableSha256="sha256:git",
    )
    launcher = ManagedRuntimeLauncher(
        ManagedRunStore(tmp_path / "managed_runs"),
        repository_client_policy=RepositoryClientPolicy(
            pinnedVersion=evidence.client_version,
            toolBundleRef=evidence.tool_bundle_ref,
            executableSha256=evidence.executable_sha256,
        ),
    )
    launcher._observe_git_client = AsyncMock(return_value=evidence)
    launcher._observe_git_remote_tip = AsyncMock(return_value="abcdef0123456789")
    request = _repository_readiness_request(publish_mode="none")
    request.parameters.update(work_branch_metadata)
    with patch(
        "moonmind.auth.github_credentials.resolve_github_credential",
        AsyncMock(return_value=ResolvedGitHubCredential(token="test-token")),
    ):
        resolved = await launcher._ensure_repository_ready_for_launch(
            request, None
        )
    assert resolved is not None
    assert resolved.prepared_revision.commit_sha == "abcdef0123456789"
    assert resolved.remote_tip_expectation["revision"]["commitSha"] == "abcdef0123456789"
    assert resolved.client_evidence == evidence
    assert resolved.compatible_server_versions == ()
    assert resolved.prepared_branch.name == "main"
    if work_branch_metadata:
        assert resolved.work_branch.name == "review-metadata-only"
        assert resolved.work_branch.id == "refs/heads/review-metadata-only"
        assert resolved.work_branch.origin == "review_mapping"
    else:
        assert resolved.work_branch is None


@pytest.mark.asyncio
async def test_default_repository_readiness_allows_gh_for_read_only_skill(tmp_path):
    evidence = RepositoryClientEvidence(
        toolBundleRef="repository-client:git-system",
        clientVersion="2.46.0",
        executableSha256="sha256:git",
    )
    launcher = ManagedRuntimeLauncher(
        ManagedRunStore(tmp_path / "managed_runs"),
        repository_client_policy=RepositoryClientPolicy(
            pinnedVersion=evidence.client_version,
            toolBundleRef=evidence.tool_bundle_ref,
            executableSha256=evidence.executable_sha256,
        ),
    )
    launcher._observe_git_client = AsyncMock(return_value=evidence)
    launcher._observe_git_remote_tip = AsyncMock(return_value="abcdef0123456789")

    with patch(
        "moonmind.auth.github_credentials.resolve_github_credential",
        AsyncMock(return_value=ResolvedGitHubCredential(token="test-token")),
    ):
        resolved = await launcher._ensure_repository_ready_for_launch(
            _repository_readiness_request(
                publish_mode="none",
                skill_capabilities=["gh"],
            ),
            None,
        )

    assert resolved is not None
    assert resolved.prepared_revision.commit_sha == "abcdef0123456789"
    assert resolved.remote_tip_expectation["kind"] == "must_equal"


@pytest.mark.asyncio
async def test_default_repository_readiness_defers_execution_fanout_to_runtime(
    tmp_path,
):
    """Replay mm:91c47b8e at the repository-to-runtime readiness handoff."""

    evidence = RepositoryClientEvidence(
        toolBundleRef="repository-client:git-system",
        clientVersion="2.46.0",
        executableSha256="sha256:git",
    )
    launcher = ManagedRuntimeLauncher(
        ManagedRunStore(tmp_path / "managed_runs"),
        repository_client_policy=RepositoryClientPolicy(
            pinnedVersion=evidence.client_version,
            toolBundleRef=evidence.tool_bundle_ref,
            executableSha256=evidence.executable_sha256,
        ),
    )
    launcher._observe_git_client = AsyncMock(return_value=evidence)
    launcher._observe_git_remote_tip = AsyncMock(return_value="abcdef0123456789")

    with patch(
        "moonmind.auth.github_credentials.resolve_github_credential",
        AsyncMock(return_value=ResolvedGitHubCredential(token="test-token")),
    ):
        resolved = await launcher._ensure_repository_ready_for_launch(
            _repository_readiness_request(
                publish_mode="none",
                skill_capabilities=["gh", "execution.fanout"],
            ),
            None,
        )

    assert resolved is not None
    assert resolved.prepared_revision.commit_sha == "abcdef0123456789"


@pytest.mark.asyncio
async def test_default_repository_readiness_rejects_unresolved_gh_credential(
    tmp_path,
):
    evidence = RepositoryClientEvidence(
        toolBundleRef="repository-client:git-system",
        clientVersion="2.46.0",
        executableSha256="sha256:git",
    )
    launcher = ManagedRuntimeLauncher(
        ManagedRunStore(tmp_path / "managed_runs"),
        repository_client_policy=RepositoryClientPolicy(
            pinnedVersion=evidence.client_version,
            toolBundleRef=evidence.tool_bundle_ref,
            executableSha256=evidence.executable_sha256,
        ),
    )
    launcher._observe_git_client = AsyncMock(return_value=evidence)
    launcher._observe_git_remote_tip = AsyncMock(return_value="abcdef0123456789")

    with patch(
        "moonmind.auth.github_credentials.resolve_github_credential",
        AsyncMock(
            return_value=ResolvedGitHubCredential(
                diagnostic="GitHub auth is unavailable for the repository."
            )
        ),
    ):
        with pytest.raises(
            RepositoryContractError, match="REPOSITORY_CREDENTIAL_UNAVAILABLE"
        ):
            await launcher._ensure_repository_ready_for_launch(
                _repository_readiness_request(
                    publish_mode="none",
                    skill_capabilities=["gh"],
                ),
                None,
            )

    launcher._observe_git_remote_tip.assert_not_awaited()


@pytest.mark.asyncio
async def test_lore_readiness_uses_policy_owned_adapter_and_preserves_exact_identity(
    tmp_path,
):
    evidence = RepositoryClientEvidence(
        toolBundleRef="tool-bundle:lore-1.2.3",
        clientVersion="1.2.3",
        executableSha256="sha256:lore",
        serverVersion="2026.08",
    )
    target_payload = {
        "provider": "lore",
        "connectionRef": "repository-connection:tactics",
        "repository": {"name": "tactics-id"},
        "branch": {"name": "Main"},
        "revision": {
            "kind": "lore_revision",
            "revisionSignature": "lore-revision-123",
        },
    }
    adapter = AsyncMock(
        return_value=materialize_resolved_repository_target(
            compile_repository_target(target_payload),
            observed_revision="lore-revision-123",
            evidence=evidence,
            client_policy=RepositoryClientPolicy(
                pinnedVersion="1.2.3",
                compatibleServerVersions=("2026.08",),
                toolBundleRef="tool-bundle:lore-1.2.3",
                executableSha256="sha256:lore",
            ),
            repository_id="lore-repository-uuid",
            branch_id="branch-id-main",
        )
    )
    launcher = ManagedRuntimeLauncher(
        ManagedRunStore(tmp_path / "managed_runs"),
        lore_repository_readiness_adapter=adapter,
    )
    request = _make_request(
        workspace_spec={
            "repository": "tactics-id",
            "repositoryTarget": target_payload,
        },
        parameters={"publishMode": "none"},
    )

    resolved = await launcher._ensure_repository_ready_for_launch(request, None)

    assert resolved is not None
    assert resolved.repository.id == "lore-repository-uuid"
    assert resolved.prepared_revision.revision_signature == "lore-revision-123"
    assert resolved.remote_tip_expectation == {"kind": "read_only"}
    assert resolved.compatible_server_versions == ("2026.08",)
    adapter.assert_awaited_once()


@pytest.mark.asyncio
async def test_portable_lore_adapter_validates_connection_and_exact_cli_evidence(
    tmp_path,
):
    executable = tmp_path / "lore"
    executable.write_bytes(b"fake-lore-client")
    executable.chmod(0o755)
    digest = hashlib.sha256(executable.read_bytes()).hexdigest()
    connection = RepositoryConnection.model_validate(
        {
            "schemaVersion": "moonmind.repository-connection.v1",
            "id": "repository-connection:tactics",
            "provider": "lore",
            "displayName": "Tactics Lore",
            "endpointRef": "lore-endpoint:tactics",
            "allowedRepositoryIds": ["lore-repository-uuid"],
            "allowedOperations": ["read"],
            "clientPolicy": {
                "pinnedVersion": "1.2.3",
                "compatibleServerVersions": ["2026.08"],
                "toolBundleRef": "tool-bundle:lore-1.2.3",
                "executableSha256": f"sha256:{digest}",
            },
            "credential": {
                "source": "secret_ref",
                "credentialRef": {"provider": "env", "key": "LORE_TOKEN"},
            },
        }
    )
    connections_dir = tmp_path / "connections"
    persist_repository_connection(connection, connections_dir / "tactics.json")
    adapter = LoreCliReadinessAdapter(
        connections_dir=connections_dir,
        executable=str(executable),
        tool_bundle_ref="tool-bundle:lore-1.2.3",
    )
    adapter._run = AsyncMock(
        side_effect=[
            (0, "lore 1.2.3\n", ""),
            (
                0,
                json.dumps(
                    {
                        "repositoryId": "lore-repository-uuid",
                        "repositoryName": "tactics",
                        "branchId": "branch-main-id",
                        "branchName": "Main",
                        "revisionSignature": "lore-revision-123",
                        "serverVersion": "2026.08",
                    }
                ),
                "",
            ),
        ]
    )
    target = compile_repository_target(
        {
            "provider": "lore",
            "connectionRef": connection.id,
            "repository": {"name": "tactics"},
            "branch": {"name": "Main"},
        }
    )

    resolved = await adapter(
        target,
        _make_request(parameters={"publishMode": "none"}),
    )

    assert resolved.repository.id == "lore-repository-uuid"
    assert resolved.prepared_branch.id == "branch-main-id"
    assert resolved.prepared_revision.revision_signature == "lore-revision-123"
    assert resolved.client_evidence.server_version == "2026.08"


@pytest.mark.asyncio
async def test_lore_without_configured_adapter_has_structured_readiness_failure(
    tmp_path,
):
    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path / "managed_runs"))
    request = _make_request(
        workspace_spec={
            "repository": "tactics-id",
            "repositoryTarget": {
                "provider": "lore",
                "connectionRef": "repository-connection:tactics",
                "repository": {"name": "tactics-id"},
                "branch": {"name": "Main"},
            },
        },
        parameters={"publishMode": "none"},
    )

    with pytest.raises(RepositoryContractError, match="LORE_CONNECTION_NOT_READY"):
        await launcher._ensure_repository_ready_for_launch(request, None)


@pytest.mark.asyncio
async def test_default_repository_readiness_rejects_unready_known_capability(tmp_path):
    evidence = RepositoryClientEvidence(
        toolBundleRef="repository-client:git-system",
        clientVersion="2.46.0",
        executableSha256="sha256:git",
    )
    launcher = ManagedRuntimeLauncher(
        ManagedRunStore(tmp_path / "managed_runs"),
        repository_client_policy=RepositoryClientPolicy(
            pinnedVersion=evidence.client_version,
            toolBundleRef=evidence.tool_bundle_ref,
            executableSha256=evidence.executable_sha256,
        ),
    )
    launcher._observe_git_client = AsyncMock(return_value=evidence)

    with pytest.raises(RepositoryContractError, match="REPOSITORY_CAPABILITY_UNREADY"):
        await launcher._ensure_repository_ready_for_launch(
            _repository_readiness_request(
                publish_mode="none", skill_capabilities=["repo.write"]
            ),
            None,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("tips", [[None], ["aaaa", "bbbb"]])
async def test_default_repository_readiness_rejects_missing_or_changed_remote_tip(
    tmp_path, tips
):
    store = ManagedRunStore(tmp_path / "managed_runs")
    evidence = RepositoryClientEvidence(
        toolBundleRef="repository-client:git-system",
        clientVersion="2.46.0",
        executableSha256="sha256:git",
    )
    launcher = ManagedRuntimeLauncher(
        store,
        repository_client_policy=RepositoryClientPolicy(
            pinnedVersion=evidence.client_version,
            toolBundleRef=evidence.tool_bundle_ref,
            executableSha256=evidence.executable_sha256,
        ),
    )
    launcher._observe_git_client = AsyncMock(return_value=evidence)
    launcher._observe_git_remote_tip = AsyncMock(side_effect=tips)

    with patch(
        "moonmind.auth.github_credentials.resolve_github_credential",
        AsyncMock(return_value=ResolvedGitHubCredential(token="test-token")),
    ):
        with pytest.raises(
            RepositoryContractError, match="REPOSITORY_REMOTE_TIP_MISMATCH"
        ):
            await launcher._ensure_repository_ready_for_launch(
                _repository_readiness_request(), None
            )


@pytest.mark.asyncio
async def test_default_repository_readiness_rejects_changed_pinned_branch_tip(
    tmp_path,
):
    evidence = RepositoryClientEvidence(
        toolBundleRef="repository-client:git-system",
        clientVersion="2.46.0",
        executableSha256="sha256:git",
    )
    launcher = ManagedRuntimeLauncher(
        ManagedRunStore(tmp_path / "managed_runs"),
        repository_client_policy=RepositoryClientPolicy(
            pinnedVersion=evidence.client_version,
            toolBundleRef=evidence.tool_bundle_ref,
            executableSha256=evidence.executable_sha256,
        ),
    )
    launcher._observe_git_client = AsyncMock(return_value=evidence)
    launcher._observe_git_remote_tip = AsyncMock(
        return_value="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    )
    request = _repository_readiness_request()
    request.workspace_spec["repositoryTarget"]["revision"] = {
        "kind": "git_commit",
        "commitSha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    }

    with pytest.raises(
        RepositoryContractError,
        match="remote branch tip does not match the verifier-pinned revision",
    ):
        await launcher._ensure_repository_ready_for_launch(request, None)

    launcher._observe_git_remote_tip.assert_awaited_once()


@pytest.mark.asyncio
async def test_launch_records_model_tier_resolution_with_runtime_effort_status(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    class _RecorderLogStreamer:
        def __init__(self) -> None:
            self.emissions: list[dict[str, object]] = []

        def emit_system_annotation(self, **kwargs: object) -> None:
            self.emissions.append(kwargs)

    class _FakeProcess:
        pid = 1175
        returncode = 0
        stdout = asyncio.StreamReader()
        stderr = asyncio.StreamReader()

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    log_streamer = _RecorderLogStreamer()
    launcher = ManagedRuntimeLauncher(
        ManagedRunStore(tmp_path / "managed_runs"), log_streamer=log_streamer
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    admission_resolution = {
        "providerProfileId": "admission-profile",
        "requestedModelTier": 3,
        "effectiveModelTier": 1,
        "tierLabel": "Admission",
        "fallbackReason": "requested_tier_above_configured_range",
        "resolvedModel": "stale-model",
        "resolvedEffort": "low",
        "modelSource": "requested_tier",
        "effortSource": "requested_tier",
        "effortApplicationStatus": "unknown",
        "previewMismatch": False,
    }
    launch_profile = _make_profile(
        runtime_id="codex_cli",
        profile_id="launch-profile",
        model_tiers=[
            {"label": "Standard", "model": "gpt-5-mini", "effort": "medium"},
            {"label": "Implementation", "model": "gpt-5.5", "effort": "high"},
        ],
        default_model_tier=2,
    )

    await launcher.launch(
        run_id="run-tier-resolution",
        request=_make_request(
            instruction_ref="Implement the issue",
            parameters={"modelTierResolution": admission_resolution},
        ),
        profile=launch_profile,
        workspace_path=str(workspace),
    )

    emission = next(
        item
        for item in log_streamer.emissions
        if item.get("annotation_type") == "model_tier_resolution"
    )
    recorded = emission["metadata"]["modelTierResolution"]
    assert recorded == {
        "providerProfileId": "launch-profile",
        "requestedModelTier": None,
        "effectiveModelTier": 2,
        "tierLabel": "Implementation",
        "fallbackReason": "profile_default_tier",
        "resolvedModel": "gpt-5.5",
        "resolvedEffort": "high",
        "modelSource": "profile_default_tier",
        "effortSource": "profile_default_tier",
        "effortApplicationStatus": "not_supported",
        "previewMismatch": False,
    }
    assert admission_resolution["effortApplicationStatus"] == "unknown"


@pytest.mark.asyncio
async def test_launch_resolves_raw_model_tier_and_emits_after_spool_reset(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    events: list[str] = []

    class _RecorderLogStreamer:
        def emit_system_annotation(self, **kwargs: object) -> None:
            if kwargs.get("annotation_type") == "model_tier_resolution":
                events.append("emit")
                recorded = kwargs["metadata"]["modelTierResolution"]
                assert recorded["requestedModelTier"] == 2
                assert recorded["resolvedModel"] == "gpt-tier-2"
                assert recorded["effortApplicationStatus"] == "not_supported"
                assert recorded["previewMismatch"] is True

    class _FakeProcess:
        pid = 1175
        returncode = 0
        stdout = asyncio.StreamReader()
        stderr = asyncio.StreamReader()

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    launcher = ManagedRuntimeLauncher(
        ManagedRunStore(tmp_path / "managed_runs"),
        log_streamer=_RecorderLogStreamer(),
    )
    monkeypatch.setattr(
        launcher,
        "_reset_live_log_spool",
        lambda _workspace_path: events.append("reset"),
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    await launcher.launch(
        run_id="run-raw-tier",
        request=_make_request(
            instruction_ref="Implement the issue",
            parameters={
                "modelTier": 2,
                "tierFallback": "clamp",
                "tierPreview": {
                    "profileId": "codex-profile",
                    "profileVersion": 6,
                    "model": "gpt-tier-2",
                    "effort": "xhigh",
                },
            },
        ),
        profile=_make_profile(
            runtime_id="codex_cli",
            profile_id="codex-profile",
            profile_version=7,
            model_tiers=[
                {"label": "Fast", "model": "gpt-tier-1", "effort": "medium"},
                {"label": "Deep", "model": "gpt-tier-2", "effort": "xhigh"},
            ],
        ),
        workspace_path=str(workspace),
    )

    assert events == ["reset", "emit"]


def test_compact_model_tier_resolution_bounds_profile_controlled_strings():
    compact = ManagedRuntimeLauncher._compact_model_tier_resolution(
        {
            "tierLabel": "x" * 9000,
            "resolvedModel": "gpt-5.5",
            "providerControlledExtra": "y" * 9000,
        }
    )

    assert len(compact["tierLabel"]) == 1024
    assert compact["resolvedModel"] == "gpt-5.5"
    assert compact["truncatedFields"] == ["tierLabel"]
    assert "providerControlledExtra" not in compact

@pytest.mark.asyncio
async def test_claude_workspace_trust_config_merges_existing_projects(tmp_path):
    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)
    config_dir = tmp_path / "home" / ".claude"
    config_file = tmp_path / "home" / ".claude.json"
    workspace = tmp_path / "workspaces" / "mm:trust-run" / "repo"
    workspace.mkdir(parents=True)
    existing_workspace = tmp_path / "workspaces" / "existing" / "repo"
    existing_workspace.mkdir(parents=True)
    config_file.parent.mkdir(parents=True)
    config_file.write_text(
        json.dumps(
            {
                "version": 1,
                "theme": "dark",
                "projects": {
                    str(existing_workspace.resolve()): {"custom": "kept"},
                },
            }
        ),
        encoding="utf-8",
    )

    await launcher._ensure_claude_workspace_trust_config(
        config_dir=config_dir,
        config_file=config_file,
        workspace_path=str(workspace),
        run_as_user=None,
    )

    config = json.loads(config_file.read_text(encoding="utf-8"))
    assert config["theme"] == "dark"
    assert config["projects"][str(existing_workspace.resolve())]["custom"] == "kept"
    assert (
        config["projects"][str(workspace.resolve())]["hasTrustDialogAccepted"]
        is True
    )

@pytest.mark.asyncio
async def test_claude_workspace_trust_config_resets_invalid_json(tmp_path):
    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)
    config_dir = tmp_path / "home" / ".claude"
    config_file = tmp_path / "home" / ".claude.json"
    workspace = tmp_path / "workspaces" / "trust-run" / "repo"
    workspace.mkdir(parents=True)
    config_file.parent.mkdir(parents=True)
    config_file.write_text("{not-json", encoding="utf-8")

    await launcher._ensure_claude_workspace_trust_config(
        config_dir=config_dir,
        config_file=config_file,
        workspace_path=str(workspace),
        run_as_user=None,
    )

    config = json.loads(config_file.read_text(encoding="utf-8"))
    assert config["version"] == 1
    assert (
        config["projects"][str(workspace.resolve())]["hasTrustDialogAccepted"]
        is True
    )

@pytest.mark.asyncio
async def test_claude_workspace_trust_config_resets_non_object_sections(tmp_path):
    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)
    config_dir = tmp_path / "home" / ".claude"
    config_file = tmp_path / "home" / ".claude.json"
    workspace = tmp_path / "workspaces" / "trust-run" / "repo"
    workspace.mkdir(parents=True)
    config_file.parent.mkdir(parents=True)
    config_file.write_text(
        json.dumps(
            {
                "version": 1,
                "projects": {
                    str(workspace.resolve()): ["not", "an", "object"],
                    "other": {"kept": True},
                },
            }
        ),
        encoding="utf-8",
    )

    await launcher._ensure_claude_workspace_trust_config(
        config_dir=config_dir,
        config_file=config_file,
        workspace_path=str(workspace),
        run_as_user=None,
    )

    config = json.loads(config_file.read_text(encoding="utf-8"))
    assert config["projects"]["other"]["kept"] is True
    assert (
        config["projects"][str(workspace.resolve())]["hasTrustDialogAccepted"]
        is True
    )

@pytest.mark.asyncio
async def test_run_checked_command_redacts_auth_paths(tmp_path, monkeypatch):
    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)

    class _FakeProcess:
        returncode = 1

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b"/home/app/.claude.json token=raw-secret failed"

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    with pytest.raises(RuntimeError) as exc_info:
        await launcher._run_checked_command("python3", "/home/app/.claude.json")

    message = str(exc_info.value)
    assert "/home/app/.claude.json" not in message
    assert "[REDACTED_AUTH_PATH]" in message
    assert "token=[REDACTED]" in message

def test_build_command_default():
    store = ManagedRunStore("/tmp/test-store")
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile()
    request = _make_request()

    cmd = launcher.build_command(profile, request)
    assert cmd[:2] == ["codex", "run"]
    assert "--model" in cmd
    assert "o4-mini" in cmd
    assert "--effort" in cmd
    assert "medium" in cmd

def test_build_command_with_request_overrides():
    store = ManagedRunStore("/tmp/test-store")
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile()
    request = _make_request(parameters={"model": "o3", "effort": "high"})

    cmd = launcher.build_command(profile, request)
    assert "o3" in cmd
    assert "high" in cmd

def test_build_command_with_instruction_ref():
    store = ManagedRunStore("/tmp/test-store")
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile()
    request = _make_request(instruction_ref="instr-ref-1")

    cmd = launcher.build_command(profile, request)
    assert "--prompt" in cmd
    assert "instr-ref-1" in cmd

def test_build_command_codex_cli():
    """Codex CLI uses `codex exec -m MODEL [PROMPT]` — no --effort or --prompt flags."""
    store = ManagedRunStore("/tmp/test-store")
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(
        runtime_id="codex_cli",
        command_template=["codex", "exec"],
        default_model="gpt-5.3-codex",
        default_effort="high",
    )
    request = _make_request(
        instruction_ref="Fix the bug",
        parameters={"model": "o3"},
    )

    cmd = launcher.build_command(profile, request)
    assert cmd[:2] == ["codex", "exec"]
    assert "-m" in cmd
    assert "o3" in cmd
    # Codex does not support --effort or --model (long form)
    assert "--effort" not in cmd
    assert "--model" not in cmd
    # Prompt is positional, not via --prompt
    assert "--prompt" not in cmd
    assert "Fix the bug" in cmd

def test_normalize_clone_branch_strips_remote_tracking_refs():
    assert ManagedRuntimeLauncher._normalize_clone_branch("origin/main") == "main"
    assert (
        ManagedRuntimeLauncher._normalize_clone_branch("refs/remotes/origin/main")
        == "main"
    )
    assert (
        ManagedRuntimeLauncher._normalize_clone_branch("refs/remotes/origin/origin/main")
        == "main"
    )
    assert (
        ManagedRuntimeLauncher._normalize_clone_branch("refs/heads/origin/main")
        == "main"
    )
    assert ManagedRuntimeLauncher._normalize_clone_branch("refs/heads/main") == "main"
    assert (
        ManagedRuntimeLauncher._normalize_clone_branch("feature/origin/main")
        == "feature/origin/main"
    )

def test_apply_runtime_command_rendering_raises_before_launch_on_failure():
    store = ManagedRunStore("/tmp/test-store")
    launcher = ManagedRuntimeLauncher(store)
    request = _make_request(instruction_ref="/review\nCheck this.")

    class FailingStrategy:
        runtime_id = "codex_cli"

        def render_runtime_command(self, request):
            return RuntimeCommandRenderResult(
                status="failed",
                failureReason="runtime_command_render_failed",
                diagnostics={"message": "token=REDACTED"},
            )

    with pytest.raises(RuntimeError, match="runtime_command_render_failed"):
        launcher._apply_runtime_command_rendering(
            request=request,
            strategy=FailingStrategy(),
        )

def test_apply_runtime_command_rendering_redacts_diagnostics(monkeypatch):
    monkeypatch.setenv("MOONMIND_RUNTIME_RENDER_TOKEN", "render-secret-value")
    store = ManagedRunStore("/tmp/test-store")
    launcher = ManagedRuntimeLauncher(store)
    request = _make_request(instruction_ref="/review\nCheck this.")

    class DiagnosticStrategy:
        runtime_id = "codex_cli"

        def render_runtime_command(self, request):
            return RuntimeCommandRenderResult(
                status="ok",
                renderMode="prompt_prefix",
                renderedInstruction="/review\nCheck this.",
                diagnostics={"message": "saw render-secret-value"},
            )

    launcher._apply_runtime_command_rendering(
        request=request,
        strategy=DiagnosticStrategy(),
    )

    render_metadata = request.parameters["metadata"]["moonmind"]["runtimeCommandRender"]
    assert render_metadata["diagnostics"]["message"] == "saw ***"
    assert "render-secret-value" not in str(render_metadata)

def test_assert_profile_launch_ready_accepts_connected_enum_auth_state():
    from api_service.db.models import ProviderProfileAuthState

    profile = _make_profile(
        enabled=True,
        authState=ProviderProfileAuthState.CONNECTED,
        disabledReason=None,
    )

    ManagedRuntimeLauncher._assert_profile_launch_ready(profile)


def test_assert_profile_launch_ready_rejects_default_tier_above_range():
    profile = _make_profile(
        profile_id="persisted-invalid-default-tier",
        model_tiers=[{"label": "Only tier"}],
        default_model_tier=2,
    )

    with pytest.raises(
        RuntimeError,
        match="default_model_tier must be within configured model_tiers",
    ):
        ManagedRuntimeLauncher._assert_profile_launch_ready(profile)


def test_assert_profile_launch_ready_preserves_tierless_legacy_activity_payload():
    profile = _make_profile(
        profile_id="in-flight-tierless-profile",
        model_tiers=[],
    )

    ManagedRuntimeLauncher._assert_profile_launch_ready(
        profile,
        require_model_tiers=False,
    )


def test_apply_resolved_tier_policy_merges_defaults_and_records_codex_effort_status():
    from moonmind.workflows.temporal.runtime.strategies.codex_cli import (
        CodexCliStrategy,
    )

    profile = _make_profile(
        runtime_id="codex_cli",
        enabled=True,
        authState="connected",
        disabledReason=None,
        model_tiers=[
            {
                "label": "Implementation",
                "model": "gpt-tier-model",
                "effort": "xhigh",
                "parameters": {"temperature": 0, "output_format": "strict_json"},
            }
        ],
        default_model_tier=1,
    )
    request = _make_request(
        parameters={"modelTier": 1, "temperature": 0.5},
    )

    ManagedRuntimeLauncher._apply_resolved_tier_policy(
        request=request,
        profile=profile,
        strategy=CodexCliStrategy(),
    )

    assert request.parameters["model"] == "gpt-tier-model"
    assert request.parameters["effort"] == "xhigh"
    assert request.parameters["temperature"] == 0.5
    assert request.parameters["output_format"] == "strict_json"
    resolution = request.parameters["metadata"]["moonmind"]["modelEffortResolution"]
    assert resolution["effectiveModelTier"] == 1
    assert resolution["effortApplicationStatus"] == "not_supported"


def test_apply_resolved_tier_policy_preserves_original_tier_intent():
    profile = _make_profile(
        runtime_id="codex_cli",
        enabled=True,
        authState="connected",
        disabledReason=None,
        model_tiers=[
            {
                "model": "tier-model",
                "parameters": {"output_format": "strict_json"},
            }
        ],
        default_model_tier=1,
    )
    request = _make_request(
        parameters={
            "model": "tier-model",
            "requestedModel": None,
            "modelTier": 1,
        },
    )

    ManagedRuntimeLauncher._apply_resolved_tier_policy(
        request=request,
        profile=profile,
        strategy=None,
    )

    assert request.parameters["output_format"] == "strict_json"
    resolution = request.parameters["metadata"]["moonmind"]["modelEffortResolution"]
    assert resolution["effectiveModelTier"] == 1


def test_apply_resolved_tier_policy_replaces_stale_admission_resolution():
    profile = _make_profile(
        profile_id="codex-current",
        profile_version=22,
        runtime_id="codex_cli",
        enabled=True,
        authState="connected",
        disabledReason=None,
        model_tiers=[
            {
                "label": "Current",
                "model": "current-model",
                "effort": "xhigh",
            }
        ],
        default_model_tier=1,
    )
    request = _make_request(
        parameters={
            "modelTier": 1,
            "model": "stale-model",
            "effort": "low",
            "tierPreview": {
                "profileId": "codex-current",
                "profileVersion": 22,
                "model": "current-model",
                "effort": "xhigh",
            },
            "modelTierResolution": {
                "providerProfileId": "codex-old",
                "resolvedModel": "stale-model",
                "resolvedEffort": "low",
                "effortSource": "requested_tier",
                "previewMismatch": True,
            },
        }
    )

    ManagedRuntimeLauncher._apply_resolved_tier_policy(
        request=request,
        profile=profile,
        strategy=None,
    )

    assert request.parameters["model"] == "current-model"
    assert request.parameters["effort"] == "xhigh"
    assert request.parameters["modelTierResolution"] == {
        **request.parameters["metadata"]["moonmind"]["modelEffortResolution"],
        "providerProfileId": "codex-current",
    }
    assert request.parameters["modelTierResolution"]["previewMismatch"] is False


@pytest.mark.parametrize(
    ("parameters", "expected_requested_tier", "expected_fallback_reason"),
    [
        ({}, None, "profile_default_tier"),
        ({"modelTier": 2}, 2, None),
    ],
)
def test_apply_resolved_tier_policy_shapes_omitted_and_explicit_default_tiers(
    parameters,
    expected_requested_tier,
    expected_fallback_reason,
):
    profile = _make_profile(
        runtime_id="codex_cli",
        enabled=True,
        authState="connected",
        disabledReason=None,
        model_tiers=[
            {
                "label": "Standard",
                "model": "tier-1-model",
                "effort": "medium",
                "parameters": {"output_format": "text"},
            },
            {
                "label": "Implementation",
                "model": "tier-2-model",
                "effort": "high",
                "parameters": {"output_format": "strict_json"},
            },
        ],
        default_model_tier=2,
    )
    request = _make_request(parameters=parameters)

    ManagedRuntimeLauncher._apply_resolved_tier_policy(
        request=request,
        profile=profile,
        strategy=None,
    )

    assert request.parameters["model"] == "tier-2-model"
    assert request.parameters["effort"] == "high"
    assert request.parameters["output_format"] == "strict_json"
    resolution = request.parameters["metadata"]["moonmind"]["modelEffortResolution"]
    assert resolution["requestedModelTier"] == expected_requested_tier
    assert resolution["effectiveModelTier"] == 2
    assert resolution["fallbackReason"] == expected_fallback_reason
    assert resolution["resolvedModel"] == "tier-2-model"
    assert resolution["resolvedEffort"] == "high"
    assert request.parameters["modelTierResolution"] == {
        **resolution,
        "providerProfileId": profile.profile_id,
    }


def test_apply_resolved_tier_policy_keeps_the_admitted_automatic_family_model():
    """A catalog change after admission must not rewrite accepted work."""
    from moonmind.provider_profiles.model_families import (
        first_party_family_tier_template,
    )

    tiers, default_tier = first_party_family_tier_template("claude_code", "anthropic")
    profile = _make_profile(
        profile_id="claude_anthropic_oauth",
        runtime_id="claude_code",
        provider_id="anthropic",
        default_model=None,
        default_effort=None,
        enabled=True,
        authState="connected",
        disabledReason=None,
        model_tiers=tiers,
        default_model_tier=default_tier,
    )
    admitted = {
        "providerProfileId": "claude_anthropic_oauth",
        "effectiveModelTier": 2,
        "resolvedModel": "claude-opus-5-1",
        "resolvedEffort": "medium",
        "effortSource": "profile_default_tier",
        "modelSource": "profile_default_tier",
        "modelFamily": "opus",
        "modelMode": "automatic",
        "familyResolutionStatus": "resolved",
    }
    request = _make_request(parameters={"modelTierResolution": dict(admitted)})

    ManagedRuntimeLauncher._apply_resolved_tier_policy(
        request=request,
        profile=profile,
        strategy=None,
    )

    assert request.parameters["model"] == "claude-opus-5-1"
    assert request.parameters["effort"] == "medium"
    resolution = request.parameters["modelTierResolution"]
    assert resolution["modelFamily"] == "opus"
    assert resolution["modelMode"] == "automatic"
    assert resolution["familyResolutionSource"] == "admitted_selection"


@pytest.mark.parametrize(
    "profile_overrides",
    [
        {},
        # An account alias keyed by the tier model is not authored selection.
        {"model_overrides": {"claude-opus-5-5": "claude-haiku-5-5"}},
        # A first-party profile's env model cannot drop the accepted --model.
        {"env_overrides": {"ANTHROPIC_MODEL": "claude-haiku-5-5"}},
    ],
)
def test_claude_omitted_model_launches_the_default_tier_two_with_medium(
    profile_overrides,
):
    from moonmind.provider_profiles.model_families import (
        first_party_family_tier_template,
    )
    from moonmind.workflows.temporal.runtime.strategies.claude_code import (
        ClaudeCodeStrategy,
    )

    tiers, default_tier = first_party_family_tier_template("claude_code", "anthropic")
    profile = _make_profile(
        profile_id="claude_anthropic_oauth",
        runtime_id="claude_code",
        provider_id="anthropic",
        command_template=["claude"],
        default_model=None,
        default_effort=None,
        enabled=True,
        authState="connected",
        disabledReason=None,
        model_tiers=tiers,
        default_model_tier=default_tier,
        **profile_overrides,
    )
    request = _make_request(parameters={"runtime": {}}, instruction_ref="Go")
    strategy = ClaudeCodeStrategy()

    ManagedRuntimeLauncher._apply_resolved_tier_policy(
        request=request, profile=profile, strategy=strategy
    )
    command = strategy.build_command(profile, request)

    assert command[:5] == ["claude", "--model", "claude-opus-5-5", "--effort", "medium"]
    resolution = request.parameters["modelTierResolution"]
    assert resolution["modelSource"] == "profile_default_tier"
    assert resolution["effectiveModelTier"] == 2
    assert resolution["effortApplicationStatus"] == "applied"


def test_claude_compatible_provider_env_model_still_owns_the_model_flag():
    from moonmind.workflows.temporal.runtime.strategies.claude_code import (
        ClaudeCodeStrategy,
    )

    profile = _make_profile(
        runtime_id="claude_code",
        provider_id="minimax",
        command_template=["claude"],
        default_model="MiniMax-M2.7",
        env_overrides={"ANTHROPIC_MODEL": "MiniMax-M2.7"},
    )
    request = _make_request(parameters={"model": "MiniMax-M2.7"}, instruction_ref="Go")

    assert "--model" not in ClaudeCodeStrategy().build_command(profile, request)


def test_codex_suppressed_native_default_keeps_the_default_tier_two_model():
    from moonmind.provider_profiles.model_families import (
        first_party_family_tier_template,
    )
    from moonmind.workflows.temporal.runtime.strategies.codex_cli import (
        CodexCliStrategy,
    )

    tiers, default_tier = first_party_family_tier_template("codex_cli", "openai")
    profile = _make_profile(
        profile_id="codex_openai_oauth",
        runtime_id="codex_cli",
        provider_id="openai",
        command_template=["codex", "exec"],
        # Equal to the tier model, the case the suppression rule once omitted.
        default_model="gpt-6.1-sol",
        default_effort=None,
        enabled=True,
        authState="connected",
        disabledReason=None,
        model_tiers=tiers,
        default_model_tier=default_tier,
        command_behavior={"suppress_default_model_flag": True},
        model_overrides={"gpt-6.1-sol": "gpt-6-luna"},
    )
    request = _make_request(parameters={"runtime": {}}, instruction_ref="Go")
    strategy = CodexCliStrategy()

    ManagedRuntimeLauncher._apply_resolved_tier_policy(
        request=request, profile=profile, strategy=strategy
    )

    assert strategy.build_command(profile, request) == [
        "codex",
        "exec",
        "-m",
        "gpt-6.1-sol",
        "Go",
    ]
    assert request.parameters["effort"] == "medium"
    resolution = request.parameters["modelTierResolution"]
    assert resolution["modelSource"] == "profile_default_tier"
    # The direct Codex CLI command has no effort flag; never claim delivery.
    assert resolution["effortApplicationStatus"] == "not_supported"


def test_apply_resolved_tier_policy_initializes_missing_parameters():
    profile = _make_profile(
        runtime_id="codex_cli",
        enabled=True,
        authState="connected",
        disabledReason=None,
    )
    request = _make_request(parameters={})
    request.parameters = None

    ManagedRuntimeLauncher._apply_resolved_tier_policy(
        request=request,
        profile=profile,
        strategy=None,
    )

    assert isinstance(request.parameters, dict)
    assert "modelEffortResolution" in request.parameters["metadata"]["moonmind"]

def test_build_command_per_runtime():
    store = ManagedRunStore("/tmp/test-store")
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(
        runtime_id="custom-cli",
        command_template=["python", "-m", "myagent"],
        default_model=None,
        default_effort=None,
    )
    request = _make_request()

    cmd = launcher.build_command(profile, request)
    assert cmd[:3] == ["python", "-m", "myagent"]
    # No model/effort flags since both are None and no request overrides
    assert "--model" not in cmd
    assert "--effort" not in cmd

@pytest.mark.asyncio
async def test_launch_spawns_process(tmp_path, monkeypatch):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(command_template=["echo", "hello"])
    request = _make_request()

    record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-1", request=request, profile=profile
    )
    await process.wait()

    assert record.run_id == "run-1"
    assert record.pid == process.pid
    assert record.status == "launching"

    loaded = store.load("run-1")
    assert loaded is not None
    assert loaded.pid == process.pid

@pytest.mark.asyncio
async def test_launch_keeps_workflow_id_none_as_null(tmp_path, monkeypatch):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(command_template=["echo", "hello"])
    request = _make_request()

    record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-none-workflow",
        workflow_id=None,
        request=request,
        profile=profile,
    )
    await process.wait()

    assert record.workflow_id is None
    loaded = store.load("run-none-workflow")
    assert loaded is not None
    assert loaded.workflow_id is None

@pytest.mark.asyncio
async def test_launch_injects_secret_passthrough_env_keys(tmp_path, monkeypatch):
    """A profile-declared GITHUB_TOKEN passthrough is an explicit choice (#4023)."""

    monkeypatch.setenv("GITHUB_TOKEN", "ghp-runtime")
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)

    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    profile = _make_profile(
        command_template=["echo", "hello"],
        env_overrides={"MM_SAFE": "1"},
        passthrough_env_keys=["GITHUB_TOKEN"],
    )
    request = _make_request()

    class _FakeProcess:
        def __init__(self, pid: int = 777) -> None:
            self.pid = pid
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_env: dict[str, str] = {}

    async def _fake_create_subprocess_exec(*_args, **kwargs):
        env = kwargs.get("env")
        if isinstance(env, dict):
            captured_env.update(env)
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-passthrough-1", request=request, profile=profile
    )
    await process.wait()

    assert captured_env["MM_SAFE"] == "1"
    assert captured_env["GITHUB_TOKEN"] == "ghp-runtime"

@pytest.mark.asyncio
@pytest.mark.parametrize("admitted", [False, True])
async def test_launch_gives_an_unconfigured_deployment_a_commit_identity(
    tmp_path, monkeypatch, admitted
):
    """Commit-capable runs must not depend on optional identity settings.

    Without ``MOONMIND_GIT_USER_*`` the runtime had no author, so ``git
    commit`` failed and remediation Skills stopped as blocked. The launch
    resolves the same identity Omnigent workspaces use.
    """
    from moonmind.config.settings import settings
    from moonmind.omnigent.git_identity import (
        DEFAULT_GIT_USER_EMAIL,
        DEFAULT_GIT_USER_NAME,
    )
    from tests.helpers.publication_identity import recorded_publication_identity

    identity = {"name": "Admitted", "email": "admitted@example.invalid"}
    recorded_publication_identity(monkeypatch, identity if admitted else None)

    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    for key in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(settings.workflow, "git_user_name", None)
    monkeypatch.setattr(settings.workflow, "git_user_email", None)
    if admitted:
        monkeypatch.setattr(settings.workflow, "git_user_name", "Changed")
        monkeypatch.setattr(settings.workflow, "git_user_email", "changed@example.invalid")
    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path))

    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    class _FakeProcess:
        pid = 778
        returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_env: dict[str, str] = {}

    async def _fake_create_subprocess_exec(*_args, **kwargs):
        env = kwargs.get("env")
        if isinstance(env, dict):
            captured_env.update(env)
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-identity-1",
        request=_make_request(),
        profile=_make_profile(
            command_template=["echo", "hello"],
            env_overrides={"GIT_AUTHOR_NAME": "Spoofed"} if admitted else {},
        ),
    )
    await process.wait()

    assert captured_env["GIT_AUTHOR_NAME"] == (identity["name"] if admitted else DEFAULT_GIT_USER_NAME)
    assert captured_env["GIT_COMMITTER_NAME"] == (identity["name"] if admitted else DEFAULT_GIT_USER_NAME)
    assert captured_env["GIT_AUTHOR_EMAIL"] == (identity["email"] if admitted else DEFAULT_GIT_USER_EMAIL)
    assert captured_env["GIT_COMMITTER_EMAIL"] == (identity["email"] if admitted else DEFAULT_GIT_USER_EMAIL)


@pytest.mark.asyncio
async def test_launch_seeds_github_git_auth_before_initial_clone(
    tmp_path, monkeypatch
):
    token = "ghp_private_clone_token"
    store_root = tmp_path / "store"
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(store_root))
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example")
    # The unrecorded default connection derives from the deployment declaration.
    monkeypatch.setenv("GITHUB_TOKEN", token)

    class _FakeProcess:
        pid = 779
        returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return _FakeProcess()

    clone_envs: list[dict[str, str]] = []
    clone_commands: list[tuple[object, ...]] = []

    async def _fake_run_checked_command(self, *cmd, **kwargs):
        if cmd[:2] == ("git", "clone"):
            clone_commands.append(cmd)
            env = kwargs.get("env")
            assert isinstance(env, dict)
            clone_envs.append(dict(env))
            repo_path = Path(cmd[-1])
            (repo_path / ".git").mkdir(parents=True)
            (repo_path / ".git" / "config").write_text(
                "[core]\n\trepositoryformatversion = 0\n",
                encoding="utf-8",
            )

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.ManagedRuntimeLauncher._run_checked_command",
        _fake_run_checked_command,
    )

    store = ManagedRunStore(store_root)
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(command_template=["echo", "hello"])
    request = _make_request(
        workspace_spec={
            "repository": "MoonLadderStudios/Tactics",
            "startingBranch": "main",
        }
    )

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-private-clone",
        request=request,
        profile=profile,
    )
    await process.wait()
    await launcher.cleanup_run_support("run-private-clone")

    assert len(clone_commands) == 1
    assert token not in " ".join(str(part) for part in clone_commands[0])
    clone_env = clone_envs[0]
    assert clone_env["GITHUB_TOKEN"] == token
    assert clone_env["GIT_TERMINAL_PROMPT"] == "0"
    assert clone_env["GIT_CONFIG_KEY_0"] == "credential.https://github.com.helper"
    assert clone_env["GIT_CONFIG_VALUE_0"] == ""
    assert clone_env["GIT_CONFIG_KEY_1"] == "credential.https://github.com.helper"
    assert clone_env["HTTPS_PROXY"] == "http://proxy.example"
    assert "$GITHUB_TOKEN" in clone_env["GIT_CONFIG_VALUE_1"]
    assert token not in clone_env["GIT_CONFIG_VALUE_1"]


@pytest.mark.asyncio
async def test_repository_workspace_is_stable_across_child_run_ids(
    tmp_path, monkeypatch
):
    store_root = tmp_path / "store"

    class _FakeProcess:
        pid = 780
        returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return _FakeProcess()

    clone_commands: list[tuple[object, ...]] = []

    async def _fake_run_checked_command(self, *cmd, **kwargs):
        if cmd[:2] == ("git", "clone"):
            clone_commands.append(cmd)
            repo_path = Path(cmd[-1])
            (repo_path / ".git").mkdir(parents=True)
            (repo_path / "specs").mkdir()
            (repo_path / "specs" / "from-first-step.txt").write_text(
                "created by specify",
                encoding="utf-8",
            )

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.ManagedRuntimeLauncher._run_checked_command",
        _fake_run_checked_command,
    )

    store = ManagedRunStore(store_root)
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(command_template=["echo", "hello"])
    request = _make_request(
        correlation_id="mm:6641526e-f65b-45a4-bfd9-5b8c14530206",
        workspace_spec={
            "repository": "MoonLadderStudios/Tactics",
            "startingBranch": "main",
        },
    )

    _record1, process1, _cleanup1, _deferred_cleanup1 = await launcher.launch(
        run_id="child-run-specify",
        request=request,
        profile=profile,
    )
    await process1.wait()
    _record2, process2, _cleanup2, _deferred_cleanup2 = await launcher.launch(
        run_id="child-run-plan",
        request=request,
        profile=profile,
    )
    await process2.wait()

    expected_repo = (
        store_root.parent
        / "workspaces"
        / "mm:6641526e-f65b-45a4-bfd9-5b8c14530206"
        / "repo"
    )
    assert len(clone_commands) == 1
    assert Path(clone_commands[0][-1]) == expected_repo
    assert (expected_repo / "specs" / "from-first-step.txt").read_text(
        encoding="utf-8"
    ) == "created by specify"


def test_repository_workspace_ownership_root_uses_shared_workspace_key(
    tmp_path,
) -> None:
    store = ManagedRunStore(tmp_path / "store")
    launcher = ManagedRuntimeLauncher(store)
    repo_path = (
        tmp_path
        / "workspaces"
        / "mm:6641526e-f65b-45a4-bfd9-5b8c14530206"
        / "repo"
    )
    repo_path.mkdir(parents=True)

    ownership_root = launcher._resolve_workspace_ownership_root(
        resolved_workspace_path=str(repo_path),
        run_id="child-run-plan",
    )

    assert ownership_root == str(repo_path.parent.resolve())


def test_source_uses_github_https_includes_www_variant() -> None:
    assert ManagedRuntimeLauncher._source_uses_github_https(
        "https://www.github.com/MoonLadderStudios/Tactics.git"
    )
    assert ManagedRuntimeLauncher._source_uses_github_https(
        "http://www.github.com/MoonLadderStudios/Tactics.git"
    )

@pytest.mark.asyncio
async def test_launch_registers_generated_support_dir_for_cleanup(tmp_path, monkeypatch):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)

    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    class _FakeProcess:
        def __init__(self, pid: int = 778) -> None:
            self.pid = pid
            self.returncode = 0
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    profile = _make_profile(
        runtime_id="codex_cli",
        command_template=["codex", "exec"],
        secret_refs={"provider_api_key": "env://OPENROUTER_API_KEY"},
        env_template={"OPENROUTER_API_KEY": {"from_secret_ref": "provider_api_key"}},
        file_templates=[
            {
                "path": "{{runtime_support_dir}}/codex-home/config.toml",
                "format": "toml",
                "mergeStrategy": "replace",
                "contentTemplate": {"model_provider": "openrouter"},
            }
        ],
        home_path_overrides={"CODEX_HOME": "{{runtime_support_dir}}/codex-home"},
    )
    request = _make_request()

    _record, process, cleanup_paths, _deferred_cleanup = await launcher.launch(
        run_id="run-support-dir-cleanup",
        request=request,
        profile=profile,
    )
    await process.wait()

    cleanup_path_set = set(cleanup_paths)
    support_dirs = [
        Path(path)
        for path in cleanup_path_set
        if Path(path).name.startswith("mm_profile_support_")
    ]

    assert len(support_dirs) == 1
    support_dir = support_dirs[0]
    assert support_dir.exists()
    assert str(support_dir / "codex-home" / "config.toml") in cleanup_path_set

@pytest.mark.asyncio
async def test_launch_cleans_materialized_support_files_on_render_failure(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")

    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(
        runtime_id="codex_cli",
        command_template=["codex", "exec"],
        secret_refs={"provider_api_key": "env://OPENROUTER_API_KEY"},
        env_template={"OPENROUTER_API_KEY": {"from_secret_ref": "provider_api_key"}},
        file_templates=[
            {
                "path": "{{runtime_support_dir}}/codex-home/config.toml",
                "format": "toml",
                "mergeStrategy": "replace",
                "contentTemplate": {"model_provider": "openrouter"},
            }
        ],
        home_path_overrides={"CODEX_HOME": "{{runtime_support_dir}}/codex-home"},
    )
    request = _make_request(
        instruction_ref="/future-command\nMalformed command.",
        runtime_command={
            "kind": "slash_command",
            "source": "leading_slash",
            "sourcePath": "objective.instructions",
            "command": "future-command",
            "rawCommand": "/future-command",
            "args": "",
            "instructionBody": "Malformed command.",
            "detectionStatus": "detected",
            "hintStatus": "opaque",
            "recognitionMode": "runtime_passthrough",
            "renderMode": "materialized_command",
            "requiresRuntimeRecognition": True,
            "materializedCommand": {
                "path": ".claude/commands/future-command.md",
                "invocation": "/project:future-command",
            },
        },
    )

    with pytest.raises(RuntimeError, match="runtime_command_render_failed"):
        await launcher.launch(
            run_id="run-render-failure-cleanup",
            request=request,
            profile=profile,
            workspace_path=workspace,
        )

    support_root = tmp_path / ".moonmind"
    assert not any(support_root.glob("mm_profile_support_*"))

@pytest.mark.asyncio
async def test_launch_builds_codex_command_after_workspace_preparation(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    monkeypatch.setenv("RAG_ENABLED", "1")
    # Vector-free defaults (#4115): this RAG-available path under test opts
    # in explicitly.
    monkeypatch.setenv("QDRANT_ENABLED", "1")
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    monkeypatch.delenv("MOONMIND_RETRIEVAL_URL", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    workspace = tmp_path / "workspace"
    workspace.mkdir()


    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    class _FakeProcess:
        def __init__(self, pid: int = 889) -> None:
            self.pid = pid
            self.returncode = 0
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_args: tuple[object, ...] = ()

    async def _fake_create_subprocess_exec(*args, **_kwargs):
        nonlocal captured_args
        captured_args = args
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    profile = _make_profile(
        runtime_id="codex_cli",
        command_template=["codex", "exec"],
        default_model="qwen/qwen3.6-plus",
    )
    request = _make_request(instruction_ref="Do work")

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-codex-note",
        request=request,
        profile=profile,
        workspace_path=workspace,
    )
    await process.wait()

    assert captured_args[:2] == ("codex", "exec")
    prompt_arg = next(arg for arg in captured_args if isinstance(arg, str) and "Managed Codex CLI note:" in arg)
    assert "MoonMind retrieval capability:" in prompt_arg
    # MoonLadderStudios/MoonMind#4192 retired native retrieval: the managed
    # note reports the retired state and advertises no retrieval command.
    assert "native_retrieval_retired" in prompt_arg
    assert "moonmind rag search" not in prompt_arg

@pytest.mark.asyncio
async def test_launch_uses_run_scoped_env_for_retrieval_capability_note(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    monkeypatch.setenv("RAG_ENABLED", "1")
    monkeypatch.setenv("GOOGLE_API_KEY", "process-key")
    monkeypatch.delenv("MOONMIND_RETRIEVAL_URL", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    workspace = tmp_path / "workspace-run-env"
    workspace.mkdir()


    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    class _FakeProcess:
        def __init__(self, pid: int = 890) -> None:
            self.pid = pid
            self.returncode = 0
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_args: tuple[object, ...] = ()

    async def _fake_create_subprocess_exec(*args, **_kwargs):
        nonlocal captured_args
        captured_args = args
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    profile = _make_profile(
        runtime_id="codex_cli",
        command_template=["codex", "exec"],
        default_model="qwen/qwen3.6-plus",
        env_overrides={"RAG_ENABLED": "0"},
    )
    request = _make_request(instruction_ref="Do work")

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-codex-note-env",
        request=request,
        profile=profile,
        workspace_path=workspace,
    )
    await process.wait()

    prompt_arg = next(arg for arg in captured_args if isinstance(arg, str) and "Managed Codex CLI note:" in arg)
    assert "MoonMind retrieval capability:" in prompt_arg
    assert "native_retrieval_retired" in prompt_arg
    assert "moonmind rag search" not in prompt_arg


@pytest.mark.asyncio
async def test_launch_hides_retrieval_capability_when_gateway_auth_is_unavailable(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    monkeypatch.delenv("RAG_ENABLED", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("MOONMIND_RETRIEVAL_URL", raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    workspace = tmp_path / "workspace-gateway-env"
    workspace.mkdir()


    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    class _FakeProcess:
        def __init__(self, pid: int = 891) -> None:
            self.pid = pid
            self.returncode = 0
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_args: tuple[object, ...] = ()

    async def _fake_create_subprocess_exec(*args, **_kwargs):
        nonlocal captured_args
        captured_args = args
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    profile = _make_profile(
        runtime_id="codex_cli",
        command_template=["codex", "exec"],
        default_model="qwen/qwen3.6-plus",
        env_overrides={
            "RAG_ENABLED": "1",
            "MOONMIND_RETRIEVAL_URL": "http://gateway:7777",
        },
    )
    request = _make_request(instruction_ref="Do work")

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-codex-note-gateway",
        request=request,
        profile=profile,
        workspace_path=workspace,
    )
    await process.wait()

    prompt_arg = next(arg for arg in captured_args if isinstance(arg, str) and "Managed Codex CLI note:" in arg)
    assert "MoonMind retrieval capability:" in prompt_arg
    assert "native_retrieval_retired" in prompt_arg
    assert "moonmind rag search" not in prompt_arg


@pytest.mark.asyncio
async def test_launch_enables_gateway_retrieval_capability_with_scoped_token(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    monkeypatch.setenv("MOONMIND_RETRIEVAL_TOKEN", "scoped-token")
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    workspace = tmp_path / "workspace-gateway-token-env"
    workspace.mkdir()


    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    class _FakeProcess:
        def __init__(self, pid: int = 891) -> None:
            self.pid = pid
            self.returncode = 0
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_args: tuple[object, ...] = ()

    async def _fake_create_subprocess_exec(*args, **_kwargs):
        nonlocal captured_args
        captured_args = args
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    profile = _make_profile(
        runtime_id="codex_cli",
        command_template=["codex", "exec"],
        default_model="qwen/qwen3.6-plus",
        env_overrides={
            "RAG_ENABLED": "1",
            "MOONMIND_RETRIEVAL_URL": "http://gateway:7777",
        },
    )
    request = _make_request(instruction_ref="Do work")

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-codex-note-gateway-token",
        request=request,
        profile=profile,
        workspace_path=workspace,
    )
    await process.wait()

    prompt_arg = next(
        arg
        for arg in captured_args
        if isinstance(arg, str) and "Managed Codex CLI note:" in arg
    )
    assert "MoonMind retrieval capability:" in prompt_arg
    # MoonLadderStudios/MoonMind#4192 retired native retrieval: no retrieval
    # command is advertised and no enabled capability is claimed.
    assert "moonmind rag search" not in prompt_arg
    assert "native_retrieval_retired" in prompt_arg

@pytest.mark.asyncio
async def test_launch_resets_stale_live_log_spool(tmp_path, monkeypatch):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    spool_path = workspace / "live_streams.spool"
    spool_path.write_text("stale prior run output\n", encoding="utf-8")

    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    class _FakeProcess:
        def __init__(self, pid: int = 888) -> None:
            self.pid = pid
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    profile = _make_profile(command_template=["echo", "hello"])
    request = _make_request()

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-reset-spool",
        request=request,
        profile=profile,
        workspace_path=workspace,
    )
    await process.wait()

    assert not spool_path.exists()

def test_persist_gh_config_writes_broker_helpers_without_plaintext_token(tmp_path):
    env = {"GITHUB_TOKEN": "ghp_testtoken123", "PATH": "/usr/bin"}
    ManagedRuntimeLauncher._persist_gh_config(
        env,
        str(tmp_path),
        github_socket_path="/tmp/github-auth.sock",
        real_gh_path="/usr/bin/gh",
    )
    gh_wrapper = tmp_path / ".moonmind" / "bin" / "gh"
    git_helper = tmp_path / ".moonmind" / "bin" / "git-credential-moonmind"
    gitconfig = tmp_path / ".moonmind" / "gitconfig"
    assert gh_wrapper.exists()
    assert git_helper.exists()
    assert gitconfig.exists()
    assert env["GIT_CONFIG_GLOBAL"] == str(gitconfig)
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["PATH"].startswith(str(tmp_path / ".moonmind" / "bin"))
    assert "GH_CONFIG_DIR" not in env
    assert (gh_wrapper.stat().st_mode & 0o777) == 0o700
    assert (git_helper.stat().st_mode & 0o777) == 0o700
    gitconfig_text = gitconfig.read_text(encoding="utf-8")
    assert "[safe]" in gitconfig_text
    assert "[credential]" in gitconfig_text
    assert f'\tdirectory = "{tmp_path.resolve()}"' in gitconfig_text
    assert "ghp_testtoken123" not in gh_wrapper.read_text(encoding="utf-8")
    assert "ghp_testtoken123" not in git_helper.read_text(encoding="utf-8")
    assert "ghp_testtoken123" not in gitconfig_text
    assert "from moonmind" not in gh_wrapper.read_text(encoding="utf-8")
    assert "from moonmind" not in git_helper.read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("broker_state", ["missing", "refusing"])
@pytest.mark.parametrize(
    "arguments, local_version",
    [
        (["--version"], True),
        (["version"], True),
        (["auth", "token", "--hostname", "github.com"], False),
        (["api", "/user", "--version"], False),
    ],
)
async def test_persisted_gh_wrapper_version_needs_no_repository_auth(
    tmp_path, broker_state, arguments, local_version
):
    real_gh = shutil.which("gh")
    if real_gh is None:
        pytest.skip("requires real gh")

    model_auth = tmp_path / "home" / ".codex" / "auth.json"
    model_auth.parent.mkdir(parents=True)
    model_auth.write_text('{"model_oauth": "independent-model-auth"}')
    original_model_auth = model_auth.read_bytes()
    environment = {
        "HOME": str(model_auth.parent.parent),
        "PATH": os.environ["PATH"],
        "GH_TOKEN": "ambient-token-A",
        "GITHUB_TOKEN": "stale-token-A",
        "GH_CONFIG_DIR": str(tmp_path / "gh-config"),
    }
    broker = GitHubAuthBrokerManager()
    renewals = []

    async def refuse_renewal():
        renewals.append("requested")
        raise RuntimeError("selected repository authority refused")

    # Keep the real Unix socket below the platform's path-length limit.
    with tempfile.TemporaryDirectory(prefix="mm-gh-version-") as socket_dir:
        socket_path = str(Path(socket_dir) / "github.sock")
        try:
            if broker_state == "refusing":
                await broker.start(
                    run_id=tmp_path.name,
                    socket_path=socket_path,
                    token="expired-selected-token-B",
                    expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
                    renew=refuse_renewal,
                )
            ManagedRuntimeLauncher._persist_gh_config(
                environment,
                str(tmp_path),
                github_socket_path=socket_path,
                real_gh_path=real_gh,
            )
            result = await asyncio.to_thread(
                subprocess.run,
                ["gh", *arguments],
                cwd=tmp_path,
                env=environment,
                capture_output=True,
                timeout=10,
            )
            if local_version:
                direct = subprocess.run(
                    [real_gh, *arguments],
                    env=environment,
                    capture_output=True,
                    timeout=10,
                    check=True,
                )
                assert result.returncode == 0, result.stderr.decode()
                assert result.stdout == direct.stdout
                assert renewals == []
            else:
                assert result.returncode != 0
                assert b"ambient-token-A" not in result.stdout + result.stderr
                assert b"stale-token-A" not in result.stdout + result.stderr
                if broker_state == "refusing":
                    assert b"selected repository authority refused" in result.stderr
                    assert renewals == ["requested"]
            assert environment["HOME"] == str(model_auth.parent.parent)
            assert model_auth.read_bytes() == original_model_auth
        finally:
            await broker.stop(tmp_path.name)


def test_persist_gh_config_bash_env_restores_wrappers_and_keeps_declared_bash_env(
    tmp_path,
):
    declared = tmp_path / "declared_bash_env.sh"
    declared.write_text("DECLARED_RAN=yes\nPATH=/usr/bin:/bin\n")
    env = {"PATH": "/usr/bin:/bin", "BASH_ENV": str(declared)}
    ManagedRuntimeLauncher._persist_gh_config(
        env,
        str(tmp_path),
        github_socket_path="/tmp/github-auth.sock",
        real_gh_path="/usr/bin/gh",
    )

    assert env["BASH_ENV"] == str(tmp_path / ".moonmind" / "bash_env.sh")
    nested = subprocess.run(
        ["bash", "-c", 'echo "$DECLARED_RAN"; command -v gh'],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert nested.stdout.splitlines() == [
        "yes",
        str(tmp_path / ".moonmind" / "bin" / "gh"),
    ]


def test_persist_gh_config_writes_safe_directory_without_token(tmp_path):
    env = {"PATH": "/usr/bin"}
    ManagedRuntimeLauncher._persist_gh_config(env, str(tmp_path))
    gitconfig = tmp_path / ".moonmind" / "gitconfig"
    assert gitconfig.exists()
    assert "[safe]" in gitconfig.read_text(encoding="utf-8")
    assert f'\tdirectory = "{tmp_path.resolve()}"' in gitconfig.read_text(
        encoding="utf-8"
    )
    assert "GH_CONFIG_DIR" not in env
    assert env["GIT_CONFIG_GLOBAL"] == str(gitconfig)
    assert "[credential]" not in gitconfig.read_text(encoding="utf-8")

def test_persist_gh_config_skips_without_workspace():
    env = {"PATH": "/usr/bin"}
    ManagedRuntimeLauncher._persist_gh_config(env, None)
    assert "GH_CONFIG_DIR" not in env
    assert "GIT_CONFIG_GLOBAL" not in env

def test_build_github_socket_path_stays_short_for_long_workspace_paths(tmp_path):
    support_root = tmp_path / ("nested-" * 12) / ("workspace-" * 8)
    socket_path = ManagedRuntimeLauncher._build_github_socket_path(
        run_id="run-github-secret-ref-1",
        support_root=str(support_root),
    )
    path = Path(socket_path)

    assert len(socket_path.encode("utf-8")) < 80
    assert str(support_root) not in socket_path
    assert path.name == "github.sock"
    assert path.parent.parent == Path("/tmp") / "mm-gh"
    assert len(path.parent.name) == 16

def test_persist_gh_config_uses_support_root_for_repo_workspace(tmp_path):
    run_root = tmp_path / "run-1"
    repo_root = run_root / "repo"
    git_dir = repo_root / ".git"
    git_dir.mkdir(parents=True)
    git_config = git_dir / "config"
    git_config.write_text(
        "[core]\n\trepositoryformatversion = 0\n",
        encoding="utf-8",
    )

    env = {"PATH": "/usr/bin"}
    ManagedRuntimeLauncher._persist_gh_config(
        env,
        str(repo_root),
        support_root=str(run_root),
        github_socket_path="/tmp/github-auth.sock",
        real_gh_path="/usr/bin/gh",
    )

    gh_wrapper = run_root / ".moonmind" / "bin" / "gh"
    git_helper = run_root / ".moonmind" / "bin" / "git-credential-moonmind"
    gitconfig = run_root / ".moonmind" / "gitconfig"
    assert gh_wrapper.exists()
    assert git_helper.exists()
    assert gitconfig.exists()
    assert not (repo_root / ".moonmind").exists()
    assert env["GIT_CONFIG_GLOBAL"] == str(gitconfig)
    assert env["PATH"].startswith(str(run_root / ".moonmind" / "bin"))

    updated_config = git_config.read_text()
    assert str(git_helper) in updated_config
    assert f'\tdirectory = "{repo_root.resolve()}"' in gitconfig.read_text(
        encoding="utf-8"
    )

def test_persist_gh_config_writes_git_credential_helper(tmp_path):
    """When a .git/config exists, _persist_gh_config injects a broker helper."""
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    git_config = git_dir / "config"
    git_config.write_text(
        "[core]\n\trepositoryformatversion = 0\n",
        encoding="utf-8",
    )

    env = {"PATH": "/usr/bin"}
    ManagedRuntimeLauncher._persist_gh_config(
        env,
        str(tmp_path),
        github_socket_path="/tmp/github-auth.sock",
    )

    git_helper = tmp_path / ".moonmind" / "bin" / "git-credential-moonmind"
    assert git_helper.exists()
    assert (git_helper.stat().st_mode & 0o777) == 0o700

    # .git/config should have the credential helper section
    updated_config = git_config.read_text()
    assert "# moonmind-credential-helper" in updated_config
    assert "[credential]" in updated_config
    assert str(git_helper) in updated_config

def test_persist_gh_config_git_credential_idempotent(tmp_path):
    """Calling _persist_gh_config twice should not duplicate the credential section."""
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    git_config = git_dir / "config"
    git_config.write_text("[core]\n\tbare = false\n", encoding="utf-8")

    env = {"PATH": "/usr/bin"}
    ManagedRuntimeLauncher._persist_gh_config(
        env,
        str(tmp_path),
        github_socket_path="/tmp/github-auth.sock",
    )
    ManagedRuntimeLauncher._persist_gh_config(
        env,
        str(tmp_path),
        github_socket_path="/tmp/github-auth.sock",
    )

    updated_config = git_config.read_text()
    assert updated_config.count("# moonmind-credential-helper") == 1
    assert updated_config.count("[credential]") == 1

def test_persist_gh_config_skips_git_cred_without_git_dir(tmp_path):
    """When no .git/config exists, global git config still carries the helper."""
    env = {"PATH": "/usr/bin"}
    ManagedRuntimeLauncher._persist_gh_config(
        env,
        str(tmp_path),
        github_socket_path="/tmp/github-auth.sock",
    )

    assert (tmp_path / ".moonmind" / "bin" / "git-credential-moonmind").exists()
    gitconfig = tmp_path / ".moonmind" / "gitconfig"
    assert "[credential]" in gitconfig.read_text(encoding="utf-8")

def test_persist_gh_config_quotes_helper_path_when_store_has_spaces(tmp_path):
    run_root = tmp_path / "run root"
    git_dir = run_root / "repo" / ".git"
    git_dir.mkdir(parents=True)
    git_config = git_dir / "config"
    git_config.write_text("[core]\n\tbare = false\n", encoding="utf-8")

    env = {"PATH": "/usr/bin"}
    ManagedRuntimeLauncher._persist_gh_config(
        env,
        str(run_root / "repo"),
        support_root=str(run_root),
        github_socket_path="/tmp/github-auth.sock",
    )

    updated_config = git_config.read_text(encoding="utf-8")
    assert "helper = !" in updated_config
    assert str(run_root / ".moonmind" / "bin" / "git-credential-moonmind") in updated_config

def test_persist_gh_config_writes_git_identity_to_global_config(tmp_path):
    env = {
        "PATH": "/usr/bin",
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
    }

    ManagedRuntimeLauncher._persist_gh_config(env, str(tmp_path))

    gitconfig = tmp_path / ".moonmind" / "gitconfig"
    text = gitconfig.read_text(encoding="utf-8")
    assert "[user]" in text
    assert "\tname = Test User" in text
    assert "\temail = test@example.com" in text

@pytest.mark.asyncio
async def test_idempotent_launch_returns_existing_for_active(tmp_path, monkeypatch):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(command_template=["echo", "hello"])
    request = _make_request()

    # First launch
    record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-1", request=request, profile=profile
    )
    await process.wait()

    # Second launch with same run_id returns existing record (idempotent)
    existing, exc_process, _cleanup2, _deferred_cleanup2 = await launcher.launch(
        run_id="run-1", request=request, profile=profile
    )
    assert existing.run_id == "run-1"
    assert exc_process is None

@pytest.mark.asyncio
async def test_launch_rejects_branch_without_repository_workspace_source(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))

    existing_repo = tmp_path / "workspaces" / "existing-run" / "repo"
    existing_repo.mkdir(parents=True)
    subprocess.run(
        ["git", "init"],
        cwd=existing_repo,
        check=True,
        capture_output=True,
    )
    (existing_repo / "README.md").write_text("workspace seed\n", encoding="utf-8")

    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(
        command_template=["pwd"],
        default_model=None,
        default_effort=None,
    )
    request = _make_request(
        workspace_spec={"targetBranch": "chore/update-pause-system-docs-16784273446666462405"}
    )

    with pytest.raises(
        RuntimeError,
        match="branch-bearing workspaceSpec requires an explicit repository",
    ):
        await launcher.launch(
            run_id="run-2",
            request=request,
            profile=profile,
        )

    unexpected_workspace = tmp_path / "workspaces" / "run-2" / "repo"
    assert not unexpected_workspace.exists()
    assert store.load("run-2") is None

@pytest.mark.asyncio
async def test_launch_prepares_workspace_from_repository_spec(tmp_path, monkeypatch):
    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(command_template=["echo", "hello"])
    request = _make_request(
        workspace_spec={
            "repository": "MoonLadderStudios/MoonMind",
            "startingBranch": "main",
            "targetBranch": "feature/test",
        }
    )

    class _FakeProcess:
        def __init__(
            self,
            *,
            pid: int = 4321,
            returncode: int = 0,
            stdout_bytes: bytes = b"",
            stderr_bytes: bytes = b"",
        ) -> None:
            self.pid = pid
            self.returncode = returncode
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self._stdout_bytes = stdout_bytes
            self._stderr_bytes = stderr_bytes

        async def wait(self) -> int:
            return self.returncode

        async def communicate(self) -> tuple[bytes, bytes]:
            return self._stdout_bytes, self._stderr_bytes

    expected_workspace = str(
        (tmp_path / "workspaces" / "workspace-run-1" / "repo").resolve()
    )
    safe_prefix = (
        "git",
        "-c",
        f"safe.directory={expected_workspace}",
        "-C",
        expected_workspace,
    )
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    async def _fake_create_subprocess_exec(*args, **kwargs):
        calls.append((args, kwargs))
        if args[:2] == ("git", "clone"):
            repo_path = Path(str(args[-1]))
            repo_path.mkdir(parents=True, exist_ok=True)
            return _FakeProcess(pid=1001)
        if args[: len(safe_prefix)] == safe_prefix and args[len(safe_prefix):] == (
            "checkout",
            "feature/test",
        ):
            return _FakeProcess(
                pid=1002,
                returncode=1,
                stderr_bytes=(
                    b"error: pathspec 'feature/test' did not match any "
                    b"file(s) known to git"
                ),
            )
        if args[: len(safe_prefix)] == safe_prefix and args[len(safe_prefix):] == (
            "checkout",
            "-b",
            "feature/test",
        ):
            return _FakeProcess(pid=1003)
        if args[:2] == ("echo", "hello"):
            return _FakeProcess(pid=2001)
        raise AssertionError(f"Unexpected subprocess call: {args!r}")

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="workspace-run-1",
        request=request,
        profile=profile,
    )
    await process.wait()

    assert record.workspace_path == expected_workspace
    assert record.live_stream_capable is True
    assert process.pid == 2001

    clone_call = next(args for args, _ in calls if args[:2] == ("git", "clone"))
    assert "--branch" in clone_call
    assert "main" in clone_call
    assert "--single-branch" in clone_call
    assert "https://github.com/MoonLadderStudios/MoonMind.git" in clone_call

    checkout_call = next(
        args
        for args, _ in calls
        if args[: len(safe_prefix)] == safe_prefix
        and args[len(safe_prefix):] == ("checkout", "-b", "feature/test")
    )
    assert checkout_call[-2:] == ("-b", "feature/test")

    launch_kwargs = next(kwargs for args, kwargs in calls if args[:2] == ("echo", "hello"))
    assert launch_kwargs.get("cwd") == expected_workspace

@pytest.mark.asyncio
async def test_launch_does_not_write_claude_md_for_claude_code(
    tmp_path, monkeypatch
):
    """The launcher must not create CLAUDE.md from request.instruction_ref.

    CLAUDE.md is project context (canonical: ``docs/Steps/SkillSystem.md``);
    the turn instruction is delivered as a first-class user prompt via the
    Claude CLI's ``-p`` flag.
    """

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    class _RecorderLogStreamer:
        def __init__(self) -> None:
            self.emissions: list[dict[str, object]] = []

        def emit_system_annotation(self, **kwargs: object) -> None:
            self.emissions.append(kwargs)

    log_streamer = _RecorderLogStreamer()
    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store, log_streamer=log_streamer)
    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude", "-p", "hello"],
    )
    request = _make_request(instruction_ref="Run task")
    workspace_path = tmp_path / "workspace"
    workspace_path.mkdir()

    class _FakeProcess:
        def __init__(self, pid: int = 1001, returncode: int = 0) -> None:
            self.pid = pid
            self.returncode = returncode
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            return self.returncode

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-applied",
        request=request,
        profile=profile,
        workspace_path=str(workspace_path),
    )

    await process.wait()
    assert process is not None
    assert record.workspace_path == str(workspace_path)
    assert not (workspace_path / "CLAUDE.md").exists()
    assert all(
        emission.get("annotation_type") != "workspace_preparation_applied"
        for emission in log_streamer.emissions
    )

@pytest.mark.asyncio
async def test_launch_preserves_existing_claude_md_for_claude_code(
    tmp_path, monkeypatch
):
    """An existing CLAUDE.md (project context) is left untouched."""

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    class _RecorderLogStreamer:
        def __init__(self) -> None:
            self.emissions: list[dict[str, object]] = []

        def emit_system_annotation(self, **kwargs: object) -> None:
            self.emissions.append(kwargs)

    log_streamer = _RecorderLogStreamer()
    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store, log_streamer=log_streamer)
    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude", "-p", "hello"],
    )
    request = _make_request(instruction_ref="Run task")
    workspace_path = tmp_path / "workspace-skipped"
    workspace_path.mkdir()
    (workspace_path / "CLAUDE.md").write_text("already there", encoding="utf-8")

    class _FakeProcess:
        def __init__(self, pid: int = 1002, returncode: int = 0) -> None:
            self.pid = pid
            self.returncode = returncode
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            return self.returncode

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-skipped",
        request=request,
        profile=profile,
        workspace_path=str(workspace_path),
    )

    await process.wait()
    assert process is not None
    assert record.workspace_path == str(workspace_path)
    assert (workspace_path / "CLAUDE.md").read_text(encoding="utf-8") == "already there"

@pytest.mark.asyncio
async def test_launch_reuses_existing_new_branch_when_present(tmp_path, monkeypatch):
    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(command_template=["echo", "hello"])
    request = _make_request(
        workspace_spec={
            "repository": "MoonLadderStudios/MoonMind",
            "startingBranch": "main",
            "targetBranch": "main",
        }
    )

    class _FakeProcess:
        def __init__(
            self,
            *,
            pid: int = 4321,
            returncode: int = 0,
            stdout_bytes: bytes = b"",
            stderr_bytes: bytes = b"",
        ) -> None:
            self.pid = pid
            self.returncode = returncode
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self._stdout_bytes = stdout_bytes
            self._stderr_bytes = stderr_bytes

        async def wait(self) -> int:
            return self.returncode

        async def communicate(self) -> tuple[bytes, bytes]:
            return self._stdout_bytes, self._stderr_bytes

    expected_workspace = str(
        (
            tmp_path
            / "workspaces"
            / "workspace-run-existing-branch"
            / "repo"
        ).resolve()
    )
    safe_prefix = (
        "git",
        "-c",
        f"safe.directory={expected_workspace}",
        "-C",
        expected_workspace,
    )
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    async def _fake_create_subprocess_exec(*args, **kwargs):
        calls.append((args, kwargs))
        if args[:2] == ("git", "clone"):
            repo_path = Path(str(args[-1]))
            repo_path.mkdir(parents=True, exist_ok=True)
            return _FakeProcess(pid=1001)
        if args[: len(safe_prefix)] == safe_prefix and args[len(safe_prefix):] == (
            "checkout",
            "main",
        ):
            return _FakeProcess(pid=1003)
        if args[:2] == ("echo", "hello"):
            return _FakeProcess(pid=2001)
        raise AssertionError(f"Unexpected subprocess call: {args!r}")

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="workspace-run-existing-branch",
        request=request,
        profile=profile,
    )
    await process.wait()

    checkout_call = next(
        args
        for args, _ in calls
        if args[: len(safe_prefix)] == safe_prefix
        and args[len(safe_prefix):] == ("checkout", "main")
    )
    assert checkout_call[-1] == "main"
    assert "-b" not in checkout_call

@pytest.mark.asyncio
async def test_launch_raises_when_workspace_clone_fails(tmp_path, monkeypatch):
    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(command_template=["echo", "hello"])
    request = _make_request(
        workspace_spec={"repository": "MoonLadderStudios/DoesNotExist"}
    )

    class _FakeProcess:
        def __init__(
            self,
            *,
            returncode: int = 0,
            stderr_bytes: bytes = b"",
        ) -> None:
            self.pid = 3333
            self.returncode = returncode
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self._stderr_bytes = stderr_bytes

        async def wait(self) -> int:
            return self.returncode

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", self._stderr_bytes

    async def _fake_create_subprocess_exec(*args, **kwargs):
        if args[:2] == ("git", "clone"):
            return _FakeProcess(
                returncode=128,
                stderr_bytes=b"fatal: repository not found",
            )
        raise AssertionError(f"Unexpected subprocess call: {args!r}")

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    with pytest.raises(RuntimeError, match="Command failed with exit code"):
        await launcher.launch(
            run_id="workspace-run-fail",
            request=request,
            profile=profile,
        )
    assert store.load("workspace-run-fail") is None


@pytest.mark.asyncio
async def test_launch_env_preserves_execution_context_without_worker_secrets(
    tmp_path, monkeypatch
):
    """Profile settings layer over execution context, not worker authority."""
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    for key in (
        "DATABASE_URL",
        "JWT_SECRET_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "UNRELATED_DEPLOYMENT_SETTING",
        "LD_PRELOAD",
    ):
        monkeypatch.setenv(key, "worker-only-value")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.example:443")
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/custom.pem")
    monkeypatch.setenv("MOONMIND_URL", "http://api:8000")
    # Ensure PATH is visible in os.environ so we can assert it propagates.
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    monkeypatch.setenv("HOME", "/home/testuser")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-drop-me")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(
        command_template=["echo", "hello"],
        # Only ANTHROPIC_BASE_URL is overridden — PATH and HOME must still pass.
        env_overrides={
            "ANTHROPIC_BASE_URL": "https://api.minimax.io/anthropic",
            "ANTHROPIC_MODEL": "MiniMax-M2.7",
        },
        clear_env_keys=["OPENAI_API_KEY"],
        passthrough_env_keys=[],
    )
    request = _make_request()

    class _FakeProcess:
        def __init__(self, pid: int = 999) -> None:
            self.pid = pid
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_env: dict[str, str] = {}

    async def _fake_create_subprocess_exec(*_args, **kwargs):
        env = kwargs.get("env")
        if isinstance(env, dict):
            captured_env.update(env)
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-env-layer-1", request=request, profile=profile
    )
    await process.wait()

    # Profile-specific overrides must be present.
    assert captured_env["ANTHROPIC_BASE_URL"] == "https://api.minimax.io/anthropic"
    assert captured_env["ANTHROPIC_MODEL"] == "MiniMax-M2.7"

    assert "worker-only-value" not in captured_env.values()
    assert captured_env["LANG"] == "en_US.UTF-8"
    assert captured_env["HTTPS_PROXY"] == "https://proxy.example:443"
    assert captured_env["SSL_CERT_FILE"] == "/etc/ssl/custom.pem"
    assert captured_env["MOONMIND_URL"] == "http://api:8000"

    # Essential execution context remains available.
    assert "PATH" in captured_env, "PATH was stripped from child env — env bug reintroduced"
    assert "HOME" in captured_env, "HOME was stripped from child env — env bug reintroduced"
    assert captured_env["PATH"] == "/usr/local/bin:/usr/bin:/bin"
    assert captured_env["HOME"] == "/home/testuser"

    # Keys specified in clear_env_keys must be stripped
    assert "OPENAI_API_KEY" not in captured_env, "clear_env_keys was ignored; ambient credential leaked"


@pytest.mark.asyncio
async def test_launch_filters_ambient_jira_credentials_from_child_env(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    monkeypatch.setenv("HOME", "/home/testuser")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("ATLASSIAN_API_KEY", "atl-secret-token")
    monkeypatch.setenv("ATLASSIAN_API_KEY_SECRET_REF", "atlassian-api-key")
    monkeypatch.setenv("ATLASSIAN_EMAIL", "bot@example.com")
    monkeypatch.setenv("ATLASSIAN_EMAIL_SECRET_REF", "atlassian-email")
    monkeypatch.setenv("ATLASSIAN_SITE_URL", "https://example.atlassian.net")
    monkeypatch.setenv("ATLASSIAN_SITE_URL_SECRET_REF", "atlassian-site-url")

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(
        command_template=["echo", "hello"],
        env_overrides={"MM_SAFE": "1"},
        passthrough_env_keys=[],
    )
    request = _make_request()

    class _FakeProcess:
        def __init__(self, pid: int = 1000) -> None:
            self.pid = pid
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_env: dict[str, str] = {}

    async def _fake_create_subprocess_exec(*_args, **kwargs):
        env = kwargs.get("env")
        if isinstance(env, dict):
            captured_env.update(env)
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-jira-env-filter-1", request=request, profile=profile
    )
    await process.wait()

    assert captured_env["MM_SAFE"] == "1"
    assert captured_env["PATH"] == "/usr/local/bin:/usr/bin:/bin"
    assert captured_env["HOME"] == "/home/testuser"
    assert not any(key.startswith("ATLASSIAN_") for key in captured_env)

@pytest.mark.asyncio
async def test_launch_materializes_managed_api_key_target_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude", "-p", "hello"],
        env_overrides={
            "ANTHROPIC_BASE_URL": "https://api.minimax.io/anthropic",
            "ANTHROPIC_MODEL": "MiniMax-M2.7",
        },
        passthrough_env_keys=[],
        secret_refs={
            "ANTHROPIC_AUTH_TOKEN": "MINIMAX_API_KEY",
        },
    )
    request = _make_request()

    class _FakeProcess:
        def __init__(self, pid: int = 1001) -> None:
            self.pid = pid
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_env: dict[str, str] = {}

    async def _fake_create_subprocess_exec(*_args, **kwargs):
        env = kwargs.get("env")
        if isinstance(env, dict):
            captured_env.update(env)
        return _FakeProcess()

    async def _fake_resolve(secret_name: str) -> str:
        assert secret_name == "MINIMAX_API_KEY"
        return "resolved-minimax-token"

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.shutil.which",
        lambda command: "/usr/bin/gh" if command == "gh" else None,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.managed_api_key_resolve.resolve_managed_api_key_reference",
        _fake_resolve,
    )

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-managed-api-key-1", request=request, profile=profile
    )
    await process.wait()

    assert captured_env["ANTHROPIC_AUTH_TOKEN"] == "resolved-minimax-token"
    assert "MANAGED_API_KEY_REF" not in captured_env
    assert "MANAGED_API_KEY_TARGET_ENV" not in captured_env

@pytest.mark.asyncio
async def test_launch_materializes_claude_anthropic_secret_ref_profile(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient-anthropic-key")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "ambient-auth-token")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://ambient.example")
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-openai-key")

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(
        profile_id="claude_anthropic",
        runtime_id="claude_code",
        provider_id="anthropic",
        auth_mode="api_key",
        credential_source="secret_ref",
        runtime_materialization_mode="api_key_env",
        command_template=["claude", "-p", "hello"],
        clear_env_keys=[
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "CLAUDE_API_KEY",
            "OPENAI_API_KEY",
        ],
        secret_refs={"anthropic_api_key": "db://claude_anthropic_token"},
        env_template={"ANTHROPIC_API_KEY": {"from_secret_ref": "anthropic_api_key"}},
        passthrough_env_keys=[],
    )
    request = _make_request(execution_profile_ref="claude_anthropic")

    class _FakeProcess:
        def __init__(self, pid: int = 1003) -> None:
            self.pid = pid
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_env: dict[str, str] = {}
    resolved_refs: list[str] = []

    async def _fake_create_subprocess_exec(*_args, **kwargs):
        env = kwargs.get("env")
        if isinstance(env, dict):
            captured_env.update(env)
        return _FakeProcess()

    async def _fake_resolve(secret_name: str) -> str:
        resolved_refs.append(secret_name)
        assert secret_name == "db://claude_anthropic_token"
        return "resolved-claude-anthropic-key"

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.shutil.which",
        lambda command: "/usr/bin/gh" if command == "gh" else None,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.managed_api_key_resolve.resolve_managed_api_key_reference",
        _fake_resolve,
    )

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-claude-anthropic-secret-ref-1",
        request=request,
        profile=profile,
    )
    await process.wait()

    assert resolved_refs == ["db://claude_anthropic_token"]
    assert captured_env["ANTHROPIC_API_KEY"] == "resolved-claude-anthropic-key"
    assert "anthropic_api_key" not in captured_env
    assert "ANTHROPIC_AUTH_TOKEN" not in captured_env
    assert "ANTHROPIC_BASE_URL" not in captured_env
    assert "OPENAI_API_KEY" not in captured_env
    assert "MANAGED_API_KEY_REF" not in captured_env
    assert "MANAGED_API_KEY_TARGET_ENV" not in captured_env

@pytest.mark.asyncio
async def test_launch_claude_anthropic_missing_secret_ref_fails_before_process(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(
        profile_id="claude_anthropic",
        runtime_id="claude_code",
        provider_id="anthropic",
        auth_mode="api_key",
        credential_source="secret_ref",
        runtime_materialization_mode="api_key_env",
        command_template=["claude", "-p", "hello"],
        clear_env_keys=[
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "CLAUDE_API_KEY",
            "OPENAI_API_KEY",
        ],
        secret_refs={"anthropic_api_key": "db://missing-claude-token"},
        env_template={"ANTHROPIC_API_KEY": {"from_secret_ref": "anthropic_api_key"}},
        passthrough_env_keys=[],
    )
    request = _make_request(execution_profile_ref="claude_anthropic")

    class _FakeGitProcess:
        def __init__(self) -> None:
            self.pid = 1004
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*args, **_kwargs):
        if args and args[0] == "git":
            return _FakeGitProcess()
        raise AssertionError(
            "runtime process should not start when secret resolution fails"
        )

    async def _fake_resolve(secret_name: str) -> str:
        assert secret_name == "db://missing-claude-token"
        raise ValueError(
            "Unable to resolve MANAGED_API_KEY_REF='db://missing-claude-token': missing"
        )

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.managed_api_key_resolve.resolve_managed_api_key_reference",
        _fake_resolve,
    )

    with pytest.raises(ValueError) as exc_info:
        await launcher.launch(
            run_id="run-claude-anthropic-secret-ref-missing",
            request=request,
            profile=profile,
        )

    message = str(exc_info.value)
    assert "missing" in message
    assert "resolved-claude-anthropic-key" not in message
    assert "ambient-anthropic-key" not in message

@pytest.mark.asyncio
async def test_launch_rechecks_profile_readiness_before_secret_resolution(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(
        profile_id="claude_anthropic",
        runtime_id="claude_code",
        provider_id="anthropic",
        auth_mode="api_key",
        credential_source="secret_ref",
        runtime_materialization_mode="api_key_env",
        enabled=True,
        auth_state="connected",
        disabled_reason=None,
        launch_ready=False,
        command_template=["claude", "-p", "hello"],
        clear_env_keys=[
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "CLAUDE_API_KEY",
            "OPENAI_API_KEY",
        ],
        secret_refs={"anthropic_api_key": "db://claude-token"},
        env_template={"ANTHROPIC_API_KEY": {"from_secret_ref": "anthropic_api_key"}},
        passthrough_env_keys=[],
    )
    request = _make_request(execution_profile_ref="claude_anthropic")

    class _FakeGitProcess:
        def __init__(self) -> None:
            self.pid = 1007
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*args, **_kwargs):
        if args and args[0] == "git":
            return _FakeGitProcess()
        raise AssertionError("runtime process should not start")

    async def _fake_assert_active(_secret_refs):
        raise AssertionError("secret readiness check should not run")

    async def _fake_resolve(_secret_name: str) -> str:
        raise AssertionError("secret resolution should not run")

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.managed_api_key_resolve.assert_managed_secret_refs_active_for_launch",
        _fake_assert_active,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.managed_api_key_resolve.resolve_managed_api_key_reference",
        _fake_resolve,
    )

    with pytest.raises(RuntimeError, match="launch_ready=False"):
        await launcher.launch(
            run_id="run-profile-readiness-recheck",
            request=request,
            profile=profile,
        )


@pytest.mark.asyncio
async def test_launch_rejects_persisted_profile_without_model_tiers(
    tmp_path, monkeypatch
):
    """MoonLadderStudios/MoonMind#3799: launch rechecks tier presence."""

    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path))
    profile = _make_profile(
        profile_id="persisted-tierless-profile",
        enabled=True,
        auth_state="connected",
        disabled_reason=None,
        model_tiers=[],
    )

    monkeypatch.setattr(
        launcher,
        "build_command",
        lambda *_args, **_kwargs: pytest.fail(
            "command construction must not run for a tier-less profile"
        ),
    )

    with pytest.raises(RuntimeError) as exc_info:
        await launcher.launch(
            run_id="run-persisted-tierless-profile",
            request=_make_request(parameters={"modelTier": 1}),
            profile=profile,
        )

    message = str(exc_info.value)
    assert "persisted-tierless-profile" in message
    assert "model_tiers must contain at least one tier" in message


@pytest.mark.asyncio
async def test_launch_rejects_persisted_tier_with_raw_credentials(
    tmp_path, monkeypatch
):
    """MoonLadderStudios/MoonMind#3799: launch re-screens resolved params."""

    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path))
    profile = _make_profile(
        profile_id="persisted-unsafe-tier-profile",
        enabled=True,
        auth_state="connected",
        disabled_reason=None,
        model_tiers=[{"label": "Safe", "model": "gpt-safe"}],
    ).model_copy(
        update={
            # Simulate a migration, seed, or direct database write that bypassed
            # ProviderModelEffortTier's API-write validation.
            "model_tiers": [
                {
                    "label": "Persisted unsafe tier",
                    "model": "gpt-unsafe",
                    "parameters": {"api_key": "raw-secret-value"},
                }
            ]
        }
    )

    monkeypatch.setattr(
        launcher,
        "build_command",
        lambda *_args, **_kwargs: pytest.fail(
            "command construction must not run for credential-bearing tier params"
        ),
    )

    with pytest.raises(RuntimeError) as exc_info:
        await launcher.launch(
            run_id="run-persisted-unsafe-tier-profile",
            request=_make_request(parameters={"modelTier": 1}),
            profile=profile,
        )

    message = str(exc_info.value)
    assert "persisted-unsafe-tier-profile" in message
    assert "resolved tier parameters must not contain raw credentials" in message


@pytest.mark.asyncio
async def test_launch_resolves_github_token_from_secret_ref_setting(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude", "-p", "hello"],
        env_overrides={},
        passthrough_env_keys=[],
        secret_refs={},
    )
    request = _make_request(
        workspace_spec={"repository": str(tmp_path / "source-repo")},
    )

    source_repo = tmp_path / "source-repo"
    subprocess.run(["git", "init", str(source_repo)], check=True, capture_output=True)

    class _FakeProcess:
        def __init__(self, pid: int = 1002) -> None:
            self.pid = pid
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_env: dict[str, str] = {}

    async def _fake_create_subprocess_exec(*_args, **kwargs):
        env = kwargs.get("env")
        if isinstance(env, dict):
            captured_env.update(env)
        return _FakeProcess()

    async def _fake_resolve(secret_name: str) -> tuple[str, str]:
        assert secret_name == "db://github-pat"
        return "resolved-github-token", "db://github-pat:credential:1:policy:1"

    from moonmind.config.settings import settings as app_settings

    monkeypatch.setattr(
        app_settings.github,
        "github_token_secret_ref",
        "db://github-pat",
    )
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.shutil.which",
        lambda command: "/usr/bin/gh" if command == "gh" else None,
    )
    monkeypatch.setattr(
        "moonmind.auth.github_credentials._resolve_secret_ref_with_revision",
        _fake_resolve,
    )

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-github-secret-ref-1", request=request, profile=profile
    )
    await process.wait()

    run_root = store.store_root.parent / "workspaces" / "run-github-secret-ref-1"
    assert captured_env["GIT_TERMINAL_PROMPT"] == "0"
    assert captured_env["GITHUB_TOKEN"] == "resolved-github-token"
    assert captured_env["PATH"].startswith(str(run_root / ".moonmind" / "bin"))
    gitconfig = Path(captured_env["GIT_CONFIG_GLOBAL"])
    assert gitconfig.exists()
    assert "[credential]" in gitconfig.read_text(encoding="utf-8")
    assert "resolved-github-token" not in gitconfig.read_text(encoding="utf-8")
    assert (run_root / ".moonmind" / "bin" / "gh").exists()

@pytest.mark.asyncio
async def test_launch_resolves_migrated_settings_secret_through_default_connection(
    tmp_path, monkeypatch
):
    """A migrated Settings secret supplies gh through the recorded connection (#4023)."""
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude", "-p", "hello"],
        env_overrides={},
        passthrough_env_keys=[],
        secret_refs={},
    )
    request = _make_request(
        workspace_spec={"repository": str(tmp_path / "source-repo")},
    )

    source_repo = tmp_path / "source-repo"
    subprocess.run(["git", "init", str(source_repo)], check=True, capture_output=True)

    class _FakeProcess:
        def __init__(self, pid: int = 1003) -> None:
            self.pid = pid
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_env: dict[str, str] = {}

    async def _fake_create_subprocess_exec(*_args, **kwargs):
        env = kwargs.get("env")
        if isinstance(env, dict):
            captured_env.update(env)
        return _FakeProcess()

    async def _fake_secret(ref: str, **_kwargs) -> tuple[str, str]:
        assert ref == "db://GITHUB_TOKEN"
        return (
            "resolved-from-managed-secrets-table",
            "db://GITHUB_TOKEN:credential:1:policy:1",
        )

    from moonmind.config.settings import settings as app_settings

    monkeypatch.setattr(app_settings.github, "github_token_secret_ref", None)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    _record_connections(
        monkeypatch,
        {
            "repository-connection:git-default": _recorded_connection(
                "repository-connection:git-default",
                {
                    "source": "secret_ref",
                    "credentialRef": {"provider": "db", "key": "GITHUB_TOKEN"},
                },
            )
        },
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.shutil.which",
        lambda command: "/usr/bin/gh" if command == "gh" else None,
    )
    monkeypatch.setattr(
        "moonmind.auth.github_credentials._resolve_secret_ref_with_revision",
        _fake_secret,
    )

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-github-managed-store-1", request=request, profile=profile
    )
    await process.wait()

    run_root = store.store_root.parent / "workspaces" / "run-github-managed-store-1"
    assert captured_env["GIT_TERMINAL_PROMPT"] == "0"
    assert captured_env["GITHUB_TOKEN"] == "resolved-from-managed-secrets-table"
    assert captured_env["PATH"].startswith(str(run_root / ".moonmind" / "bin"))
    assert (run_root / ".moonmind" / "bin" / "gh").exists()

@pytest.mark.asyncio
async def test_launch_keeps_direct_github_env_for_codex_cli_managed_runs(
    tmp_path, monkeypatch
):
    """Codex CLI managed runs keep token env because nested shell tools may bypass wrappers."""

    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(
        runtime_id="codex_cli",
        command_template=["codex", "exec", "hello"],
        env_overrides={},
        passthrough_env_keys=[],
        secret_refs={},
    )
    request = _make_request(
        workspace_spec={"repository": str(tmp_path / "source-repo")},
    )

    source_repo = tmp_path / "source-repo"
    subprocess.run(["git", "init", str(source_repo)], check=True, capture_output=True)

    class _FakeProcess:
        def __init__(self, pid: int = 1004) -> None:
            self.pid = pid
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_env: dict[str, str] = {}

    async def _fake_create_subprocess_exec(*_args, **kwargs):
        env = kwargs.get("env")
        if isinstance(env, dict):
            captured_env.update(env)
        return _FakeProcess()

    async def _fake_secret(ref: str, **_kwargs) -> tuple[str, str]:
        assert ref == "db://GITHUB_TOKEN"
        return "resolved-from-managed-secrets-table", "fixture-managed-revision"

    from moonmind.config.settings import settings as app_settings

    monkeypatch.setattr(app_settings.github, "github_token_secret_ref", None)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    _record_connections(
        monkeypatch,
        {
            "repository-connection:git-default": _recorded_connection(
                "repository-connection:git-default",
                {
                    "source": "secret_ref",
                    "credentialRef": {"provider": "db", "key": "GITHUB_TOKEN"},
                },
            )
        },
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.shutil.which",
        lambda command: "/usr/bin/gh" if command == "gh" else None,
    )
    monkeypatch.setattr(
        "moonmind.auth.github_credentials._resolve_secret_ref_with_revision",
        _fake_secret,
    )

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-github-managed-store-codex-1", request=request, profile=profile
    )
    await process.wait()

    run_root = store.store_root.parent / "workspaces" / "run-github-managed-store-codex-1"
    assert captured_env["GIT_TERMINAL_PROMPT"] == "0"
    assert captured_env["GITHUB_TOKEN"] == "resolved-from-managed-secrets-table"
    assert captured_env["PATH"].startswith(str(run_root / ".moonmind" / "bin"))
    assert (run_root / ".moonmind" / "bin" / "gh").exists()

@pytest.mark.asyncio
async def test_launch_pretrusts_claude_code_without_privilege_drop(
    tmp_path, monkeypatch
):
    captured_launches: list[tuple[tuple[object, ...], dict[str, object]]] = []
    trust_calls: list[dict[str, object]] = []

    class _FakeProcess:
        pid = 4242
        returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*args, **kwargs):
        captured_launches.append((args, kwargs))
        return _FakeProcess()

    async def _fake_ensure(self, **kwargs):
        trust_calls.append(kwargs)

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.ManagedRuntimeLauncher._ensure_claude_workspace_trust_config",
        _fake_ensure,
    )

    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)
    workspace_root = tmp_path / "workspaces" / "non-root-run" / "repo"
    workspace_root.mkdir(parents=True)

    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude", "-p", "hello"],
        passthrough_env_keys=[],
    )

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="non-root-run",
        request=_make_request(),
        profile=profile,
        workspace_path=str(workspace_root),
    )
    await process.wait()

    assert len(trust_calls) == 1
    trust_call = trust_calls[0]
    assert trust_call["run_as_user"] is None
    assert trust_call["workspace_path"] == str(workspace_root)
    assert trust_call["config_file"] == Path(os.environ["HOME"]) / ".claude.json"
    assert captured_launches
    assert captured_launches[-1][0][0] == "claude"

@pytest.mark.asyncio
@pytest.mark.parametrize("background_setting", [None, "0", "1"])
async def test_claude_one_shot_launch_disables_background_callbacks(
    tmp_path, monkeypatch, background_setting
):
    """Replay the pending-CI exit through materialization and a real subprocess."""
    incident = json.loads(
        (Path(__file__).parents[4] / "fixtures/runtime/claude_background_exit.json")
        .read_text()
    )
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(
        ManagedRuntimeLauncher, "_build_managed_runtime_base_env",
        staticmethod(lambda: {"PATH": os.defpath, "HOME": str(tmp_path)}),
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        AsyncMock(return_value=None),
    )
    probe = tmp_path / "claude_probe.py"
    probe.write_text(
        "import json, os, sys\n"
        "background_available = os.environ.get('CLAUDE_CODE_DISABLE_BACKGROUND_TASKS') != '1'\n"
        "print(json.dumps({'backgroundAvailable': background_available, 'args': sys.argv[1:]}))\n"
    )
    overrides = (
        {} if background_setting is None else
        {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": background_setting}
    )
    profile = _make_profile(
        runtime_id="claude_code",
        command_template=[sys.executable, str(probe)],
        env_overrides=overrides,
        passthrough_env_keys=[],
    )
    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path / "managed_runs"))
    workspace = tmp_path / "workspace" / "repo"
    workspace.mkdir(parents=True)
    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="background-exit-replay",
        request=_make_request(),
        profile=profile,
        workspace_path=str(workspace),
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == incident["exitCode"], stderr.decode()
    observed = json.loads(stdout)
    assert incident["input"]["run_in_background"] is True
    assert observed["backgroundAvailable"] is False
    assert "-p" in observed["args"]
    assert "ScheduleWakeup" in observed["args"]

@pytest.mark.asyncio
@pytest.mark.usefixtures("record_workspace_chown")
async def test_launch_privilege_drop_for_claude_code_as_root(tmp_path, monkeypatch):
    """When launched as root for claude_code runtime, the process should:
    1. chown the full run workspace root to app:app so the app user can write
       both repo files and support artifacts
    2. Drop privileges before exec, with an app login-shaped env block
    """
    captured_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    class _FakeProcess:
        def __init__(self, pid: int = 7777) -> None:
            self.pid = pid
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*args, **kwargs):
        captured_calls.append((args, kwargs))
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    chown_calls: list[tuple[object, ...]] = []
    config_creation_calls: list[tuple[object, ...]] = []

    async def _fake_run_checked_command(self, *cmd, **kw):
        # Capture chown calls so we can verify the workspace ownership transfer
        if cmd[:2] == ("chown", "-R"):
            chown_calls.append(cmd)
        # Capture config creation runuser calls
        if cmd[:3] == ("runuser", "-u", "app") and "python3" in cmd:
            config_creation_calls.append(cmd)
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.ManagedRuntimeLauncher._run_checked_command",
        _fake_run_checked_command,
    )

    # Mock Path.exists to simulate the config file not existing initially
    original_exists = Path.exists

    def _mock_exists(self):
        path_str = str(self)
        # Simulate .claude.json doesn't exist so config creation is triggered
        if path_str == "/home/app/.claude.json":
            return False
        # For is_file() checks after creation, simulate success
        return original_exists(self)

    monkeypatch.setattr(Path, "exists", _mock_exists)

    # Mock Path.is_file to simulate successful creation
    original_is_file = Path.is_file

    def _mock_is_file(self):
        path_str = str(self)
        if path_str == "/home/app/.claude.json":
            return True  # Pretend it was created successfully
        return original_is_file(self)

    monkeypatch.setattr(Path, "is_file", _mock_is_file)

    # Simulate running as root (euid == 0)
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)

    # Create a workspace with a .git directory to satisfy chown
    workspace_root = tmp_path / "workspaces" / "root-run" / "repo"
    workspace_root.mkdir(parents=True)
    (workspace_root / ".git").mkdir()

    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude", "-p", "hello"],
        env_overrides={"MY_CUSTOM_VAR": "test-value", "LD_PRELOAD": "./profile.so"},
        passthrough_env_keys=[],
    )
    request = _make_request()

    _, _, _, _ = await launcher.launch(
        run_id="root-run",
        request=request,
        profile=profile,
        workspace_path=str(workspace_root),
    )

    run_root = workspace_root.parent

    # Verify chown was called on the full run root, not just repo/
    assert len(chown_calls) == 1, f"Expected 1 chown call, got {len(chown_calls)}"
    chown_call = chown_calls[0]
    assert "app:app" in chown_call
    assert str(run_root) in chown_call

    # Verify config trust materialization was attempted via runuser
    assert len(config_creation_calls) == 1, (
        f"Expected 1 config creation call, got {len(config_creation_calls)}"
    )
    config_call_str = " ".join(str(arg) for arg in config_creation_calls[0])
    assert "python3" in config_call_str
    assert "hasTrustDialogAccepted" in config_call_str
    assert str(workspace_root.resolve()) in config_creation_calls[0]

    # The profile env must only reach exec after native privilege dropping.
    launch_call, launch_kwargs = next(
        (args, kwargs) for args, kwargs in captured_calls if args[0] == "claude"
    )
    assert launch_kwargs["user"] == "app"
    assert launch_kwargs["group"] == "app"
    assert launch_kwargs["extra_groups"] == []
    assert not any(args[0] == "runuser" for args, _ in captured_calls)

    env_kwargs = launch_kwargs.get("env")
    assert isinstance(env_kwargs, dict)
    assert env_kwargs["MY_CUSTOM_VAR"] == "test-value"
    assert env_kwargs["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
    assert env_kwargs["HOME"] == "/home/app"
    assert env_kwargs["USER"] == "app"
    assert env_kwargs["LOGNAME"] == "app"

    assert env_kwargs["LD_PRELOAD"] == "./profile.so"
    # Profile command and runtime policy remain intact.
    actual_cmd = launch_call
    assert actual_cmd[0] == "claude"
    assert "-p" in actual_cmd or "--dangerously-skip-permissions" in actual_cmd

@pytest.mark.asyncio
@pytest.mark.usefixtures("record_workspace_chown")
async def test_launch_privilege_drop_chowns_github_broker_socket_for_claude_code(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_testtoken123")
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.shutil.which",
        lambda command: "/usr/bin/gh" if command == "gh" else None,
    )

    class _FakeGitHubAuthBrokers:
        def __init__(self) -> None:
            self.starts: list[dict[str, str]] = []
            self.stops: list[str] = []

        async def start(self, *, run_id: str, token: str, socket_path: str) -> None:
            self.starts.append(
                {"run_id": run_id, "token": token, "socket_path": socket_path}
            )

        async def stop(self, run_id: str) -> None:
            self.stops.append(run_id)

    class _FakeProcess:
        pid = 8881
        returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_launch_env: dict[str, str] = {}

    async def _fake_create_subprocess_exec(*args, **kwargs):
        if kwargs.get("user") == "app":
            env = kwargs.get("env")
            if isinstance(env, dict):
                captured_launch_env.update(env)
        return _FakeProcess()

    chown_calls: list[tuple[object, ...]] = []

    async def _fake_run_checked_command(self, *cmd, **kw):
        if cmd and cmd[0] == "chown":
            chown_calls.append(cmd)
        return None

    original_exists = Path.exists

    def _mock_exists(self):
        if str(self) == "/home/app/.claude.json":
            return True
        return original_exists(self)

    monkeypatch.setattr(Path, "exists", _mock_exists)
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.ManagedRuntimeLauncher._run_checked_command",
        _fake_run_checked_command,
    )

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    github_auth_brokers = _FakeGitHubAuthBrokers()
    launcher._github_auth_brokers = github_auth_brokers

    workspace_root = tmp_path / "workspaces" / "claude-gh-run" / "repo"
    workspace_root.mkdir(parents=True)
    (workspace_root / ".git").mkdir()
    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude", "-p", "hello"],
        env_overrides={},
        passthrough_env_keys=[],
    )

    _record, process, _cleanup, deferred_cleanup = await launcher.launch(
        run_id="claude-gh-run",
        request=_make_request(
            workspace_spec={"repository": "MoonLadderStudios/MoonMind"}
        ),
        profile=profile,
        workspace_path=str(workspace_root),
    )
    await process.wait()

    assert github_auth_brokers.starts == [
        {
            "run_id": "claude-gh-run",
            "token": "ghp_testtoken123",
            "socket_path": ManagedRuntimeLauncher._build_github_socket_path(
                run_id="claude-gh-run",
                support_root=str(workspace_root.parent),
            ),
        }
    ]
    socket_path = Path(github_auth_brokers.starts[0]["socket_path"])
    assert len(str(socket_path).encode("utf-8")) < 100
    if socket_path.parent.parent.name == ".moonmind-gh":
        assert socket_path.parent.parent == workspace_root.parent.parent / ".moonmind-gh"
    else:
        assert socket_path.parent.parent == Path("/tmp") / "mm-gh"
    assert (
        "chown",
        "app:app",
        str(socket_path.parent),
        str(socket_path),
    ) in chown_calls
    assert not any(
        call == ("chown", "app:app", str(socket_path.parent.parent), str(socket_path))
        or call == ("chown", "app:app", str(socket_path.parent.parent))
        for call in chown_calls
    )
    assert ("chown", "-R", "app:app", str(workspace_root.parent)) in chown_calls
    assert str(socket_path.parent) in deferred_cleanup
    assert captured_launch_env["GITHUB_TOKEN"] == "ghp_testtoken123"
    assert captured_launch_env["PATH"].startswith(
        str(workspace_root.parent / ".moonmind" / "bin")
    )

@pytest.mark.asyncio
@pytest.mark.usefixtures("record_workspace_chown")
async def test_launch_privilege_drop_chowns_repo_and_artifacts_for_external_workspace(tmp_path, monkeypatch):
    captured_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    class _FakeProcess:
        def __init__(self, pid: int = 8888) -> None:
            self.pid = pid
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*args, **kwargs):
        captured_calls.append((args, kwargs))
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    chown_calls: list[tuple[object, ...]] = []

    async def _fake_run_checked_command(self, *cmd, **kw):
        if cmd[:2] == ("chown", "-R"):
            chown_calls.append(cmd)
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.ManagedRuntimeLauncher._run_checked_command",
        _fake_run_checked_command,
    )

    # Mock Path.exists to simulate the config file not existing initially
    original_exists = Path.exists

    def _mock_exists(self):
        path_str = str(self)
        if path_str == "/home/app/.claude.json":
            return False
        return original_exists(self)

    monkeypatch.setattr(Path, "exists", _mock_exists)

    # Mock Path.is_file to simulate successful creation
    original_is_file = Path.is_file

    def _mock_is_file(self):
        path_str = str(self)
        if path_str == "/home/app/.claude.json":
            return True
        return original_is_file(self)

    monkeypatch.setattr(Path, "is_file", _mock_is_file)

    monkeypatch.setattr(os, "geteuid", lambda: 0)

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)

    shared_root = tmp_path / "shared-workspaces"
    workspace_root = shared_root / "repo"
    workspace_root.mkdir(parents=True)
    (workspace_root / ".git").mkdir()

    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude", "-p", "hello"],
        env_overrides={"MY_CUSTOM_VAR": "test-value"},
        passthrough_env_keys=[],
    )
    request = _make_request()

    await launcher.launch(
        run_id="root-run",
        request=request,
        profile=profile,
        workspace_path=str(workspace_root),
    )

    chowned = {str(call[-1]) for call in chown_calls}
    # The repo subtree (ownership root) is chowned to the app user...
    assert str(workspace_root) in chowned
    # ...and so is the run-specific artifacts dir, which lives outside the repo
    # for external workspaces, so the privilege-dropped app user can write
    # MOONMIND_ARTIFACTS_DIR (MM-861).
    assert str(shared_root / "artifacts" / "root-run") in chowned
    # The SHARED parent directory must never be chowned (it is shared across
    # runs); only the repo subtree and the run-scoped artifacts dir are.
    assert str(shared_root) not in chowned
    assert len(chown_calls) == 2

@pytest.mark.asyncio
async def test_launch_materializes_claude_anthropic_oauth_home_profile(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient-anthropic-key")
    monkeypatch.setenv("CLAUDE_API_KEY", "ambient-claude-key")
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-openai-key")

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    profile = _make_profile(
        profile_id="claude_anthropic",
        runtime_id="claude_code",
        provider_id="anthropic",
        auth_mode="oauth",
        credential_source="oauth_volume",
        runtime_materialization_mode="oauth_home",
        command_template=["claude", "-p", "hello"],
        clear_env_keys=[
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "CLAUDE_API_KEY",
            "OPENAI_API_KEY",
        ],
        volume_ref="claude_auth_volume",
        volume_mount_path="/home/app/.claude",
        passthrough_env_keys=[],
    )
    request = _make_request(execution_profile_ref="claude_anthropic")

    class _FakeProcess:
        def __init__(self, pid: int = 1005) -> None:
            self.pid = pid
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_env: dict[str, str] = {}
    captured_cwd: dict[str, str] = {}

    async def _fake_create_subprocess_exec(*_args, **kwargs):
        env = kwargs.get("env")
        if isinstance(env, dict):
            captured_env.update(env)
        cwd = kwargs.get("cwd")
        if isinstance(cwd, str):
            captured_cwd["value"] = cwd
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.shutil.which",
        lambda command: "/usr/bin/gh" if command == "gh" else None,
    )

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-claude-oauth-home-1",
        request=request,
        profile=profile,
        workspace_path=str(workspace),
    )
    await process.wait()

    assert captured_env["MANAGED_AUTH_VOLUME_PATH"] == "/home/app/.claude"
    assert captured_env["CLAUDE_HOME"] == "/home/app/.claude"
    assert captured_env["CLAUDE_VOLUME_PATH"] == "/home/app/.claude"
    assert "ANTHROPIC_API_KEY" not in captured_env
    assert "CLAUDE_API_KEY" not in captured_env
    assert "OPENAI_API_KEY" not in captured_env
    assert captured_cwd["value"] == str(workspace.resolve())
    assert captured_cwd["value"] != captured_env["MANAGED_AUTH_VOLUME_PATH"]

@pytest.mark.asyncio
async def test_launch_materializes_claude_oauth_home_profile_without_auth_volume_cleanup_paths(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    workspace = tmp_path / "workspace-cleanup"
    workspace.mkdir()
    profile = _make_profile(
        profile_id="claude_anthropic",
        runtime_id="claude_code",
        provider_id="anthropic",
        auth_mode="oauth",
        credential_source="oauth_volume",
        runtime_materialization_mode="oauth_home",
        command_template=["claude", "-p", "hello"],
        clear_env_keys=[
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "CLAUDE_API_KEY",
            "OPENAI_API_KEY",
        ],
        volume_ref="claude_auth_volume",
        volume_mount_path="/home/app/.claude",
        passthrough_env_keys=[],
    )
    request = _make_request(execution_profile_ref="claude_anthropic")

    class _FakeProcess:
        def __init__(self, pid: int = 1006) -> None:
            self.pid = pid
            self.returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.shutil.which",
        lambda command: "/usr/bin/gh" if command == "gh" else None,
    )

    _record, process, cleanup_paths, _deferred_cleanup = await launcher.launch(
        run_id="run-claude-oauth-home-cleanup-1",
        request=request,
        profile=profile,
        workspace_path=str(workspace),
    )
    await process.wait()

    assert all("/home/app/.claude" not in str(path) for path in cleanup_paths)

@pytest.mark.asyncio
async def test_launch_builds_claude_command_after_workspace_preparation(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    store = ManagedRunStore(tmp_path)
    launcher = ManagedRuntimeLauncher(store)
    workspace = tmp_path / "workspace"
    workspace.mkdir()


    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    class _FakeProcess:
        def __init__(self, pid: int = 890) -> None:
            self.pid = pid
            self.returncode = 0
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_args: tuple[object, ...] = ()

    async def _fake_create_subprocess_exec(*args, **_kwargs):
        nonlocal captured_args
        captured_args = args
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude"],
        default_model="claude-sonnet-4-6",
    )
    request = _make_request(instruction_ref="Original instruction")

    _record, process, _cleanup, _deferred_cleanup = await launcher.launch(
        run_id="run-claude-rag",
        request=request,
        profile=profile,
        workspace_path=workspace,
    )
    await process.wait()

    # MoonLadderStudios/MoonMind#4192: native RAG injection is retired.
    # The launcher passes the authored instruction to the Claude CLI via -p
    # unchanged. CLAUDE.md is project context and must not be overwritten
    # with the turn instruction.
    assert any("Original instruction" in str(arg) for arg in captured_args)
    assert not (workspace / "CLAUDE.md").exists()


# ---------------------------------------------------------------------------
# Skill projection (docs/Steps/SkillSystem.md §14): the launcher routes
# resolved snapshots through AgentSkillMaterializer + ensure_shared_skill_links
# and prepends the §14.5 activation summary to request.instruction_ref so the
# Claude CLI sees it inline via ``-p``.
# ---------------------------------------------------------------------------


def _build_skill_snapshot_artifact(
    snapshot_id: str, skill_names: list[str]
) -> tuple[bytes, dict[str, bytes]]:
    """Build a JSON-encoded ResolvedSkillSet payload and skill-content payloads."""

    import hashlib
    from datetime import UTC
    from datetime import datetime as _dt

    from moonmind.schemas.agent_skill_models import (
        AgentSkillProvenance,
        AgentSkillSourceKind,
        ResolvedSkillEntry,
        ResolvedSkillSet,
    )

    skill_payloads: dict[str, bytes] = {}
    entries: list[ResolvedSkillEntry] = []
    for name in skill_names:
        body = f"---\nname: {name}\n---\n".encode("utf-8")
        ref = f"art-{name}"
        skill_payloads[ref] = body
        entries.append(
            ResolvedSkillEntry(
                skill_name=name,
                content_ref=ref,
                content_digest="sha256:" + hashlib.sha256(body).hexdigest(),
                provenance=AgentSkillProvenance(
                    source_kind=AgentSkillSourceKind.DEPLOYMENT
                ),
            )
        )
    skillset = ResolvedSkillSet(
        snapshot_id=snapshot_id,
        resolved_at=_dt.now(tz=UTC),
        skills=entries,
    )
    return skillset.model_dump_json().encode("utf-8"), skill_payloads


class _SkillArtifactService:
    """Async artifact-service stub backed by an in-memory dict."""

    def __init__(self, payloads: dict[str, bytes]) -> None:
        self._payloads = payloads

    async def read(
        self,
        *,
        artifact_id,
        access: ArtifactAccessContext,
    ) -> tuple[object, bytes]:
        ArtifactAccessContext.require(access)
        return object(), self._payloads[artifact_id]


@pytest.mark.asyncio
async def test_launch_projects_resolved_skill_snapshot_for_claude_code(
    tmp_path, monkeypatch
):
    """``claude_code`` runs through the canonical materializer when a snapshot is set."""

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    snapshot_payload, skill_payloads = _build_skill_snapshot_artifact(
        "snap-claude-1", ["pr-resolver"]
    )
    artifact_service = _SkillArtifactService(
        {"resolved-set-1": snapshot_payload, **skill_payloads}
    )
    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store, artifact_service=artifact_service)

    profile = _make_profile(
        runtime_id="claude_code", command_template=["claude", "-p"]
    )
    request = _make_request(
        instruction_ref="Resolve the PR.",
        resolved_skillset_ref="resolved-set-1",
        step_execution={
            "workflowId": "skill-fixture-workflow",
            "runId": "skill-fixture-run",
            "logicalStepId": "implement",
            "executionOrdinal": 1,
            "stepExecutionId": "skill-fixture-workflow:skill-fixture-run:implement:execution:1",
            "runtimeContextPolicy": "fresh_agent_run",
        },
        parameters={"selectedSkill": "pr-resolver"},
    )
    workspace = tmp_path / "workspaces" / "run-snap" / "repo"
    workspace.mkdir(parents=True)

    captured_args: tuple[object, ...] = ()

    class _FakeProcess:
        def __init__(self) -> None:
            self.pid = 4242
            self.returncode = 0
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*args, **_kwargs):
        nonlocal captured_args
        captured_args = args
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    _record, process, _cleanup, _deferred = await launcher.launch(
        run_id="run-snap",
        request=request,
        profile=profile,
        workspace_path=str(workspace),
    )
    await process.wait()

    # The §14.5 activation summary is prepended to instruction_ref and
    # delivered to the Claude CLI via -p.
    prompt_args = [arg for arg in captured_args if isinstance(arg, str)]
    assert any("Active MoonMind skill snapshot:" in arg for arg in prompt_args)
    assert any("Selected skill: pr-resolver" in arg for arg in prompt_args)
    assert any("Resolve the PR." in arg for arg in prompt_args)

    # Materialization landed in the run-scoped backing store, not in the repo.
    backing_dir = (
        workspace.parent / "runtime" / "skills_active" / "snap-claude-1"
    )
    assert (backing_dir / "_manifest.json").is_file()
    assert (backing_dir / "pr-resolver" / "SKILL.md").is_file()

    # The canonical alias .agents/skills resolves to the backing store.
    agents_skills = workspace / ".agents" / "skills"
    assert agents_skills.is_symlink()
    assert agents_skills.resolve() == backing_dir.resolve()


@pytest.mark.asyncio
async def test_launch_adds_trusted_jira_tool_hint_for_claude_jira_skill(
    tmp_path, monkeypatch
):
    """Claude Code direct launches must receive the trusted Jira tool surface hint."""

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    snapshot_payload, skill_payloads = _build_skill_snapshot_artifact(
        "snap-jira-1", ["jira-issue-creator"]
    )
    artifact_service = _SkillArtifactService(
        {"resolved-set-jira": snapshot_payload, **skill_payloads}
    )
    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store, artifact_service=artifact_service)

    profile = _make_profile(
        runtime_id="claude_code", command_template=["claude", "-p"]
    )
    request = _make_request(
        instruction_ref="Create THOR stories.",
        resolved_skillset_ref="resolved-set-jira",
        step_execution={
            "workflowId": "skill-fixture-workflow",
            "runId": "skill-fixture-run",
            "logicalStepId": "implement",
            "executionOrdinal": 1,
            "stepExecutionId": "skill-fixture-workflow:skill-fixture-run:implement:execution:1",
            "runtimeContextPolicy": "fresh_agent_run",
        },
        parameters={
            "selectedSkill": "jira-issue-creator",
            "storyBreakdownPath": "artifacts/story-breakdowns/demo/stories.json",
        },
    )
    workspace = tmp_path / "workspaces" / "run-jira" / "repo"
    workspace.mkdir(parents=True)

    captured_args: tuple[object, ...] = ()

    class _FakeProcess:
        def __init__(self) -> None:
            self.pid = 4244
            self.returncode = 0
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*args, **_kwargs):
        nonlocal captured_args
        captured_args = args
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    _record, process, _cleanup, _deferred = await launcher.launch(
        run_id="run-jira",
        request=request,
        profile=profile,
        workspace_path=str(workspace),
    )
    await process.wait()

    prompt_args = [arg for arg in captured_args if isinstance(arg, str)]
    assert any("Active MoonMind skill snapshot:" in arg for arg in prompt_args)
    assert any("Selected skill: jira-issue-creator" in arg for arg in prompt_args)
    assert any("MoonMind trusted Jira tools:" in arg for arg in prompt_args)
    assert any("POST $MOONMIND_URL/mcp/tools/call" in arg for arg in prompt_args)
    assert any("jira.create_issue" in arg for arg in prompt_args)
    assert any(
        "artifacts/story-breakdowns/demo/stories.json" in arg for arg in prompt_args
    )


@pytest.mark.asyncio
async def test_launch_preserves_missing_instruction_ref_without_jira_skill(
    tmp_path, monkeypatch
):
    """Non-Jira launches should not normalize a missing instruction ref to blank."""

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(
        store, artifact_service=_SkillArtifactService({})
    )

    profile = _make_profile(
        runtime_id="claude_code", command_template=["claude", "-p"]
    )
    request = _make_request(instruction_ref=None, parameters={})
    workspace = tmp_path / "workspaces" / "run-no-jira" / "repo"
    workspace.mkdir(parents=True)

    class _FakeProcess:
        def __init__(self) -> None:
            self.pid = 4245
            self.returncode = 0
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*_args, **_kwargs):
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    _record, process, _cleanup, _deferred = await launcher.launch(
        run_id="run-no-jira",
        request=request,
        profile=profile,
        workspace_path=str(workspace),
    )
    await process.wait()

    assert request.instruction_ref is None


@pytest.mark.asyncio
@pytest.mark.parametrize("remediation", [False, True])
async def test_launch_skips_skill_projection_when_no_snapshot_ref(
    tmp_path, monkeypatch, remediation
):
    """Skip Skill projection while retaining admitted remediation context."""

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(
        store, artifact_service=_SkillArtifactService({})
    )

    profile = _make_profile(
        runtime_id="claude_code", command_template=["claude", "-p"]
    )
    request = _make_request(instruction_ref="Plain task")
    if remediation:
        request.parameters = {
            "metadata": {
                "moonmind": {
                    "remediationCadence": {
                        "cadence": "attempt_scoped_remediation_verification",
                        "role": "moonspec-remediation",
                        "attempt": 3,
                        "maxAttempts": 6,
                    }
                }
            },
            "remediationLoopId": "repair-profile-list",
            "remediationWorkspaceHeadRef": "artifact://candidate/C2",
        }
    workspace = tmp_path / "workspaces" / "run-no-snap" / "repo"
    workspace.mkdir(parents=True)

    class _FakeProcess:
        def __init__(self) -> None:
            self.pid = 4243
            self.returncode = 0
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    captured_args: tuple[object, ...] = ()

    async def _fake_create_subprocess_exec(*args, **_kwargs):
        nonlocal captured_args
        captured_args = args
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )

    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    _record, process, _cleanup, _deferred = await launcher.launch(
        run_id="run-no-snap",
        request=request,
        profile=profile,
        workspace_path=str(workspace),
    )
    await process.wait()

    prompt_args = [arg for arg in captured_args if isinstance(arg, str)]
    if remediation:
        marker = "MoonMind remediation attempt context (JSON):\n"
        matching_prompts = [arg for arg in prompt_args if marker in arg]
        assert len(matching_prompts) == 1
        prompt = matching_prompts[0]
        context, _ = json.JSONDecoder().raw_decode(prompt.split(marker, 1)[1])
        assert context["attempt"] == 3
        assert context["maxAttempts"] == 6
        assert context["remediationWorkspaceHeadRef"] == "artifact://candidate/C2"
        assert "Plain task" in prompt
    else:
        assert "Plain task" in prompt_args
    assert not any(
        "Active MoonMind skill snapshot:" in arg for arg in prompt_args
    )
    assert not (workspace / ".agents" / "skills").exists()


@pytest.mark.asyncio
async def test_launch_fails_fast_when_snapshot_ref_has_no_artifact_service(
    tmp_path, monkeypatch
):
    """A requested skill snapshot requires an artifact service."""

    from moonmind.workflows.skills.run_projection import SkillProjectionError

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)

    profile = _make_profile(
        runtime_id="claude_code", command_template=["claude", "-p"]
    )
    request = _make_request(
        instruction_ref="Resolve.",
        resolved_skillset_ref="missing-service",
        step_execution={
            "workflowId": "skill-fixture-workflow",
            "runId": "skill-fixture-run",
            "logicalStepId": "implement",
            "executionOrdinal": 1,
            "stepExecutionId": "skill-fixture-workflow:skill-fixture-run:implement:execution:1",
            "runtimeContextPolicy": "fresh_agent_run",
        },
        parameters={"selectedSkill": "pr-resolver"},
    )
    workspace = tmp_path / "workspaces" / "run-no-service" / "repo"
    workspace.mkdir(parents=True)

    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    with pytest.raises(SkillProjectionError, match="artifact service is required"):
        await launcher.launch(
            run_id="run-no-service",
            request=request,
            profile=profile,
            workspace_path=str(workspace),
        )


@pytest.mark.asyncio
async def test_launch_fails_fast_when_skill_projection_errors(tmp_path, monkeypatch):
    """Materialization failure surfaces as ``SkillProjectionError`` pre-launch."""

    from moonmind.workflows.skills.run_projection import SkillProjectionError

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    snapshot_payload, _skill_payloads = _build_skill_snapshot_artifact(
        "snap-broken", ["pr-resolver"]
    )

    class _BrokenArtifactService:

        async def read(
            self,
            *,
            artifact_id,
            access: ArtifactAccessContext,
        ) -> tuple[object, bytes]:
            ArtifactAccessContext.require(access)
            if artifact_id == "broken-set":
                return object(), snapshot_payload
            raise OSError("artifact backing store unreachable")

    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(
        store, artifact_service=_BrokenArtifactService()
    )

    profile = _make_profile(
        runtime_id="claude_code", command_template=["claude", "-p"]
    )
    request = _make_request(
        instruction_ref="Resolve.",
        resolved_skillset_ref="broken-set",
        step_execution={
            "workflowId": "skill-fixture-workflow",
            "runId": "skill-fixture-run",
            "logicalStepId": "implement",
            "executionOrdinal": 1,
            "stepExecutionId": "skill-fixture-workflow:skill-fixture-run:implement:execution:1",
            "runtimeContextPolicy": "fresh_agent_run",
        },
        parameters={"selectedSkill": "pr-resolver"},
    )
    workspace = tmp_path / "workspaces" / "run-broken" / "repo"
    workspace.mkdir(parents=True)

    async def _fake_resolve(*args, **kwargs):
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )

    with pytest.raises(SkillProjectionError):
        await launcher.launch(
            run_id="run-broken",
            request=request,
            profile=profile,
            workspace_path=str(workspace),
        )


# ---------------------------------------------------------------------------
# MM-861: generic managed-agent environment variables
# ---------------------------------------------------------------------------


class _GenericEnvFakeProcess:
    def __init__(self, pid: int = 9101) -> None:
        self.pid = pid
        self.returncode = 0
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()

    async def wait(self) -> int:
        return 0

    async def communicate(self) -> tuple[bytes, bytes]:
        return b"", b""


def _patch_generic_env_subprocess(monkeypatch) -> dict[str, str]:
    """Capture the env passed to the spawned managed-agent subprocess."""

    captured_env: dict[str, str] = {}

    async def _fake_resolve(*args, **kwargs):
        return None

    async def _fake_create_subprocess_exec(*_args, **kwargs):
        env = kwargs.get("env")
        if isinstance(env, dict):
            captured_env.clear()
            captured_env.update(env)
        return _GenericEnvFakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    # Avoid privilege-drop chown logic in unit context.
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    return captured_env


@pytest.mark.asyncio
async def test_launch_injects_generic_managed_agent_env_vars(tmp_path, monkeypatch):
    """Every managed agent session receives the four generic env vars (MM-861)."""

    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    captured_env = _patch_generic_env_subprocess(monkeypatch)

    workspace = tmp_path / "workspaces" / "run-generic-env" / "repo"
    workspace.mkdir(parents=True)

    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(command_template=["echo", "hello"])
    request = _make_request()

    _record, process, _cleanup, _deferred = await launcher.launch(
        run_id="run-generic-env",
        request=request,
        profile=profile,
        workspace_path=str(workspace),
    )
    await process.wait()

    run_root = workspace.resolve().parent
    artifacts_dir = run_root / "artifacts" / "run-generic-env"

    assert captured_env["MOONMIND_REPO_DIR"] == str(workspace.resolve())
    assert captured_env["MOONMIND_RUN_ROOT"] == str(run_root)
    assert captured_env["MOONMIND_ARTIFACTS_DIR"] == str(artifacts_dir)
    assert captured_env["CI"] == "1"
    # Artifacts area is created so the session can write to it immediately.
    assert artifacts_dir.is_dir()


@pytest.mark.asyncio
async def test_launch_generic_env_uses_logical_step_id_for_artifacts_dir(
    tmp_path, monkeypatch
):
    """MOONMIND_ARTIFACTS_DIR uses the Step Execution logical step id."""

    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    captured_env = _patch_generic_env_subprocess(monkeypatch)

    workspace = tmp_path / "workspaces" / "run-step-env" / "repo"
    workspace.mkdir(parents=True)

    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)
    profile = _make_profile(command_template=["echo", "hello"])
    request = _make_request(
        step_execution={
            "workflowId": "wf-1",
            "runId": "run-step-env",
            "logicalStepId": "implement",
            "executionOrdinal": 1,
            "stepExecutionId": "wf-1:run-step-env:implement:execution:1",
            "runtimeContextPolicy": "fresh_agent_run",
        }
    )

    _record, process, _cleanup, _deferred = await launcher.launch(
        run_id="run-step-env",
        request=request,
        profile=profile,
        workspace_path=str(workspace),
    )
    await process.wait()

    run_root = workspace.resolve().parent
    assert captured_env["MOONMIND_ARTIFACTS_DIR"] == str(
        run_root / "artifacts" / "implement"
    )
    assert (run_root / "artifacts" / "implement").is_dir()


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime_id", ["claude_code", "codex_cli"])
@pytest.mark.parametrize("repository_shape", ["current", "in_flight", "absent"])
async def test_direct_managed_launch_materializes_scoped_execution_fanout(
    tmp_path, monkeypatch, runtime_id, repository_shape
):
    """Replay mm:91c47b8e through the direct Claude launch environment."""

    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    monkeypatch.setenv("MOONMIND_URL", "http://api:8000")
    captured_env = _patch_generic_env_subprocess(monkeypatch)
    workspace = tmp_path / "workspaces" / "agent-run-1" / "repo"
    workspace.mkdir(parents=True)
    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path / "managed_runs"))
    connection_ref = "repository-connection:operator-selected"
    workspace_spec = {
        "current": {"repositoryTarget": {"connectionRef": connection_ref}},
        "in_flight": {"connectionRef": connection_ref},
        "absent": {},
    }[repository_shape]
    launcher._repository_readiness_boundary = AsyncMock(return_value=None)
    request = _make_request(
        workspace_spec=workspace_spec,
        parameters={"requiredCapabilities": ["execution.fanout"]},
        timeout_policy={"timeout_seconds": 300},
        step_execution={
            "workflowId": "mm:parent",
            "runId": "workflow-run-1",
            "logicalStepId": "batch-workflows",
            "executionOrdinal": 1,
            "stepExecutionId": (
                "mm:parent:workflow-run-1:batch-workflows:execution:1"
            ),
            "runtimeContextPolicy": "fresh_agent_run",
            "skillSourcePolicy": {
                "executionFanout": {
                    "authorized": True,
                    "selectedSkill": "batch-workflows",
                    "sourceKind": "built_in",
                    "reasonCode": "trusted_resolved_skill_requirement",
                }
            },
        },
    )

    _record, process, _cleanup, _deferred = await launcher.launch(
        run_id="agent-run-1",
        workflow_id="mm:parent",
        request=request,
        profile=_make_profile(
            runtime_id=runtime_id,
            command_template=["echo", "hello"],
            env_overrides={"MOONMIND_REPOSITORY_CONNECTION_REF": "repository-connection:stale"},
        ),
        workspace_path=str(workspace),
    )
    await process.wait()

    capability = verify_execution_fanout_capability(
        captured_env["MOONMIND_EXECUTION_FANOUT_BEARER_TOKEN"],
        secret=str(settings.security.JWT_SECRET_KEY),
    )
    assert capability.parent_workflow_id == "mm:parent"
    assert capability.agent_run_id == "agent-run-1"
    assert capability.step_id == "batch-workflows"
    assert capability.session_id == "agent-run-1"
    assert capability.runtime_id == runtime_id
    assert capability.source_kind == "managed_process"
    assert captured_env["MOONMIND_TASK_WORKFLOW_ID"] == "mm:parent"
    assert captured_env["MOONMIND_AGENT_RUN_ID"] == "agent-run-1"
    assert captured_env["MOONMIND_RUNTIME_ID"] == runtime_id
    assert captured_env["MOONMIND_STEP_ID"] == "batch-workflows"
    if repository_shape == "absent":
        assert "MOONMIND_REPOSITORY_CONNECTION_REF" not in captured_env
    else:
        assert captured_env["MOONMIND_REPOSITORY_CONNECTION_REF"] == connection_ref
    # The capability must still be valid at the execution ceiling. It is minted
    # before the broker, workspace ownership changes, and process creation that
    # precede the supervisor starting its clock, so a lifetime of exactly the
    # ceiling can expire while the run is still legally executing.
    budget = resolve_execution_budget(
        agent_kind=request.agent_kind, timeout_policy=request.timeout_policy
    )
    assert capability.expires_at > int(time.time()) + budget.max_seconds


def test_direct_managed_launch_removes_unrequested_ambient_fanout_authority() -> None:
    environment = {
        "MOONMIND_EXECUTION_FANOUT_BEARER_TOKEN": "stale-inline-token",
        "MOONMIND_EXECUTION_FANOUT_BEARER_TOKEN_FILE": "/stale/token-file",
        "MOONMIND_REPOSITORY_CONNECTION_REF": "repository-connection:stale",
    }

    ManagedRuntimeLauncher._materialize_execution_fanout_environment(
        environment=environment,
        request=_make_request(parameters={"requiredCapabilities": []}),
        workflow_id="mm:parent",
        run_id="agent-run-1",
        runtime_id="claude_code",
    )

    assert "MOONMIND_EXECUTION_FANOUT_BEARER_TOKEN" not in environment
    assert "MOONMIND_EXECUTION_FANOUT_BEARER_TOKEN_FILE" not in environment
    assert "MOONMIND_REPOSITORY_CONNECTION_REF" not in environment


def test_direct_managed_launch_scopes_jira_tool_authority_to_jira_steps() -> None:
    request = _make_request(
        parameters={"requiredCapabilities": ["jira", "git"]},
        step_execution={
            "workflowId": "mm:parent",
            "runId": "workflow-run-1",
            "logicalStepId": "verify",
            "executionOrdinal": 1,
            "stepExecutionId": "mm:parent:workflow-run-1:verify:execution:1",
            "runtimeContextPolicy": "fresh_agent_run",
        },
    )
    environment = {
        "MOONMIND_URL": "http://api:8000",
        "MOONMIND_MCP_TOOLS_BEARER_TOKEN_FILE": "/stale/token-file",
    }

    ManagedRuntimeLauncher._materialize_mcp_tools_environment(
        environment=environment,
        request=request,
        workflow_id="mm:parent",
        run_id="agent-run-1",
        runtime_id="claude_code",
    )
    capability = verify_mcp_tool_capability(
        environment["MOONMIND_MCP_TOOLS_BEARER_TOKEN"],
        secret=str(settings.security.JWT_SECRET_KEY),
    )

    assert "MOONMIND_MCP_TOOLS_BEARER_TOKEN_FILE" not in environment
    assert capability.purpose == "jira"
    assert capability.workflow_id == "mm:parent"
    assert capability.agent_run_id == "agent-run-1"
    assert capability.step_id == "verify"
    assert capability.source_kind == "managed_process"

    unrequested = {
        "MOONMIND_URL": "http://api:8000",
        "MOONMIND_MCP_TOOLS_BEARER_TOKEN": "stale-inline-token",
    }
    ManagedRuntimeLauncher._materialize_mcp_tools_environment(
        environment=unrequested,
        request=_make_request(parameters={"requiredCapabilities": ["git"]}),
        workflow_id="mm:parent",
        run_id="agent-run-1",
        runtime_id="claude_code",
    )
    assert "MOONMIND_MCP_TOOLS_BEARER_TOKEN" not in unrequested


def test_direct_managed_launch_rejects_denied_fanout_authorization() -> None:
    request = _make_request(
        parameters={"requiredCapabilities": ["execution.fanout"]},
        step_execution={
            "workflowId": "mm:parent",
            "runId": "workflow-run-1",
            "logicalStepId": "batch-workflows",
            "executionOrdinal": 1,
            "stepExecutionId": (
                "mm:parent:workflow-run-1:batch-workflows:execution:1"
            ),
            "runtimeContextPolicy": "fresh_agent_run",
            "skillSourcePolicy": {
                "executionFanout": {
                    "authorized": False,
                    "selectedSkill": "batch-workflows",
                    "sourceKind": "repo",
                    "reasonCode": "resolved_skill_policy_denied",
                }
            },
        },
    )
    environment: dict[str, str] = {}

    with pytest.raises(ExecutionFanoutCapabilityError, match="not authorized"):
        ManagedRuntimeLauncher._materialize_execution_fanout_environment(
            environment=environment,
            request=request,
            workflow_id="mm:parent",
            run_id="agent-run-1",
            runtime_id="claude_code",
        )

    assert "MOONMIND_EXECUTION_FANOUT_BEARER_TOKEN" not in environment


@pytest.mark.asyncio
async def test_launch_generic_env_overrides_profile_and_passthrough(
    tmp_path, monkeypatch
):
    """Generic vars are MoonMind-owned and identical across project types."""

    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    monkeypatch.setenv("CI", "ci-from-worker-env")
    captured_env = _patch_generic_env_subprocess(monkeypatch)

    workspace = tmp_path / "workspaces" / "run-override" / "repo"
    workspace.mkdir(parents=True)

    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)
    # Both a profile-level env override and a worker-process CI value must be
    # superseded by the MoonMind-owned generic value.
    profile = _make_profile(
        command_template=["echo", "hello"],
        env_overrides={"CI": "0", "MOONMIND_REPO_DIR": "/should/be/overwritten"},
    )
    request = _make_request()

    _record, process, _cleanup, _deferred = await launcher.launch(
        run_id="run-override",
        request=request,
        profile=profile,
        workspace_path=str(workspace),
    )
    await process.wait()

    assert captured_env["CI"] == "1"
    assert captured_env["MOONMIND_REPO_DIR"] == str(workspace.resolve())


def test_build_generic_managed_agent_env_falls_back_to_run_id_without_workspace(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    request = _make_request()

    env = ManagedRuntimeLauncher._build_generic_managed_agent_env(
        run_id="run-no-ws",
        resolved_workspace_path=None,
        request=request,
    )

    # The workspace-less fallback follows the documented
    # ``<MOONMIND_AGENT_RUNTIME_STORE>/<run_id>/...`` convention and does NOT
    # append the internal ``workspaces`` clone segment.
    run_root = (tmp_path / "run-no-ws").resolve()
    assert env["MOONMIND_RUN_ROOT"] == str(run_root)
    assert env["MOONMIND_REPO_DIR"] == str(run_root / "repo")
    assert env["MOONMIND_ARTIFACTS_DIR"] == str(run_root / "artifacts" / "run-no-ws")
    assert env["CI"] == "1"
    assert (run_root / "artifacts" / "run-no-ws").is_dir()
    assert "workspaces" not in env["MOONMIND_RUN_ROOT"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("record_workspace_chown")
async def test_ensure_repo_artifacts_writable_chowns_context_artifacts_when_root(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    workspace = tmp_path / "run-1" / "repo"
    artifacts_dir = workspace / "artifacts"
    (artifacts_dir / "context").mkdir(parents=True)

    chown_calls: list[tuple[object, ...]] = []

    async def _fake_run_checked_command(self, *cmd, **kw):
        if cmd[:2] == ("chown", "-R"):
            chown_calls.append(cmd)
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.ManagedRuntimeLauncher._run_checked_command",
        _fake_run_checked_command,
    )

    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path / "managed_runs"))

    await launcher._ensure_repo_artifacts_writable_by_runtime_user(
        resolved_workspace_path=str(workspace)
    )

    assert chown_calls == [("chown", "-R", "app:app", str(artifacts_dir.resolve()))]


@pytest.mark.asyncio
async def test_ensure_repo_artifacts_writable_rejects_artifacts_symlink_when_root(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    workspace = tmp_path / "run-1" / "repo"
    workspace.mkdir(parents=True)
    target = tmp_path / "sensitive"
    target.mkdir()
    (workspace / "artifacts").symlink_to(target, target_is_directory=True)

    chown_calls: list[tuple[object, ...]] = []

    async def _fake_run_checked_command(self, *cmd, **kw):
        chown_calls.append(cmd)
        return None

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.ManagedRuntimeLauncher._run_checked_command",
        _fake_run_checked_command,
    )

    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path / "managed_runs"))

    with pytest.raises(RuntimeError, match="must not be a symlink"):
        await launcher._ensure_repo_artifacts_writable_by_runtime_user(
            resolved_workspace_path=str(workspace)
        )

    assert chown_calls == []


def test_sanitize_artifacts_step_segment_blocks_traversal():
    sanitized = ManagedRuntimeLauncher._sanitize_artifacts_step_segment(
        "../../etc/passwd"
    )
    assert ".." not in sanitized
    assert "/" not in sanitized
    assert sanitized
    # An empty/degenerate segment never collapses to a traversal token.
    assert ManagedRuntimeLauncher._sanitize_artifacts_step_segment("..") == "step"
    assert ManagedRuntimeLauncher._sanitize_artifacts_step_segment("") == "step"


@pytest.mark.asyncio
@pytest.mark.usefixtures("record_workspace_chown")
async def test_launch_chowns_external_artifacts_dir_on_privilege_drop(
    tmp_path, monkeypatch
):
    """For external workspaces the artifacts dir lives outside the chowned
    ownership root, so it must be chowned explicitly to avoid a PermissionError
    when privileges are dropped to the app user (MM-861)."""

    class _FakeProcess:
        pid = 9223
        returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*args, **kwargs):
        return _FakeProcess()

    async def _fake_resolve(*args, **kwargs):
        return None

    chown_calls: list[tuple[object, ...]] = []

    async def _fake_run_checked_command(self, *cmd, **kw):
        if cmd[:2] == ("chown", "-R"):
            chown_calls.append(cmd)
        return None

    original_exists = Path.exists

    def _mock_exists(self):
        if str(self) == "/home/app/.claude.json":
            return True
        return original_exists(self)

    monkeypatch.setattr(Path, "exists", _mock_exists)
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.ManagedRuntimeLauncher._run_checked_command",
        _fake_run_checked_command,
    )
    # Simulate running as root so the privilege-drop chown path runs.
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)

    # An external workspace (NOT under a ``workspaces`` parent) whose repo dir
    # is the chown ownership root; its sibling artifacts dir falls outside it.
    workspace = tmp_path / "shared" / "checkout"
    workspace.mkdir(parents=True)
    (workspace / ".git").mkdir()

    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude", "-p", "hello"],
        env_overrides={},
        passthrough_env_keys=[],
    )

    _record, process, _cleanup, _deferred = await launcher.launch(
        run_id="run-external-ws",
        request=_make_request(),
        profile=profile,
        workspace_path=str(workspace),
    )
    await process.wait()

    run_root = workspace.resolve().parent
    artifacts_dir = run_root / "artifacts" / "run-external-ws"

    chowned_targets = {str(call[-1]) for call in chown_calls}
    # The repo subtree is chowned as the ownership root...
    assert str(workspace.resolve()) in chowned_targets
    # ...and the out-of-tree artifacts dir is chowned explicitly to app:app.
    assert str(artifacts_dir) in chowned_targets
    artifacts_chown = next(
        call for call in chown_calls if str(call[-1]) == str(artifacts_dir)
    )
    assert "app:app" in artifacts_chown
    assert artifacts_dir.is_dir()


@pytest.mark.asyncio
@pytest.mark.usefixtures("record_workspace_chown")
async def test_launch_skips_redundant_artifacts_chown_for_internal_workspace(
    tmp_path, monkeypatch
):
    """When the workspace lives under the run root, the recursive ownership-root
    chown already covers the artifacts dir, so no second chown is issued."""

    class _FakeProcess:
        pid = 9224
        returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*args, **kwargs):
        return _FakeProcess()

    async def _fake_resolve(*args, **kwargs):
        return None

    chown_calls: list[tuple[object, ...]] = []

    async def _fake_run_checked_command(self, *cmd, **kw):
        if cmd[:2] == ("chown", "-R"):
            chown_calls.append(cmd)
        return None

    original_exists = Path.exists

    def _mock_exists(self):
        if str(self) == "/home/app/.claude.json":
            return True
        return original_exists(self)

    monkeypatch.setattr(Path, "exists", _mock_exists)
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _fake_resolve,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.ManagedRuntimeLauncher._run_checked_command",
        _fake_run_checked_command,
    )
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    store = ManagedRunStore(tmp_path / "managed_runs")
    launcher = ManagedRuntimeLauncher(store)

    workspace = tmp_path / "workspaces" / "run-internal-ws" / "repo"
    workspace.mkdir(parents=True)
    (workspace / ".git").mkdir()

    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude", "-p", "hello"],
        env_overrides={},
        passthrough_env_keys=[],
    )

    _record, process, _cleanup, _deferred = await launcher.launch(
        run_id="run-internal-ws",
        request=_make_request(),
        profile=profile,
        workspace_path=str(workspace),
    )
    await process.wait()

    # Only the single ownership-root chown; the artifacts dir is already covered.
    assert len(chown_calls) == 1
    assert str(workspace.resolve().parent) in {str(call[-1]) for call in chown_calls}


# --- MoonLadderStudios/MoonMind#4023: launches use the selected repository
# connection, never a search of ambient credentials; scratch needs no GitHub. ---


def _recorded_connection(
    connection_id: str, credential: dict[str, object]
) -> RepositoryConnection:
    return RepositoryConnection.model_validate(
        {
            "schemaVersion": "moonmind.repository-connection.v1",
            "id": connection_id,
            "provider": "git",
            "displayName": "Recorded GitHub connection",
            "endpointRef": "https://github.com",
            "allowedOperations": ["read", "write", "branch_write", "review_request"],
            "clientPolicy": {
                "pinnedVersion": "0.0.0-recorded-elsewhere",
                "toolBundleRef": "repository-client:git-system",
                "executableSha256": "sha256:recorded-elsewhere",
            },
            "credential": credential,
            "ownership": {"ownerRef": "system:deployment", "scopeType": "system"},
            "hostingService": "github",
        }
    )


async def _request_github_token(
    launcher: ManagedRuntimeLauncher, request: AgentExecutionRequest
) -> str | None:
    """The token a launch of ``request`` would carry, from one selection read."""

    return await launcher._selected_github_token(
        request, await launcher._select_request_github_access(request)
    )


def _capture_launch_env(monkeypatch) -> dict[str, str]:
    captured_env: dict[str, str] = {}

    class _FakeProcess:
        pid = 4023
        returncode = 0

        async def wait(self) -> int:
            return 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def _fake_create_subprocess_exec(*_args, **kwargs):
        env = kwargs.get("env")
        if isinstance(env, dict):
            captured_env.update(env)
        return _FakeProcess()

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.asyncio.create_subprocess_exec",
        _fake_create_subprocess_exec,
    )
    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.shutil.which",
        lambda command: "/usr/bin/gh" if command == "gh" else None,
    )
    return captured_env


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_context", [False, True])
async def test_scratch_launch_receives_no_github_credential(tmp_path, monkeypatch, adapter_context):
    monkeypatch.setenv("MOONMIND_AGENT_RUNTIME_STORE", str(tmp_path))
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token-A")
    monkeypatch.setenv("GH_TOKEN", "ambient-token-A")
    captured_env = _capture_launch_env(monkeypatch)

    async def _unexpected_resolve(*_args, **_kwargs):
        raise AssertionError("scratch launches must not resolve a GitHub token")

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.launcher.resolve_github_token_for_launch",
        _unexpected_resolve,
    )
    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path))
    # This boundary test captures credential selection, not socket transport.
    # Broker socket behavior has independent tests in test_github_auth_broker.
    launcher._github_auth_brokers.start = AsyncMock()
    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude", "-p", "hello"],
        passthrough_env_keys=[],
        secret_refs={},
    )

    if adapter_context:
        from moonmind.workflows.adapters.managed_agent_adapter import (
            build_managed_profile_launch_context,
        )

        context = build_managed_profile_launch_context(
            profile={"profile_id": "claude-profile"},
            runtime_for_profile="claude_code",
            workflow_id="scratch-workflow",
            default_credential_source="oauth_volume",
        )
        profile = profile.model_copy(update={"passthrough_env_keys": context.passthrough_env_keys})

    _record, process, _cleanup, _deferred = await launcher.launch(
        run_id="run-scratch-4023", request=_make_request(), profile=profile
    )
    await process.wait()

    assert captured_env
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        assert name not in captured_env


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_context", [False, True])
async def test_recorded_default_connection_wins_over_ambient_launch_token(
    tmp_path, monkeypatch, adapter_context
):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token-A")
    monkeypatch.setenv("GH_TOKEN", "ambient-token-A")
    monkeypatch.setenv("SELECTED_GITHUB_PAT", "selected-token-B")
    _record_connections(
        monkeypatch,
        {
            "repository-connection:git-default": _recorded_connection(
                "repository-connection:git-default",
                {
                    "source": "secret_ref",
                    "credentialRef": {"provider": "env", "key": "SELECTED_GITHUB_PAT"},
                },
            )
        },
    )
    captured_env = _capture_launch_env(monkeypatch)
    source_repo = tmp_path / "source-repo"
    subprocess.run(["git", "init", str(source_repo)], check=True, capture_output=True)
    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path))
    # This boundary test captures credential selection, not socket transport.
    # Broker socket behavior has independent tests in test_github_auth_broker.
    launcher._github_auth_brokers.start = AsyncMock()
    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude", "-p", "hello"],
        passthrough_env_keys=[],
        secret_refs={},
    )

    if adapter_context:
        from moonmind.workflows.adapters.managed_agent_adapter import (
            build_managed_profile_launch_context,
        )

        context = build_managed_profile_launch_context(
            profile={"profile_id": "claude-profile"},
            runtime_for_profile="claude_code",
            workflow_id="repository-workflow",
            default_credential_source="oauth_volume",
        )
        profile = profile.model_copy(update={"passthrough_env_keys": context.passthrough_env_keys})

    _record, process, _cleanup, _deferred = await launcher.launch(
        run_id="run-selected-4023",
        request=_make_request(workspace_spec={"repository": str(source_repo)}),
        profile=profile,
    )
    await process.wait()

    assert captured_env["GITHUB_TOKEN"] == "selected-token-B"
    assert launcher._github_auth_brokers.start.await_args.kwargs["token"] == "selected-token-B"
    assert "GH_TOKEN" not in captured_env


def _git_target_request(connection_ref: str, *, publish_mode: str = "none"):
    return _make_request(
        workspace_spec={
            "repository": "MoonLadderStudios/MoonMind",
            "repositoryTarget": {
                "provider": "git",
                "connectionRef": connection_ref,
                "repository": {"name": "MoonLadderStudios/MoonMind"},
                "branch": {"name": "main"},
            },
        },
        parameters={"publishMode": publish_mode},
    )


def _ready_launcher(tmp_path) -> ManagedRuntimeLauncher:
    evidence = RepositoryClientEvidence(
        toolBundleRef="repository-client:git-system",
        clientVersion="2.46.0",
        executableSha256="sha256:git",
    )
    launcher = ManagedRuntimeLauncher(
        ManagedRunStore(tmp_path / "managed_runs"),
        repository_client_policy=RepositoryClientPolicy(
            pinnedVersion=evidence.client_version,
            toolBundleRef=evidence.tool_bundle_ref,
            executableSha256=evidence.executable_sha256,
        ),
    )
    launcher._observe_git_client = AsyncMock(return_value=evidence)
    launcher._observe_git_remote_tip = AsyncMock(return_value="abcdef0123456789")
    return launcher


@pytest.mark.asyncio
async def test_selected_connection_failure_blocks_readiness_without_fallback(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token-A")
    monkeypatch.delenv("SELECTED_GITHUB_PAT", raising=False)
    _record_connections(
        monkeypatch,
        {
            "repository-connection:git-default": _recorded_connection(
                "repository-connection:git-default",
                {
                    "source": "secret_ref",
                    "credentialRef": {"provider": "env", "key": "SELECTED_GITHUB_PAT"},
                },
            )
        },
    )
    launcher = _ready_launcher(tmp_path)

    with pytest.raises(
        RepositoryContractError, match="REPOSITORY_CREDENTIAL_UNAVAILABLE"
    ) as excinfo:
        await launcher._ensure_repository_ready_for_launch(
            _git_target_request("repository-connection:git-default"), None
        )

    assert "env://SELECTED_GITHUB_PAT" in str(excinfo.value)
    assert "ambient-token-A" not in str(excinfo.value)


@pytest.mark.asyncio
async def test_explicit_recorded_connection_is_selected_among_several(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token-A")
    monkeypatch.setenv("TEAM_A_PAT", "team-a-token")
    monkeypatch.setenv("TEAM_B_PAT", "team-b-token")
    loaded = _record_connections(
        monkeypatch,
        {
            ref: _recorded_connection(
                ref,
                {
                    "source": "secret_ref",
                    "credentialRef": {"provider": "env", "key": key},
                },
            )
            for ref, key in (
                ("repository-connection:team-a", "TEAM_A_PAT"),
                ("repository-connection:team-b", "TEAM_B_PAT"),
            )
        },
    )
    launcher = _ready_launcher(tmp_path)
    request = _git_target_request("repository-connection:team-b")

    resolved = await launcher._ensure_repository_ready_for_launch(request, None)
    token = await _request_github_token(launcher, request)

    assert resolved is not None
    assert resolved.connection_ref == "repository-connection:team-b"
    assert token == "team-b-token"
    assert set(loaded) == {"repository-connection:team-b"}


@pytest.mark.asyncio
async def test_selected_github_app_connection_reaches_launch_over_ambient_and_default(
    tmp_path, monkeypatch
):
    """#4003/#4011: a selected App connection issues through bound acquisition.

    The launcher uses the App installation token of the selected connection
    B, restricted to the target repository and its admitted operations,
    instead of failing closed or reading the ambient token or default PAT A.
    """

    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token-A")
    monkeypatch.setenv("DEFAULT_PAT_A", "default-token-A")
    app_connection = _recorded_connection(
        "repository-connection:app-b",
        {
            "source": "github_app",
            "appRef": "github-app:moonmind-test",
            "installationRef": "installation:123",
        },
    ).model_copy(update={"allowed_repository_ids": ("MoonLadderStudios/MoonMind",)})
    loaded = _record_connections(
        monkeypatch,
        {
            "repository-connection:git-default": _recorded_connection(
                "repository-connection:git-default",
                {
                    "source": "secret_ref",
                    "credentialRef": {"provider": "env", "key": "DEFAULT_PAT_A"},
                },
            ),
            "repository-connection:app-b": app_connection,
        },
    )
    secret_reads: list[str] = []

    async def _no_secret_ref(ref: str, **_kwargs):
        secret_reads.append(ref)
        raise AssertionError("an App launch must not read a PAT SecretRef")

    monkeypatch.setattr(
        "moonmind.auth.github_credentials._resolve_secret_ref_with_revision",
        _no_secret_ref,
    )
    issued = _app_provider_edge(monkeypatch, "ghs_selected_app_b")
    launcher = _ready_launcher(tmp_path)
    request = _git_target_request("repository-connection:app-b", publish_mode="pr")

    resolved = await launcher._ensure_repository_ready_for_launch(request, None)
    token = await _request_github_token(launcher, request)

    assert resolved is not None
    assert resolved.connection_ref == "repository-connection:app-b"
    assert token == "ghs_selected_app_b"
    assert set(loaded) == {"repository-connection:app-b"}
    assert secret_reads == []
    assert issued
    for payload in issued:
        # Issuance is narrowed to the target repository and the connection's
        # admitted operations; nothing is requested without restrictions.
        assert payload["repositories"] == ["MoonMind"]
        assert payload["permissions"]["contents"] == "write"
        assert payload["permissions"]["pull_requests"] == "write"


@pytest.mark.asyncio
async def test_launched_github_app_token_renews_through_the_selected_connection(
    tmp_path, monkeypatch
):
    """#4011: a launch hands its broker a renewal of the selected App access.

    Git/gh in a run longer than one installation token re-issue through the
    same recorded connection, restricted as at launch, and never through the
    ambient token or another connection. A PAT selection has no renewal.
    """

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token-A")
    _capture_launch_env(monkeypatch)
    connections = {
        "repository-connection:git-default": _recorded_connection(
            "repository-connection:git-default",
            {
                "source": "github_app",
                "appRef": "github-app:moonmind-test",
                "installationRef": "installation:123",
            },
        ).model_copy(
            update={"allowed_repository_ids": ("MoonLadderStudios/MoonMind",)}
        )
    }
    _record_connections(monkeypatch, connections)
    issued = _app_provider_edge(monkeypatch, [f"ghs_{n}" for n in range(1, 10)])
    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path))
    launcher._github_auth_brokers.start = AsyncMock()
    workspace_root = tmp_path / "workspaces" / "app-run" / "repo"
    workspace_root.mkdir(parents=True)
    (workspace_root / ".git").mkdir()
    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude", "-p", "hello"],
        env_overrides={},
        passthrough_env_keys=[],
        secret_refs={},
    )

    _record, process, _cleanup, _deferred = await launcher.launch(
        run_id="app-run",
        request=_make_request(
            workspace_spec={"repository": "MoonLadderStudios/MoonMind"}
        ),
        profile=profile,
        workspace_path=str(workspace_root),
    )
    await process.wait()

    start = launcher._github_auth_brokers.start.await_args.kwargs
    assert start["token"].startswith("ghs_")
    assert start["expires_at"] is not None
    launch_issuances = len(issued)
    renewed_token, renewed_expiry = await start["renew"]()
    assert renewed_token == f"ghs_{launch_issuances + 1}" != start["token"]
    assert renewed_expiry is not None
    # One re-issuance, restricted exactly as at launch.
    assert len(issued) == launch_issuances + 1
    assert issued[-1] == issued[0]

    # The recorded connection changed to another account mid-run: renewal
    # fails closed instead of switching accounts.
    connections["repository-connection:git-default"] = connections[
        "repository-connection:git-default"
    ].model_copy(update={"id": "repository-connection:other-account"})
    with pytest.raises(RepositoryContractError, match="REPOSITORY_CONNECTION_MISMATCH"):
        await start["renew"]()
    assert len(issued) == launch_issuances + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime_id", ["claude_code", "codex_cli"])
async def test_expiring_app_token_reaches_nested_login_shells_only_through_broker(
    tmp_path, monkeypatch, runtime_id
):
    """#4011: an App token is never exported as a static env value.

    claude_code and codex_cli run tools in nested ``bash -lc`` shells whose
    profile resets PATH. Those shells still resolve the renewing gh wrapper
    and Git credential helper, so no consumer holds a token that lapses
    about an hour into the run.
    """

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token-A")
    captured_env = _capture_launch_env(monkeypatch)
    _record_connections(
        monkeypatch,
        {
            "repository-connection:git-default": _recorded_connection(
                "repository-connection:git-default",
                {
                    "source": "github_app",
                    "appRef": "github-app:moonmind-test",
                    "installationRef": "installation:123",
                },
            ).model_copy(
                update={"allowed_repository_ids": ("MoonLadderStudios/MoonMind",)}
            )
        },
    )
    _app_provider_edge(monkeypatch, [f"ghs_{n}" for n in range(1, 10)])
    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path))
    launcher._github_auth_brokers.start = AsyncMock()
    workspace_root = tmp_path / "workspaces" / "app-run" / "repo"
    workspace_root.mkdir(parents=True)
    subprocess.run(
        ["git", "init", str(workspace_root)], check=True, capture_output=True
    )
    profile = _make_profile(
        runtime_id=runtime_id,
        command_template=[runtime_id, "hello"],
        env_overrides={},
        passthrough_env_keys=[],
        secret_refs={},
    )

    _record, process, _cleanup, _deferred = await launcher.launch(
        run_id="app-run",
        request=_make_request(
            workspace_spec={"repository": "MoonLadderStudios/MoonMind"}
        ),
        profile=profile,
        workspace_path=str(workspace_root),
    )
    await process.wait()

    assert launcher._github_auth_brokers.start.await_args.kwargs["renew"]
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "WORKFLOW_GITHUB_TOKEN"):
        assert name not in captured_env
    assert not any(
        value.startswith("ghs_") or value == "ambient-token-A"
        for value in captured_env.values()
    )

    bin_dir = workspace_root.parent / ".moonmind" / "bin"
    # A login shell whose profile resets PATH, as Debian's /etc/profile does.
    home = tmp_path / "home"
    home.mkdir()
    (home / ".profile").write_text("PATH=/usr/bin:/bin\nexport PATH\n")
    nested = subprocess.run(
        [
            "bash",
            "-lc",
            "command -v gh; git config --get-all credential.helper",
        ],
        cwd=workspace_root,
        env={**captured_env, "HOME": str(home)},
        check=True,
        capture_output=True,
        text=True,
    )
    resolved_gh, *helpers = nested.stdout.splitlines()
    assert resolved_gh == str(bin_dir / "gh")
    assert helpers and all("git-credential-moonmind" in h for h in helpers)


@pytest.mark.asyncio
async def test_selected_github_app_issuance_failure_blocks_launch_without_fallback(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token-A")
    app_connection = _recorded_connection(
        "repository-connection:app-b",
        {
            "source": "github_app",
            "appRef": "github-app:moonmind-test",
            "installationRef": "installation:123",
        },
    ).model_copy(update={"allowed_repository_ids": ("acme/other",)})
    _record_connections(monkeypatch, {"repository-connection:app-b": app_connection})
    issued = _app_provider_edge(monkeypatch, "ghs_must_not_issue")
    launcher = _ready_launcher(tmp_path)
    request = _git_target_request("repository-connection:app-b")

    with pytest.raises(
        RepositoryContractError, match="REPOSITORY_CREDENTIAL_UNAVAILABLE"
    ) as excinfo:
        await _request_github_token(launcher, request)

    assert issued == []
    assert "repository-connection:app-b" in str(excinfo.value)
    assert "ambient-token-A" not in str(excinfo.value)


@pytest.mark.asyncio
async def test_unrecorded_explicit_connection_is_unavailable_not_default(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token-A")
    launcher = _ready_launcher(tmp_path)

    with pytest.raises(
        RepositoryContractError, match="REPOSITORY_CONNECTION_UNAVAILABLE"
    ) as excinfo:
        await launcher._ensure_repository_ready_for_launch(
            _git_target_request("repository-connection:team-missing"), None
        )

    # The correction is one the operator can apply today: there is no
    # Source Control settings surface to add the connection under.
    assert "select a recorded connection" in str(excinfo.value)
    assert "Source Control" not in str(excinfo.value)


@pytest.mark.asyncio
async def test_unreadable_connection_record_blocks_instead_of_using_default(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token-A")

    async def _unreadable(_connection_ref: str, **_kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.managed_api_key_resolve."
        "load_repository_connection_for_launch",
        _unreadable,
    )
    launcher = _ready_launcher(tmp_path)

    with pytest.raises(
        RepositoryContractError, match="REPOSITORY_CONNECTION_UNAVAILABLE"
    ):
        await launcher._ensure_repository_ready_for_launch(
            _git_target_request("repository-connection:git-default"), None
        )


@pytest.mark.asyncio
async def test_worker_startup_does_not_persist_an_always_on_default_alias(tmp_path):
    store = ManagedRunStore(tmp_path / "managed_runs")
    ManagedRuntimeLauncher(
        store,
        repository_client_policy=RepositoryClientPolicy(
            pinnedVersion="2.46.0",
            toolBundleRef="repository-client:git-system",
            executableSha256="sha256:git",
        ),
    )

    assert not (
        store.store_root.parent / "repository_connections" / "git-default.json"
    ).exists()


@pytest.mark.asyncio
async def test_recorded_schedule_target_reads_the_migrated_default_connection(
    tmp_path, monkeypatch
):
    """A schedule recorded before #4023 keeps its target bytes and identity.

    Its ``repository-connection:git-default`` reference resolves to the
    migrated typed connection; no schedule recreation is required and the
    ambient token is not used.
    """

    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token-A")
    _record_connections(
        monkeypatch,
        {
            "repository-connection:git-default": _recorded_connection(
                "repository-connection:git-default",
                {
                    "source": "secret_ref",
                    "credentialRef": {"provider": "db", "key": "GITHUB_TOKEN"},
                },
            )
        },
    )
    resolved_refs: list[str] = []

    async def _fake_secret(ref: str, **_kwargs) -> tuple[str, str]:
        resolved_refs.append(ref)
        return "migrated-settings-token", "fixture-managed-revision"

    monkeypatch.setattr(
        "moonmind.auth.github_credentials._resolve_secret_ref_with_revision",
        _fake_secret,
    )
    recorded_schedule_target = json.loads(
        '{"provider": "git", "connectionRef": "repository-connection:git-default",'
        ' "repository": {"name": "MoonLadderStudios/MoonMind"},'
        ' "branch": {"name": "main"}}'
    )
    request = _make_request(
        workspace_spec={
            "repository": "MoonLadderStudios/MoonMind",
            "repositoryTarget": recorded_schedule_target,
        },
        parameters={"publishMode": "none"},
    )
    launcher = _ready_launcher(tmp_path)

    resolved = await launcher._ensure_repository_ready_for_launch(request, None)
    token = await _request_github_token(launcher, request)

    assert resolved is not None
    assert resolved.connection_ref == "repository-connection:git-default"
    assert token == "migrated-settings-token"
    assert set(resolved_refs) == {"db://GITHUB_TOKEN"}
    assert request.workspace_spec["repositoryTarget"] == recorded_schedule_target


@pytest.mark.asyncio
async def test_unconfigured_default_suspends_only_authenticated_repository_work(
    tmp_path, monkeypatch
):
    from moonmind.config.settings import settings as app_settings

    monkeypatch.setattr(app_settings.github, "github_token_secret_ref", None)
    for name in (
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "WORKFLOW_GITHUB_TOKEN",
        "GITHUB_TOKEN_SECRET_REF",
        "WORKFLOW_GITHUB_TOKEN_SECRET_REF",
        "MOONMIND_GITHUB_TOKEN_REF",
    ):
        monkeypatch.delenv(name, raising=False)
    launcher = _ready_launcher(tmp_path)

    with pytest.raises(
        RepositoryContractError, match="REPOSITORY_CREDENTIAL_UNAVAILABLE"
    ) as excinfo:
        await launcher._ensure_repository_ready_for_launch(
            _git_target_request("repository-connection:git-default"), None
        )

    assert "GITHUB_TOKEN" in str(excinfo.value)
    assert launcher._request_uses_github(_make_request()) is False


@pytest.mark.asyncio
async def test_deleted_default_connection_blocks_instead_of_deriving_it(
    tmp_path, monkeypatch
):
    from moonmind.workflows.executions.repository_contract import (
        REPOSITORY_DENIED,
        RepositoryRouteError,
    )

    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token-A")

    async def _deleted(connection_ref: str, **_kwargs):
        raise RepositoryRouteError(REPOSITORY_DENIED, f"{connection_ref} was deleted")

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.managed_api_key_resolve."
        "load_repository_connection_for_launch",
        _deleted,
    )
    launcher = _ready_launcher(tmp_path)

    with pytest.raises(
        RepositoryContractError, match="REPOSITORY_CONNECTION_UNAVAILABLE"
    ) as excinfo:
        await launcher._ensure_repository_ready_for_launch(
            _git_target_request("repository-connection:git-default"), None
        )

    assert "was deleted" in str(excinfo.value)


def _clear_deployment_github_env(monkeypatch) -> None:
    from moonmind.config.settings import settings as app_settings

    monkeypatch.setattr(app_settings.github, "github_token_secret_ref", None)
    for name in (
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "WORKFLOW_GITHUB_TOKEN",
        "GITHUB_TOKEN_SECRET_REF",
        "WORKFLOW_GITHUB_TOKEN_SECRET_REF",
        "MOONMIND_GITHUB_TOKEN_REF",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.asyncio
async def test_legacy_repository_launch_stops_when_the_default_credential_fails(
    tmp_path, monkeypatch
):
    """A recorded bare-repository request fails closed, as targets and sessions do."""

    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token-A")
    monkeypatch.delenv("SELECTED_GITHUB_PAT", raising=False)
    _record_connections(
        monkeypatch,
        {
            "repository-connection:git-default": _recorded_connection(
                "repository-connection:git-default",
                {
                    "source": "secret_ref",
                    "credentialRef": {"provider": "env", "key": "SELECTED_GITHUB_PAT"},
                },
            )
        },
    )
    launcher = _ready_launcher(tmp_path)

    with pytest.raises(
        RepositoryContractError, match="REPOSITORY_CREDENTIAL_UNAVAILABLE"
    ) as excinfo:
        await launcher.launch(
            run_id="run-legacy-default-4023",
            request=_make_request(
                workspace_spec={"repository": "MoonLadderStudios/MoonMind"}
            ),
            profile=_make_profile(command_template=["echo", "hello"]),
        )

    assert "env://SELECTED_GITHUB_PAT" in str(excinfo.value)
    assert "ambient-token-A" not in str(excinfo.value)
    assert not (tmp_path / "workspaces").exists()


@pytest.mark.asyncio
async def test_legacy_repository_request_without_github_configuration_is_anonymous(
    tmp_path, monkeypatch
):
    _clear_deployment_github_env(monkeypatch)
    launcher = _ready_launcher(tmp_path)

    token = await _request_github_token(
        launcher,
        _make_request(workspace_spec={"repository": "MoonLadderStudios/MoonMind"}),
    )

    assert token is None


@pytest.mark.asyncio
async def test_launch_uses_one_read_of_the_selected_connection_and_credential(
    tmp_path, monkeypatch
):
    """Readiness and the runtime receive the same credential read (#4023)."""

    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-token-A")
    loaded = _record_connections(
        monkeypatch,
        {
            "repository-connection:team-b": _recorded_connection(
                "repository-connection:team-b",
                {
                    "source": "secret_ref",
                    "credentialRef": {"provider": "env", "key": "TEAM_B_PAT"},
                },
            )
        },
    )
    reads: list[str] = []

    async def _rotating_secret(ref: str, **_kwargs) -> str:
        # Every read observes the next rotation of the selected secret.
        reads.append(ref)
        return f"team-b-token-{len(reads)}"

    monkeypatch.setattr(
        "moonmind.workflows.temporal.runtime.managed_api_key_resolve."
        "resolve_managed_api_key_reference",
        _rotating_secret,
    )
    captured_env = _capture_launch_env(monkeypatch)
    launcher = _ready_launcher(tmp_path)
    workspace = tmp_path / "workspaces" / "run-one-read-4023" / "repo"
    (workspace / ".git").mkdir(parents=True)
    profile = _make_profile(
        runtime_id="claude_code",
        command_template=["claude", "-p", "hello"],
        passthrough_env_keys=[],
        secret_refs={},
    )

    _record, process, _cleanup, _deferred = await launcher.launch(
        run_id="run-one-read-4023",
        request=_git_target_request("repository-connection:team-b"),
        profile=profile,
        workspace_path=str(workspace),
    )
    await process.wait()

    assert loaded == ["repository-connection:team-b"]
    assert reads == ["env://TEAM_B_PAT"]
    assert captured_env["GITHUB_TOKEN"] == "team-b-token-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("link_level", ["repo", "run", "workspaces"])
async def test_prepare_workspace_rejects_symlinked_authority(tmp_path, link_level):
    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path / "managed_runs"))
    root = tmp_path / "workspaces"
    run = root / "run-1"
    repo = run / "repo"
    repo.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    if link_level == "repo":
        repo.rmdir()
        repo.symlink_to(outside, target_is_directory=True)
    elif link_level == "run":
        repo.rmdir()
        run.rmdir()
        run.symlink_to(outside, target_is_directory=True)
    else:
        repo.rmdir()
        run.rmdir()
        root.rmdir()
        root.symlink_to(outside, target_is_directory=True)
    launcher._run_checked_command = AsyncMock()
    with pytest.raises((OSError, RuntimeError), match="symlink|directory"):
        await launcher._prepare_workspace_path(
            run_id="run-1",
            request=_make_request(workspace_spec={"repository": "owner/repo"}),
            workspace_path=None,
        )
    launcher._run_checked_command.assert_not_called()


@pytest.mark.parametrize("link_level", ["artifacts", "step"])
def test_generic_artifacts_directory_rejects_symlink(tmp_path, link_level):
    repo = tmp_path / "run" / "repo"
    repo.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    artifacts = repo.parent / "artifacts"
    if link_level == "artifacts":
        artifacts.symlink_to(outside, target_is_directory=True)
    else:
        artifacts.mkdir()
        (artifacts / "run-1").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        ManagedRuntimeLauncher._build_generic_managed_agent_env(
            run_id="run-1", resolved_workspace_path=str(repo), request=_make_request()
        )
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("link_level", ["file", "parent"])
def test_launcher_script_writes_reject_links(tmp_path, link_level):
    outside = tmp_path / "outside"
    outside.mkdir()
    protected = outside / "helper"
    protected.write_text("protected")
    bin_dir = tmp_path / "workspace" / "bin"
    bin_dir.mkdir(parents=True)
    script = bin_dir / "helper"
    if link_level == "file":
        script.symlink_to(protected)
    else:
        bin_dir.rmdir()
        bin_dir.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        ManagedRuntimeLauncher._write_executable_script(script, "attacker code")
    assert protected.read_text() == "protected"


@pytest.mark.asyncio
@pytest.mark.parametrize("link_level", ["repo", "run"])
async def test_prepare_lore_workspace_rejects_symlinked_authority(tmp_path, link_level):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    root = tmp_path / "temporal_sandbox" / "run-1"
    repo = root / "repo"
    repo.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    if link_level == "repo":
        repo.rmdir()
        repo.symlink_to(outside, target_is_directory=True)
    else:
        repo.rmdir()
        root.rmdir()
        (outside / "repo").mkdir()
        root.symlink_to(outside, target_is_directory=True)
    adapter = MagicMock()
    adapter.load_prepared_workspace.return_value = SimpleNamespace(
        repository="project", branch="main", revision_signature="revision",
    )
    adapter.bind_workspace.return_value = SimpleNamespace(runtime_visible_path=str(repo.resolve()))
    launcher = ManagedRuntimeLauncher(
        ManagedRunStore(tmp_path / "managed_runs"), lore_repository_adapter=adapter,
    )
    with pytest.raises((OSError, RuntimeError)):
        await launcher._prepare_workspace_path(
            run_id="run-1", workspace_path=None,
            request=_make_request(workspace_spec={
                "provider": "lore", "repository": "project", "branch": "main", "revisionSignature": "revision",
            }),
        )
    adapter.load_prepared_workspace.assert_not_called()


def test_live_log_reset_preserves_file_outside_symlinked_workspace(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "live_streams.spool"
    victim.write_text("retained")
    workspace = tmp_path / "workspace"
    workspace.symlink_to(outside, target_is_directory=True)
    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path / "store"))
    launcher._reset_live_log_spool(str(workspace))
    assert victim.read_text() == "retained"


@pytest.mark.parametrize("parameters", [{"requiredCapabilities": ["gh"]}, {"repositoryToolCapabilities": ["gh"]}])
def test_managed_launch_keeps_auth_for_declared_github_tools(parameters):
    assert ManagedRuntimeLauncher._request_uses_github(_make_request(parameters=parameters))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "legacy_source",
    ["other/private", "http://internal/repo.git", "file:///private/repo"],
)
async def test_structured_target_controls_actual_clone_source(tmp_path, legacy_source):
    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path / "managed_runs"))
    launcher._run_checked_command = AsyncMock()
    request = _make_request(
        workspace_spec={
            "repository": legacy_source,
            "repositoryTarget": {
                "provider": "git",
                "connectionRef": "repository-connection:git-default",
                "repository": {"name": "owner/approved"},
                "branch": {"name": "approved-main"},
            },
        }
    )
    await launcher._prepare_workspace_path(
        run_id="run-authority", request=request, workspace_path=None
    )
    clone = launcher._run_checked_command.await_args_list[0].args
    assert clone[:5] == ("git", "clone", "--branch", "approved-main", "--single-branch")
    assert clone[-2] == "https://github.com/owner/approved.git"


@pytest.mark.asyncio
async def test_structured_lore_target_controls_actual_workspace_identity(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import Mock

    prepared = SimpleNamespace()
    adapter = SimpleNamespace(
        prepare_workspace=Mock(return_value=prepared),
        bind_workspace=Mock(
            return_value=SimpleNamespace(runtime_visible_path="/runtime/repo")
        ),
    )
    launcher = ManagedRuntimeLauncher(
        ManagedRunStore(tmp_path / "managed_runs"), lore_repository_adapter=adapter
    )
    request = _make_request(
        workspace_spec={
            "repository": "other-project",
            "startingBranch": "other-branch",
            "revisionSignature": "recorded-revision",
            "repositoryTarget": {
                "provider": "lore",
                "connectionRef": "repository-connection:lore",
                "repository": {"name": "approved-project"},
                "branch": {"name": "approved-branch"},
            },
        }
    )
    assert (
        await launcher._prepare_workspace_path(
            run_id="run-authority", request=request, workspace_path=None
        )
        == "/runtime/repo"
    )
    assert (
        adapter.prepare_workspace.call_args.kwargs["repository"] == "approved-project"
    )
    assert adapter.prepare_workspace.call_args.kwargs["branch"] == "approved-branch"


@pytest.mark.asyncio
async def test_explicit_managed_workspace_path_cannot_select_worker_cache(tmp_path):
    launcher = ManagedRuntimeLauncher(ManagedRunStore(tmp_path / "managed_runs"))
    cache = tmp_path / ".moonmind-git-references"
    cache.mkdir()
    alias = tmp_path / "cache-alias"
    alias.symlink_to(cache, target_is_directory=True)
    for selected in (cache, alias, tmp_path):
        with pytest.raises(RuntimeError, match="not a managed workspace"):
            await launcher._prepare_workspace_path(
                run_id="run-1", request=_make_request(), workspace_path=selected,
            )
