"""Publication must retain a candidate until its dependency commits are fetchable."""

from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from moonmind.omnigent.workspace_publication import OmnigentWorkspacePublicationService
from moonmind.publish.service import PublishService
from moonmind.publish.submodules import (
    SubmodulePublicationError,
    verify_submodule_publication,
)
from moonmind.workflows.temporal.activity_runtime import (
    TemporalAgentRuntimeActivities,
    classify_git_push_failure,
)
from moonmind.workflows.temporal.runtime.workspace_locators import (
    SandboxWorkspaceRecord,
    SandboxWorkspaceRecordStore,
)


def _git(
    root: Path, *args: str, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        check=check,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        },
    )


def _commit(root: Path, name: str, content: str) -> str:
    (root / name).write_text(content)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "Save fixture work")
    return _git(root, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture
def dependency_candidate(tmp_path: Path):
    dependency_remote = tmp_path / "dependency.git"
    parent_remote = tmp_path / "parent.git"
    for remote in (dependency_remote, parent_remote):
        _git(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))
    dependency_writer = tmp_path / "dependency-writer"
    _git(tmp_path, "clone", str(dependency_remote), str(dependency_writer))
    dependency_base = _commit(dependency_writer, "SKILL.md", "Published Skill source\n")
    _git(dependency_writer, "push", "origin", "main")
    parent = tmp_path / "parent"
    _git(tmp_path, "clone", str(parent_remote), str(parent))
    _git(
        parent,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        str(dependency_remote),
        "dependency",
    )
    base = _commit(parent, "README.md", "Fixture consumer\n")
    _git(parent, "push", "origin", "main")
    _git(parent, "checkout", "-b", "feature/rescue")
    dependency_head = _commit(
        parent / "dependency", "SKILL.md", "Requested Skill fix\n"
    )
    _git(parent, "add", "dependency")
    _git(parent, "commit", "-qm", "Consume requested Skill fix")
    head = _git(parent, "rev-parse", "HEAD").stdout.strip()
    return SimpleNamespace(
        parent=parent,
        remote=parent_remote,
        base=base,
        head=head,
        dependency_remote=dependency_remote,
        dependency_base=dependency_base,
        dependency_head=dependency_head,
    )


async def _command(command, *, cwd, check=True, env=None, **_kwargs):
    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if check and proc.returncode:
        raise subprocess.CalledProcessError(proc.returncode, command, stdout, stderr)
    return SimpleNamespace(
        stdout=stdout.decode(), stderr=stderr.decode(), returncode=proc.returncode
    )


