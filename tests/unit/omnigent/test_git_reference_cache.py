"""Reference borrowing is temporary; origin authorization and private Git are authoritative."""
from __future__ import annotations

import concurrent.futures
import hashlib
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from moonmind.omnigent.harness_platform.failures import HarnessPlatformError
from moonmind.omnigent.host_services.git_reference_cache import GitReferenceCache
from moonmind.omnigent.host_services.workspace import build_daemon_git_clone_argv

SCOPE = "a" * 64
OTHER = "b" * 64


def git(*args, env=None):
    return subprocess.check_output(
        ["git", *map(str, args)], text=True, stderr=subprocess.PIPE, env=env
    ).strip()


def test_reference_argv_rejects_anonymous_and_invalid_keys():
    kwargs = dict(volume="agent_workspaces", target_in_volume="ws/repo",
                  source="https://github.com/owner/repo.git", branch="main",
                  image="alpine/git:v2.43.0", git_user_name="User",
                  git_user_email="user@example.invalid")
    with pytest.raises(HarnessPlatformError):
        build_daemon_git_clone_argv(**kwargs, reference_scope=SCOPE, authenticated=False)
    with pytest.raises(HarnessPlatformError):
        build_daemon_git_clone_argv(**kwargs, reference_scope="../other")
    argv = build_daemon_git_clone_argv(**kwargs, reference_scope=SCOPE)
    script = argv[argv.index("-ceu")+1]
    assert f"--reference /work/.moonmind-git-references/{SCOPE} --dissociate" in script
    assert 'credential.helper=$credential_helper' in script
    assert 'http.followRedirects=false' in script
    assert 'test ! -e "$3/.git/objects/info/alternates"' in script
    assert 'fsck --full --no-reflogs' in script


def make_source(path: Path):
    git("init", "-b", "main", path)
    git("-C", path, "config", "user.name", "Fixture")
    git("-C", path, "config", "user.email", "fixture@example.invalid")
    # Incompressible deterministic history with two small divergent branches.
    for i in range(4):
        (path / f"asset-{i}").write_bytes(hashlib.shake_256(str(i).encode()).digest(512*1024))
        git("-C", path, "add", ".")
        git("-C", path, "commit", "-m", f"history {i}")
    git("-C", path, "checkout", "-b", "stale")
    (path / "old-branch").write_text("stale")
    git("-C", path, "add", ".")
    git("-C", path, "commit", "-m", "stale")
    stale = git("-C", path, "rev-parse", "HEAD")
    git("-C", path, "checkout", "main")
    git("-C", path, "gc")
    return stale


def seed(cache, source, tmp_path):
    checkout = tmp_path / "cold"
    git("clone", "--no-local", "--single-branch", "--branch", "stale", source, checkout)
    target = tmp_path / "seed"
    with cache.seed_reservation(SCOPE, checkout) as reserved:
        assert reserved
        # The daemon's equivalent local transfer: no hardlinks and isolated
        # bare metadata, no credential, no external object references.
        git("clone", "--bare", "--no-local", "--no-hardlinks", checkout, target)
        target.chmod(0o700)
        git("-C", target, "fsck", "--full")
        size = cache.publish_seed(scope=SCOPE, staging=target)
        assert size > 2*1024**2
    return checkout


def test_reference_scope_and_concurrent_reader_leases(tmp_path):
    source = tmp_path / "origin"
    make_source(source)
    cache = GitReferenceCache(tmp_path)
    checkout = seed(cache, source, tmp_path)
    with cache.borrow(SCOPE) as first:
        assert first
        with cache.borrow(SCOPE) as concurrent:
            assert concurrent
            with cache.borrow(OTHER) as other:
                assert not other
            with cache.seed_reservation(OTHER, checkout) as reserved:
                assert not reserved
            cache.discard(SCOPE)
            assert (cache.root / SCOPE).is_dir()
    cache.discard(SCOPE)
    assert not (cache.root / SCOPE).exists()


def test_malformed_reference_and_expired_generation(tmp_path):
    source = tmp_path / "origin"
    make_source(source)
    cache = GitReferenceCache(tmp_path)
    checkout = seed(cache, source, tmp_path)
    old = time.time() - 25*3600
    os.utime(cache.root / SCOPE, (old, old))
    with cache.borrow(SCOPE) as available:
        assert not available
    with cache.seed_reservation(OTHER, checkout) as reserved:
        assert reserved
        assert not (cache.root / SCOPE).exists()
    (cache.root / OTHER).symlink_to(source, target_is_directory=True)
    with cache.borrow(OTHER) as available:
        assert not available
    with cache.seed_reservation(SCOPE, checkout) as reserved:
        assert not reserved
    assert source.is_dir()


