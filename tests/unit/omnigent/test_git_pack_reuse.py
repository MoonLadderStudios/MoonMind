from moonmind.omnigent.host_services.git_pack_reuse import reuse_git_packs


def _pack(root, *, bare=False):
    directory = root / ("objects" if bare else ".git/objects") / "pack"
    directory.mkdir(parents=True)
    pack = directory / ("pack-" + "a" * 40 + ".pack")
    pack.write_bytes(b"private pack")
    pack.chmod(0o444)
    return pack


def test_private_checkout_unchanged_when_filesystem_cannot_reuse(tmp_path, monkeypatch):
    workspace = tmp_path / "checkout"
    reference = tmp_path / "reference"
    pack = _pack(workspace)
    _pack(reference, bare=True)
    monkeypatch.setattr("moonmind.omnigent.host_services.git_pack_reuse._dedupe", lambda *_: 0)
    receipt = reuse_git_packs(reference, workspace)
    assert receipt.fallback == "different_or_unsupported"
    assert pack.read_bytes() == b"private pack"
    assert pack.stat().st_mode & 0o777 == 0o444


def test_symlink_reference_is_never_followed(tmp_path):
    reference = tmp_path / "reference"
    another = tmp_path / "another"
    another.mkdir()
    reference.symlink_to(another, target_is_directory=True)
    result = reuse_git_packs(reference, tmp_path / "checkout")
    assert result.fallback == "unsafe_checkout_or_reference"
    assert not list(another.iterdir())


def test_scoped_cache_key_never_reuses_between_owners_or_revisions():
    from types import SimpleNamespace

    from moonmind.omnigent.host_services.git_pack_reuse import scoped_pack_key

    binding = SimpleNamespace(
        endpoint="https://github.com", route_id="id:github#123",
        principal_ref="principal", scope_type="workspace", scope_ref="x",
        connection_id="connection", policy_revision=1, connection_revision=1,
        credential_revision=1, role="source_read", operations=("read",),
    )
    first = scoped_pack_key(binding, "owner-a", "remote", "volume")
    assert first != scoped_pack_key(binding, "owner-b", "remote", "volume")
    assert first != scoped_pack_key(binding, "owner-a", "remote", "volume-b")
    binding.credential_revision += 1
    assert first != scoped_pack_key(binding, "owner-a", "remote", "volume")


def test_matching_pack_does_not_share_writable_inode(tmp_path, monkeypatch):
    import os
    from moonmind.omnigent.host_services import git_pack_reuse as reuse

    def simulated_compare(src, dst, length):
        return length if os.pread(src, length, 0) == os.pread(dst, length, 0) else 0

    monkeypatch.setattr(reuse, "_dedupe", simulated_compare)
    reference = tmp_path / "reference"
    first = tmp_path / "first"
    second = tmp_path / "second"
    cache_pack = _pack(reference, bare=True)
    first_pack = _pack(first)
    second_pack = _pack(second)
    result = reuse.reuse_git_packs(reference, second)
    assert result.hits == 1 and result.reused_bytes == 12
    assert first_pack.stat().st_ino != second_pack.stat().st_ino
    assert cache_pack.stat().st_ino != second_pack.stat().st_ino
    cache_pack.unlink()
    second_pack.chmod(0o644)
    second_pack.write_bytes(b"changed")
    assert first_pack.read_bytes() == b"private pack"
    assert not (second / ".git" / "objects" / "info" / "alternates").exists()


def test_real_git_checkout_remains_independently_recoverable(tmp_path):
    import shutil
    import subprocess

    def git(*args):
        return subprocess.check_output(["git", *map(str, args)], text=True).strip()

    source = tmp_path / "source"
    git("init", source)
    git("-C", source, "config", "user.name", "Fixture")
    git("-C", source, "config", "user.email", "fixture@example.invalid")
    (source / "asset").write_bytes(bytes(range(256)) * 2048)
    git("-C", source, "add", "asset")
    git("-C", source, "commit", "-m", "fixture")
    git("-C", source, "gc")
    reference = tmp_path / "reference"
    git("clone", "--bare", "--no-local", source, reference)
    checkout = tmp_path / "isolated"
    git("clone", "--no-local", source, checkout)
    before = git("-C", checkout, "rev-parse", "HEAD")
    result = reuse_git_packs(reference, checkout)
    assert result.fallback in {"", "different_or_unsupported", "unavailable"}
    shutil.rmtree(reference)
    shutil.rmtree(source)
    assert git("-C", checkout, "rev-parse", "HEAD") == before
    git("-C", checkout, "fsck", "--full")
    assert (checkout / "asset").read_bytes() == bytes(range(256)) * 2048