@pytest.mark.asyncio
async def test_verification_uses_trusted_source_without_local_clone(
    dependency_candidate,
):
    candidate = dependency_candidate
    _git(candidate.parent / "dependency", "push", "origin", "HEAD:main")
    if getattr(os, "geteuid", lambda: -1)() == 0:
        # The Linux test image can reproduce the actual restored-sandbox
        # ownership boundary using only this disposable fixture.
        os.chown(candidate.parent / ".git", 1000, -1)

    async def run_git(*args, cwd, network=False):
        # The admitted Git runner already trusts the exact source workspace.
        # Git's test hook reproduces its different-owner sandbox without
        # changing filesystem ownership or persistent Git configuration.
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        if cwd == candidate.parent:
            env["GIT_TEST_ASSUME_DIFFERENT_OWNER"] = "1"
        return subprocess.run(
            ["git", "-c", f"safe.directory={cwd.resolve()}", *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    await verify_submodule_publication(
        repo_dir=candidate.parent,
        candidate_ref=candidate.head,
        base_ref=candidate.base,
        remote_url=str(candidate.remote),
        run_git=run_git,
    )

    assert (
        await run_git("rev-parse", "HEAD", cwd=candidate.parent)
    ).stdout.strip() == candidate.head
    assert not _git(candidate.remote, "for-each-ref", "refs/heads/feature/rescue").stdout


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency_published", [False, True])
async def test_omnigent_publication_keeps_dependency_git_out_of_source(
    dependency_candidate, tmp_path, monkeypatch, dependency_published
):
    from moonmind.config.settings import settings

    candidate = dependency_candidate
    monkeypatch.setattr(settings.security, "high_security_mode", False)
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Fixture")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "fixture@example.invalid")
    workflow_id, step_id = "dependency-publication", "implementation"
    workspace_id = hashlib.sha256(f"{workflow_id}:{step_id}".encode()).hexdigest()[:24]
    workspace = tmp_path / "temporal_sandbox" / workspace_id / "repo"
    workspace.parent.mkdir(parents=True)
    candidate.parent.rename(workspace)
    # The production failure's adjacent NUL-framed fields look like a secret
    # assignment to the diagnostic redactor (version.json followed by :mode).
    # The real Omnigent publisher must use unmodified Git evidence here.
    version_file = workspace / ".codex" / "version.json"
    version_file.parent.mkdir()
    _commit(workspace, ".codex/version.json", '{"version":"fixture"}\n')
    version_file.unlink()
    # Also exceed the 4 KiB diagnostic limit, independently of redaction.
    wide = workspace / "wide-diff"
    wide.mkdir()
    for index in range(45):
        (wide / f"file-{index:02}.txt").write_text("fixture\n")
    expected_head = _commit(
        workspace, "README.md", "Fixture work after deleting version state\n"
    )
    if dependency_published:
        _git(workspace / "dependency", "push", "origin", "HEAD:main")
    SandboxWorkspaceRecordStore(tmp_path).ensure(
        SandboxWorkspaceRecord(workspace_id, workflow_id, step_id, "repo")
    )
    before_index = _git(workspace, "ls-files", "--stage").stdout
    before_modules = _git(workspace, "config", "--get-regexp", r"^submodule\.").stdout
    monkeypatch.setattr(
        "moonmind.omnigent.workspace_publication.GitHubService.open_pull_request_heads",
        AsyncMock(return_value={}),
    )
    monkeypatch.setattr(
        "moonmind.omnigent.workspace_publication.GitHubService.resolve_pull_request_selector",
        AsyncMock(
            return_value=SimpleNamespace(
                resolved=True, pr_url="https://github.com/example/consumer/pull/1"
            )
        ),
    )
    publisher = OmnigentWorkspacePublicationService(tmp_path)
    args = dict(
        workspace_locator={
            "kind": "sandbox", "workspaceId": workspace_id, "relativePath": "repo"
        },
        current_workflow_id=workflow_id,
        current_step_execution_id=step_id,
        publication_identity="dependency-publication",
        publish_mode="pr",
        base_branch="main",
        repository="example/consumer",
        github_token="fixture-token",
    )
    if dependency_published:
        result = await publisher.publish_workspace(**args)
        assert result["push_status"] == "pushed"
        assert result["remote_verified"] is True
        assert result["push_head_sha"] == expected_head
        assert (
            _git(candidate.remote, "rev-parse", result["push_branch"]).stdout.strip()
            == expected_head
        )
    else:
        with pytest.raises(RuntimeError, match="could not be found on its declared remote"):
            await publisher.publish_workspace(**args)
        assert not _git(
            candidate.remote, "for-each-ref", "refs/heads/moonmind-job-"
        ).stdout
    assert _git(workspace, "ls-files", "--stage").stdout == before_index
    assert _git(workspace, "status", "--porcelain").stdout == ""
    assert (
        _git(workspace, "config", "--get-regexp", r"^submodule\.").stdout
        == before_modules
    )


async def _publish(candidate, route: str):
    if route == "managed":
        activities = TemporalAgentRuntimeActivities(
            run_store=SimpleNamespace(
                load=lambda _run_id: SimpleNamespace(
                    workspace_path=str(candidate.parent)
                )
            )
        )
        return await activities._push_workspace_branch(
            "fixture-run",
            target_branch="main",
            head_branch="feature/rescue",
            github_token="fixture-token",
        )
    service = PublishService()
    if route == "immediate":
        return await service.publish(
            job_id=uuid4(),
            instruction="Update repository Skill source",
            publish_mode="branch",
            publish_base_branch="main",
            runtime_mode="codex",
            repo_dir=candidate.parent,
            run_command=_command,
            publication_branch_name="feature/rescue",
            publish_existing_commits=True,
            verify_remote=True,
            github_token="fixture-token",
        )
    return await service.push_candidate(
        repo_dir=candidate.parent,
        repository="fixture/consumer",
        head_branch="feature/rescue",
        candidate_sha=candidate.head,
        base_sha=candidate.base,
        expected_remote_sha=None,
        remote_url=str(candidate.remote),
        github_token="fixture-token",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["managed", "immediate", "saved"])
@pytest.mark.parametrize("fork_only", [False, True])
@pytest.mark.parametrize("publication_owner", ["workspace", "separate"])
async def test_publication_preserves_unpublished_dependency_then_resumes(
    dependency_candidate,
    route: str,
    fork_only: bool,
    publication_owner: str,
):
    candidate = dependency_candidate
    if fork_only:
        fork = candidate.parent.parent / "dependency-fork.git"
        _git(candidate.parent.parent, "init", "--bare", str(fork))
        _git(candidate.parent / "dependency", "remote", "add", "fork", str(fork))
        _git(candidate.parent / "dependency", "push", "fork", "HEAD:main")
    try:
        first = await _publish(candidate, route)
    except (subprocess.CalledProcessError, SubmodulePublicationError) as exc:
        error = (
            exc.stderr.decode()
            if isinstance(exc, subprocess.CalledProcessError)
            else str(exc)
        )
    else:
        if route == "managed":
            assert (
                first["push_status"] == "failed"
            ), "parent was pushed with an unpublished dependency"
            error = first["push_error"]
        else:
            assert (
                first.status == "unavailable"
            ), "parent was pushed with an unpublished dependency"
            error = first.summary
    assert "dependency" in error
    if route == "managed":
        failure = classify_git_push_failure(stderr=error, branch="feature/rescue")
        assert failure["diagnostic_kind"] == "publish_dependency_unavailable"
        assert failure["retryable"] is False
    if route == "saved":
        assert first.reason_code == "dependency_commit_unavailable"
        assert first.retryable is False
    assert not _git(
        candidate.remote, "for-each-ref", "refs/heads/feature/rescue"
    ).stdout
    assert _git(candidate.parent, "rev-parse", "HEAD").stdout.strip() == candidate.head
    assert (
        _git(candidate.parent / "dependency", "rev-parse", "HEAD").stdout.strip()
        == candidate.dependency_head
    )
    assert (
        _git(candidate.dependency_remote, "rev-parse", "main").stdout.strip()
        == candidate.dependency_base
    )

    # The dependency owner publishes; the consumer does not acquire that authority.
    owner = candidate.parent / "dependency"
    if publication_owner == "separate":
        owner = candidate.parent.parent / "dependency-owner"
        _git(
            candidate.parent.parent,
            "clone",
            str(candidate.parent / "dependency"),
            str(owner),
        )
        _git(owner, "remote", "set-url", "origin", str(candidate.dependency_remote))
    _git(owner, "push", "origin", "HEAD:main")
    second = await _publish(candidate, route)
    if route == "managed":
        assert second["push_status"] == "pushed", second
        assert second["remote_verified"]
    elif route == "immediate":
        assert second.status == "published" and second.remote_verified
    else:
        assert second.status == "pushed" and second.remote_verified
    assert (
        _git(candidate.remote, "rev-parse", "refs/heads/feature/rescue").stdout.strip()
        == candidate.head
    )
    fresh = candidate.parent.parent / "fresh-consumer"
    _git(
        candidate.parent.parent,
        "clone",
        "--branch",
        "feature/rescue",
        str(candidate.remote),
        str(fresh),
    )
    _git(
        fresh,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "update",
        "--init",
        "--checkout",
    )
    assert (fresh / "dependency" / "SKILL.md").read_text() == "Requested Skill fix\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["managed", "immediate", "saved"])
@pytest.mark.parametrize("local_state", ["uninitialized", "overridden-origin"])
async def test_publication_checks_committed_relative_dependency_url(
    dependency_candidate, route: str, local_state: str
):
    candidate = dependency_candidate
    # Git resolves this against the parent repository's origin, as a fresh clone does.
    _git(
        candidate.parent,
        "config",
        "-f",
        ".gitmodules",
        "submodule.dependency.url",
        "../dependency.git",
    )
    _git(candidate.parent, "add", ".gitmodules")
    _git(candidate.parent, "commit", "--amend", "--no-edit")
    candidate.head = _git(candidate.parent, "rev-parse", "HEAD").stdout.strip()
    fork = candidate.parent.parent / "dependency-fork.git"
    _git(candidate.parent.parent, "init", "--bare", str(fork))
    _git(candidate.parent / "dependency", "remote", "add", "fork", str(fork))
    _git(candidate.parent / "dependency", "push", "fork", "HEAD:main")
    if local_state == "uninitialized":
        _git(candidate.parent, "submodule", "deinit", "--force", "dependency")
    else:
        _git(candidate.parent / "dependency", "remote", "set-url", "origin", str(fork))

    try:
        blocked = await _publish(candidate, route)
    except (subprocess.CalledProcessError, SubmodulePublicationError):
        pass
    else:
        status = blocked["push_status"] if route == "managed" else blocked.status
        assert status in {
            "failed",
            "unavailable",
        }, "declared remote cannot supply the dependency"
    assert not _git(
        candidate.remote,
        "show-ref",
        "--verify",
        "refs/heads/feature/rescue",
        check=False,
    ).stdout
    assert _git(candidate.parent, "rev-parse", "HEAD").stdout.strip() == candidate.head

    # Publish through the dependency owner without changing the consumer candidate.
    _git(
        candidate.parent,
        "--git-dir=.git/modules/dependency",
        "push",
        str(candidate.dependency_remote),
        "HEAD:main",
    )
    resumed = await _publish(candidate, route)
    status = resumed["push_status"] if route == "managed" else resumed.status
    assert status in {"pushed", "published"}, resumed
    fresh = candidate.parent.parent / "fresh-consumer"
    _git(
        candidate.parent.parent,
        "clone",
        "--branch",
        "feature/rescue",
        str(candidate.remote),
        str(fresh),
    )
    _git(
        fresh,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "update",
        "--init",
        "--checkout",
    )
    assert (fresh / "dependency" / "SKILL.md").read_text() == "Requested Skill fix\n"


@pytest.mark.asyncio
async def test_octopus_merge_checks_dependency_with_pairwise_diffs(dependency_candidate):
    candidate = dependency_candidate
    parent_tree = _git(
        candidate.parent, "rev-parse", f"{candidate.base}^{{tree}}"
    ).stdout.strip()
    merge_tree = _git(
        candidate.parent, "rev-parse", f"{candidate.head}^{{tree}}"
    ).stdout.strip()
    parents = [
        _git(
            candidate.parent, "commit-tree", parent_tree, "-p", candidate.base,
            "-m", f"Parent {i}",
        ).stdout.strip()
        for i in range(3)
    ]
    merge = _git(
        candidate.parent, "commit-tree", merge_tree,
        *(arg for parent in parents for arg in ("-p", parent)),
        "-m", "Merge with a dependency update",
    ).stdout.strip()

    async def run_git(*args, cwd, network=False):
        if args[0] == "diff-tree" and "-m" in args and args[-1] == merge:
            # Exercise the nine-field record the dispatcher reported, using
            # Git's actual combined output rather than a hand-built fixture.
            args = tuple("--cc" if arg == "-m" else arg for arg in args)
            result = _git(cwd, *args)
            assert len(result.stdout.split("\0", 1)[0].split()) == 9
            return result
        return _git(cwd, *args, check=False)

    async def verify():
        await verify_submodule_publication(
            repo_dir=candidate.parent,
            candidate_ref=merge,
            base_ref=candidate.base,
            remote_url=str(candidate.remote),
            run_git=run_git,
        )

    with pytest.raises(SubmodulePublicationError, match="could not be found"):
        await verify()
    _git(candidate.parent / "dependency", "push", "origin", "HEAD:main")
    await verify()


@pytest.mark.asyncio
async def test_verifier_refuses_incomplete_diff_instead_of_skipping_gitlink(tmp_path):
    async def run_git(*args, cwd, network=False):
        assert not network
        stdout = "candidate\n" if args[0] == "rev-list" else ":100644 160000 old new M\0"
        return SimpleNamespace(stdout=stdout, stderr="", returncode=0)

    with pytest.raises(SubmodulePublicationError, match="incomplete Git raw diff"):
        await verify_submodule_publication(
            repo_dir=tmp_path,
            candidate_ref="candidate",
            base_ref=None,
            run_git=run_git,
        )