def test_reference_touch_failure_falls_back_to_private_clone(tmp_path, monkeypatch):
    source = tmp_path / "origin"
    make_source(source)
    cache = GitReferenceCache(tmp_path)
    seed(cache, source, tmp_path)
    reference = cache.root / SCOPE
    original_utime = os.utime

    def unavailable(path, *args, **kwargs):
        if path == reference:
            raise OSError("reference metadata unavailable")
        return original_utime(path, *args, **kwargs)

    monkeypatch.setattr(os, "utime", unavailable)
    with cache.borrow(SCOPE) as available:
        assert not available
    # Refusal does not delete the generation or affect independent checkouts.
    assert reference.is_dir()


def test_ten_warm_git_clones_reduce_transfer_but_remain_independent(tmp_path):
    source = tmp_path / "origin"
    stale = make_source(source)
    cache = GitReferenceCache(tmp_path)
    cold = seed(cache, source, tmp_path)
    git("-C", source, "branch", "-D", "stale")
    (source / "new").write_text("fresh origin")
    git("-C", source, "add", ".")
    git("-C", source, "commit", "-m", "fresh origin")
    expected = git("-C", source, "rev-parse", "HEAD")

    def clone(index, warm):
        checkout = tmp_path / f"clone-{index}"
        trace = tmp_path / f"pack-{index}"
        env = {**os.environ, "GIT_TRACE_PACKFILE": str(trace)}
        started = time.monotonic()
        args = ["clone", "--no-local", "--single-branch", "--branch", "main"]
        if warm:
            with cache.borrow(SCOPE) as available:
                assert available
                git(*args, "--reference", cache.root/SCOPE, "--dissociate",
                    source, checkout, env=env)
        else:
            git(*args, source, checkout, env=env)
        assert git("-C", checkout, "rev-parse", "HEAD") == expected
        assert not (checkout / ".git" / "objects" / "info" / "alternates").exists()
        refs = git("-C", checkout, "for-each-ref", "--format=%(refname)")
        assert "stale" not in refs
        assert subprocess.run(["git", "-C", str(checkout), "cat-file", "-e", stale],
                              capture_output=True).returncode != 0
        allocated = sum(p.stat().st_blocks*512 for p in (checkout/".git"/"objects").rglob("*") if p.is_file())
        return checkout, trace.stat().st_size, time.monotonic()-started, allocated

    baseline = clone("baseline", False)
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        warm = list(executor.map(lambda i: clone(i, True), range(10)))
    assert baseline[1] > 2*1024**2
    assert sum(x[1] for x in warm) < baseline[1]*10//10
    # Transfer receipt counts synthetic Git pack bytes, not a wire estimate.
    # Logical inode allocation can still count shared extents more than once.
    print("cold:", baseline[1:], "warm totals:",
          sum(x[1] for x in warm), sum(x[2] for x in warm),
          sum(x[3] for x in warm))
    shutil.rmtree(source)
    shutil.rmtree(cold)
    cache.discard(SCOPE)
    for checkout, *_ in warm:
        git("-C", checkout, "fsck", "--full")
        assert (checkout/"new").read_text() == "fresh origin"
    # Edits in a checkout do not mutate another one's worktree.
    (warm[0][0]/"new").write_text("private")
    assert (warm[1][0]/"new").read_text() == "fresh origin"


def test_frequently_borrowed_generation_still_refreshes(tmp_path):
    source = tmp_path / "origin"
    make_source(source)
    cache = GitReferenceCache(tmp_path)
    checkout = seed(cache, source, tmp_path)
    reference = cache.root / SCOPE
    old = time.time() - 49*3600
    os.utime(reference / "HEAD", (old, old))
    os.utime(reference, None)
    with cache.borrow(SCOPE) as available:
        assert not available
    with cache.seed_reservation(SCOPE, checkout) as reserved:
        assert reserved
        assert not reference.exists()


@pytest.mark.asyncio
async def test_materializer_runs_real_git_seed_then_warm_clone(tmp_path, monkeypatch):
    """Run the production shell path locally with a synthetic file transport.

    Docker and external HTTPS authentication are deliberately replaced by an
    isolated fixture runner. The actual clone/seed/dissociate shell commands,
    paths, cache lease, promotion and Git integrity checks are exercised.
    """
    from types import SimpleNamespace
    from moonmind.auth.bound_acquisition import EphemeralCredential
    from moonmind.omnigent.host_services.workspace import OmnigentWorkspaceMaterializer
    from moonmind.workflows.executions.repository_contract import RepositoryIdentity

    remote = tmp_path / "origin"
    make_source(remote)
    git("-C", remote, "checkout", "main")
    expected = git("-C", remote, "rev-parse", "HEAD")
    volume = tmp_path / "volume"
    volume.mkdir()
    events = []

    class Credentials:
        async def admitted_repository_identity(self, **kwargs):
            return RepositoryIdentity(endpoint="https://github.com",
                canonicalRemote="https://github.com/owner/repo.git",
                displayName="owner/repo")

        async def acquire_repository_use(self, **kwargs):
            events.append("admitted")
            return SimpleNamespace(
                credential=EphemeralCredential(b"fixture-token"),
                binding=SimpleNamespace(
                    endpoint="https://github.com", route_id="id:github#123",
                    principal_ref="principal", scope_type="workspace", scope_ref="x",
                    connection_id="connection", policy_revision=1,
                    connection_revision=1, credential_revision=1,
                    role="source_read", operations=("read",),
                ),
            )

    async def actor():
        return "fixture-owner"

    async def runner(argv, input_bytes=None):
        if "-ceu" not in argv:
            return 0, "", ""  # ownership is already this fixture's user
        pos = argv.index("-ceu")
        script = argv[pos+1].replace("/work/", str(volume)+"/")
        args = [str(value).replace("/work/", str(volume)+"/") for value in argv[pos+2:]]
        if input_bytes is not None:
            assert input_bytes == b"fixture-token"
            args[2] = remote.as_uri()
            events.append("warm" if "--reference " in script else "cold")
        else:
            events.append("seed")
        process = subprocess.run(
            ["sh", "-ceu", script, *args], input=input_bytes,
            capture_output=True,
        )
        return process.returncode, process.stdout.decode(), process.stderr.decode()

    monkeypatch.setenv("MOONMIND_GIT_PACK_REUSE", "1")
    monkeypatch.setattr("moonmind.omnigent.host_services.workspace.current_owner_id", actor)
    materializer = OmnigentWorkspaceMaterializer(
        command_runner=runner, workspace_root=volume,
        repository_credential_service=Credentials(),
    )
    checkouts = []
    for step in ("first", "second"):
        workspace_id = hashlib.sha256(f"workflow:{step}".encode()).hexdigest()[:24]
        request = SimpleNamespace(
            workspace_spec={
                "workspaceLocator": {"kind": "sandbox", "workspaceId": workspace_id, "relativePath": "repo"},
                "repository": "owner/repo", "branch": "main",
            },
            parameters={}, input_refs=[], step_execution=None,
            correlation_id="workflow", idempotency_key=step,
        )
        await materializer.materialize(request, plan=object(),
                                      runtime_uid=os.getuid() or 1000,
                                      runtime_gid=os.getgid() or 1000)
        checkout = volume/"temporal_sandbox"/workspace_id/"repo"
        assert git("-C", checkout, "rev-parse", "HEAD") == expected
        assert not (checkout/".git"/"objects"/"info"/"alternates").exists()
        checkouts.append(checkout)
    assert events == ["admitted", "cold", "seed", "admitted", "warm"]
    shutil.rmtree(remote)
    cache = GitReferenceCache(volume)
    for path in cache.root.iterdir():
        if path.name != ".lock":
            cache.discard(path.name)
    for checkout in checkouts:
        git("-C", checkout, "fsck", "--full")


def test_transfer_progress_reports_numeric_pack_estimates_only():
    from moonmind.omnigent.host_services.workspace import _observed_pack_bytes

    progress = (
        "remote: some private name\rReceiving objects: 50% (2/4)\r"
        "Receiving objects: 100% (4/4), 1.50 MiB | 60.00 MiB/s, done.\n"
        "Receiving objects: 100% (1/1), 256 bytes | 30.00 KiB/s, done."
    )
    assert _observed_pack_bytes(progress) == int(1.5*1024**2)+256
    assert _observed_pack_bytes("Receiving objects: 100% (1/1), done.") is None


def test_daemon_borrow_fences_eviction_after_worker_lease_is_lost(tmp_path):
    """Actual shell and kernel lock, including worker losing its own lease."""
    cache = GitReferenceCache(tmp_path)
    cache.root.mkdir(mode=0o700)
    reference = cache.root / SCOPE
    reference.mkdir(mode=0o700)
    (reference/"objects").mkdir()
    (reference/"HEAD").write_text("ref: refs/heads/main")
    marker = tmp_path/"started"
    stop = tmp_path/"stop"
    tools = tmp_path/"tools"
    tools.mkdir()
    git_stub = tools/"git"
    # Block in Git after daemon acquired the shared lease. Real process-group
    # cleanup below models the daemon finally stopping the attempted clone.
    git_stub.write_text(
        f'#!/bin/sh\ntouch "{marker}"\n'
        f'while test ! -f "{stop}"; do sleep 0.1; done\nexit 1\n'
    )
    git_stub.chmod(0o755)
    argv = build_daemon_git_clone_argv(
        volume="agent_workspaces", target_in_volume="ws/repo",
        source="https://github.com/owner/repo.git", branch="main",
        image="alpine/git:v2.43.0", git_user_name="Fixture",
        git_user_email="fixture@example.invalid", reference_scope=SCOPE,
    )
    pos = argv.index("-ceu")
    script = argv[pos+1].replace("/work/", str(tmp_path)+"/")
    process = None
    try:
        with cache.borrow(SCOPE) as available:
            assert available
            process = subprocess.Popen(
                ["sh", "-ceu", script, *argv[pos+2:]], stdin=subprocess.DEVNULL,
                env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"},
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            for _ in range(200):
                if marker.exists():
                    break
                time.sleep(0.01)
            assert marker.exists(), "daemon failed to acquire lock and reach Git"
        # Worker shared lease is gone. The daemon still owns the same inode.
        assert process.poll() is None
        cache.discard(SCOPE)
        assert reference.exists(), "unfenced daemon borrow was deleted"
        # Even killing the outer shell cannot release the inherited child
        # descriptor while Git is still running.
        process.terminate()
        process.wait(timeout=10)
        cache.discard(SCOPE)
        assert reference.exists(), "daemon child lost its inherited lease"
    finally:
        stop.touch()
        if process is not None and process.poll() is None:
            process.terminate()
            process.wait(timeout=10)
    for _ in range(100):
        cache.discard(SCOPE)
        if not reference.exists():
            break
        time.sleep(0.05)
    assert not reference.exists()


def test_daemon_attachment_renderer_denies_reserved_binds_and_volume_subpaths(tmp_path, monkeypatch):
    from moonmind.omnigent.host_services.launcher import docker_attachment_mount
    from moonmind.omnigent.host_services.workspace import resolve_daemon_attachment_source
    monkeypatch.setenv("WORKFLOW_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("WORKFLOW_DOCKER_DAEMON_MODE", "local")
    cache = tmp_path / ".moonmind-git-references"
    cache.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(cache, target_is_directory=True)
    for path in (cache, alias, tmp_path):
        with pytest.raises(HarnessPlatformError):
            resolve_daemon_attachment_source(workspace_volume="agent_workspaces", path=path)
        with pytest.raises(HarnessPlatformError):
            docker_attachment_mount({
                "kind": "bind", "sourceRef": str(path), "targetPath": "/workspaces/run",
            })
    with pytest.raises(HarnessPlatformError):
        docker_attachment_mount({
            "kind": "volume", "sourceRef": "agent_workspaces",
            "subPath": ".moonmind-git-references/" + SCOPE,
            "targetPath": "/workspaces/run",
        })


@pytest.mark.parametrize("subpath", [None, ".", "./", "alias"])
def test_volume_attachment_cannot_select_broad_or_aliased_cache_root(tmp_path, monkeypatch, subpath):
    from moonmind.omnigent.host_services.launcher import docker_attachment_mount
    monkeypatch.setenv("WORKFLOW_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("MOONMIND_AGENT_WORKSPACES_VOLUME_NAME", "agent_workspaces")
    cache = tmp_path / ".moonmind-git-references"
    cache.mkdir()
    (tmp_path/"alias").symlink_to(cache, target_is_directory=True)
    with pytest.raises(HarnessPlatformError):
        docker_attachment_mount({
            "kind": "volume", "sourceRef": "agent_workspaces", "subPath": subpath,
            "targetPath": "/workspaces/run",
        })
