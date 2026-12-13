"""Deployment image identities must reach every selector, not one request.

Host Class selection, launch policy compilation, and Provider Profile runtime
validation all read digest-pinned refs from the process environment. The
canonical Compose path leaves ``OMNIGENT_OPENCODE_HOST_IMAGE_REF`` unset so the
deployment resolves its own digests, so the resolution boundary has to export
them where those selectors look.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from moonmind.omnigent.bootstrap import image_resolution
from moonmind.omnigent.bootstrap.models import ResolvedOmnigentDeploymentState

SERVER_REF = "ghcr.io/omnigent-ai/omnigent-server@sha256:" + "1" * 64
HOST_REF = "ghcr.io/moonladderstudios/omnigent-host-opencode@sha256:" + "2" * 64
BUILD_DIGEST = "sha256:" + "3" * 64


@pytest.fixture(autouse=True)
def _forget_reused_image_checks():
    """Each test starts without probe results another test recorded."""

    image_resolution.reset_image_check_reuse()
    yield
    image_resolution.reset_image_check_reuse()


@pytest.mark.asyncio
@pytest.mark.parametrize("probe_exit", [0, 1, 78, 124])
async def test_image_admission_checks_bootstrap_contents_not_only_version(monkeypatch, probe_exit):
    from moonmind.omnigent.bootstrap import store

    async def resolve(image_env, *_args):
        return (SERVER_REF, BUILD_DIGEST) if image_env == "OMNIGENT_IMAGE" else (
            (HOST_REF, BUILD_DIGEST) if image_env == "OMNIGENT_OPENCODE_HOST_IMAGE" else (None, None)
        )

    async def identity(_ref):
        return BUILD_DIGEST

    async def version(_ref):
        return "0.12.0"

    probes = []

    async def run(argv, timeout=30):
        if argv[0] == "sh":
            probes.append(argv)
            assert argv[1].endswith("services/omnigent/moonmind-host/verify-warm-plugin-cache.sh")
            assert argv[3:] == ["60", "auto"] and timeout == 90
            assert HOST_REF in argv
            return probe_exit, "", ""
        return 0, "amd64", ""

    monkeypatch.setattr(store, "load_resolved_state", lambda: None)
    monkeypatch.setattr(image_resolution, "_resolve_image", resolve)
    monkeypatch.setattr(image_resolution, "_image_build_identity", identity)
    monkeypatch.setattr(image_resolution, "_image_omnigent_version", version)
    monkeypatch.setattr(image_resolution, "_run", run)
    result = await image_resolution.resolve_omnigent_images({"OMNIGENT_BUILD_DIGEST": BUILD_DIGEST})
    compatibility = result.details["opencodeHostCompatibility"]
    assert compatibility["status"] == ("ready" if probe_exit == 0 else "blocked")
    assert compatibility["failureCode"] == (None if probe_exit == 0 else "omnigent_host_bootstrap_contract_missing")
    assert result.opencode_host_image_ref == HOST_REF  # Never substitute another image.
    assert len(probes) == 1


@pytest.mark.asyncio
async def test_failed_bootstrap_probe_retains_bounded_original_diagnostic(
    monkeypatch, caplog
):
    diagnostic = "cache copy failed: no space left on device"

    async def run(_argv, timeout=30):
        return 1, "", "x" * 10000 + diagnostic

    monkeypatch.setattr(image_resolution, "_run", run)
    caplog.set_level("WARNING")
    assert not await image_resolution._image_opencode_bootstrap_ready(HOST_REF)
    assert diagnostic in caplog.text
    assert len(caplog.text) < 4096


def _state(**overrides) -> ResolvedOmnigentDeploymentState:
    payload = {
        "serverImageRef": SERVER_REF,
        "opencodeHostImageRef": HOST_REF,
        "piHostImageRef": None,
        "omnigentBuildDigest": BUILD_DIGEST,
        "architecture": "linux/amd64",
        "resolvedAt": datetime(2026, 8, 25, tzinfo=UTC),
        "source": "auto",
        "details": {
            "opencodeHostCompatibility": {
                "status": "ready",
                "failureCode": None,
                "serverImageRef": SERVER_REF,
                "hostImageRef": HOST_REF,
            }
        },
    }
    payload.update(overrides)
    return ResolvedOmnigentDeploymentState.model_validate(payload)


@pytest.mark.asyncio
async def test_mutable_image_resolution_refreshes_a_cached_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refreshed = "ghcr.io/example/host@sha256:" + "5" * 64
    cached = "ghcr.io/example/host@sha256:" + "6" * 64
    calls: list[str] = []

    async def pull(image, tag):
        calls.append(f"pull:{image}:{tag}")
        return refreshed

    async def inspect(image):
        calls.append(f"inspect:{image}")
        return cached

    monkeypatch.setattr(image_resolution, "_resolve_via_docker_pull", pull)
    monkeypatch.setattr(image_resolution, "_resolve_via_docker_inspect", inspect)

    ref, digest = await image_resolution._resolve_image(
        "IMAGE",
        "TAG",
        "REF",
        {"IMAGE": "ghcr.io/example/host", "TAG": "latest"},
    )

    assert ref == refreshed
    assert digest == "sha256:" + "5" * 64
    assert calls == ["pull:ghcr.io/example/host:latest"]


@pytest.mark.asyncio
async def test_compatibility_uses_the_running_compose_server_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registry pull cannot change authority before Compose cuts over."""

    from moonmind.omnigent.bootstrap import store

    registry_server_ref = "ghcr.io/omnigent-ai/omnigent-server@sha256:" + "9" * 64
    resolved_inputs: list[str] = []

    async def running_server(image, env):
        assert image == "ghcr.io/omnigent-ai/omnigent-server"
        assert env["OMNIGENT_IMAGE_TAG"] == "latest"
        return SERVER_REF

    async def resolve_image(image_env, tag_env, ref_env, env=None):
        del tag_env, ref_env, env
        resolved_inputs.append(image_env)
        if image_env == "OMNIGENT_IMAGE":
            raise AssertionError(
                f"must not resolve the registry server {registry_server_ref}"
            )
        if image_env == "OMNIGENT_OPENCODE_HOST_IMAGE":
            return HOST_REF, "sha256:" + "2" * 64
        return None, None

    async def build_identity(_image_ref):
        return "sha256:" + "1" * 64

    async def version(_image_ref):
        return "0.12.0"

    async def run(cmd, timeout=30):
        del timeout
        if cmd[-1] == image_resolution._PLATFORM_FORMAT:
            return 0, "linux/amd64", ""
        if cmd[0] == "sh":
            assert cmd[1].endswith("services/omnigent/moonmind-host/verify-warm-plugin-cache.sh")
            return 0, '', ''
        if cmd[:4] == ["docker", "image", "inspect", HOST_REF]:
            return 0, "amd64", ""
        raise AssertionError(cmd)

    monkeypatch.setattr(
        image_resolution, "_resolve_running_server_image", running_server
    )
    monkeypatch.setattr(image_resolution, "_resolve_image", resolve_image)
    monkeypatch.setattr(image_resolution, "_image_build_identity", build_identity)
    monkeypatch.setattr(image_resolution, "_image_omnigent_version", version)
    monkeypatch.setattr(image_resolution, "_run", run)
    monkeypatch.setattr(store, "load_resolved_state", lambda: None)

    resolved = await image_resolution.resolve_omnigent_images(
        {
            "OMNIGENT_IMAGE": "ghcr.io/omnigent-ai/omnigent-server",
            "OMNIGENT_IMAGE_TAG": "latest",
            "OMNIGENT_OPENCODE_HOST_IMAGE_REF": HOST_REF,
        }
    )

    assert resolved.server_image_ref == SERVER_REF
    assert resolved.details["serverImageDigest"] == "sha256:" + "1" * 64
    assert resolved.details["opencodeHostCompatibility"]["status"] == "ready"
    assert "OMNIGENT_IMAGE" not in resolved_inputs


@pytest.mark.asyncio
async def test_mutable_server_fails_closed_without_live_compose_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither a registry pull nor persisted state can impersonate Compose."""

    from moonmind.omnigent.bootstrap import store

    async def running_server(_image, _env):
        return None

    async def resolve_image(image_env, tag_env, ref_env, env=None):
        del tag_env, ref_env, env
        if image_env == "OMNIGENT_IMAGE":
            raise AssertionError("mutable server registry state is not authority")
        if image_env == "OMNIGENT_OPENCODE_HOST_IMAGE":
            return HOST_REF, "sha256:" + "2" * 64
        return None, None

    async def build_identity(_image_ref):
        return BUILD_DIGEST

    async def version(_image_ref):
        return "0.12.0"

    async def run(cmd, timeout=30):
        del timeout
        if cmd[-1] == image_resolution._PLATFORM_FORMAT:
            return 0, "linux/amd64", ""
        if cmd[0] == "sh":
            assert cmd[1].endswith("services/omnigent/moonmind-host/verify-warm-plugin-cache.sh")
            return 0, '', ''
        if cmd[:4] == ["docker", "image", "inspect", HOST_REF]:
            return 0, "amd64", ""
        raise AssertionError(cmd)

    monkeypatch.setattr(
        image_resolution, "_resolve_running_server_image", running_server
    )
    monkeypatch.setattr(image_resolution, "_resolve_image", resolve_image)
    monkeypatch.setattr(image_resolution, "_image_build_identity", build_identity)
    monkeypatch.setattr(image_resolution, "_image_omnigent_version", version)
    monkeypatch.setattr(image_resolution, "_run", run)
    monkeypatch.setattr(store, "load_resolved_state", _state)

    resolved = await image_resolution.resolve_omnigent_images(
        {
            "OMNIGENT_IMAGE": "ghcr.io/omnigent-ai/omnigent-server",
            "OMNIGENT_IMAGE_TAG": "latest",
            "OMNIGENT_OPENCODE_HOST_IMAGE_REF": HOST_REF,
        }
    )

    assert resolved.server_image_ref is None
    assert resolved.details["opencodeHostCompatibility"]["failureCode"] == (
        "omnigent_server_build_unavailable"
    )


@pytest.mark.asyncio
async def test_unobservable_docker_keeps_observed_provenance_of_an_immutable_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Docker outage is unknown evidence, not a changed image.

    A deployment update that stopped docker-proxy left bootstrap unable to
    inspect anything; persisting ``buildDigest: null`` for the same immutable
    digest made every Claude and Codex launch fail Host Class admission until
    a later pass happened to observe it again. The labels and binary of an
    immutable digest cannot change, so the prior observation stands while the
    server judgment itself stays unavailable.
    """

    from moonmind.omnigent.bootstrap import store

    previous = _state(
        details={
            "hostImageProvenance": {
                HOST_REF: {"buildDigest": BUILD_DIGEST, "version": "0.12.0"}
            },
            "opencodeHostCompatibility": {
                "status": "ready",
                "failureCode": None,
                "serverImageRef": SERVER_REF,
                "hostImageRef": HOST_REF,
            },
        }
    )

    async def running_server(_image, _env):
        return None

    async def resolve_image(image_env, tag_env, ref_env, env=None):
        del tag_env, env
        if ref_env in {
            "OMNIGENT_OPENCODE_HOST_IMAGE_REF",
            "OMNIGENT_SHARED_HOST_IMAGE_REF",
        }:
            return HOST_REF, "sha256:" + "2" * 64
        return None, None

    async def unobservable(_image_ref):
        return None

    async def run(cmd, timeout=30):
        del cmd, timeout
        return 1, "", "Cannot connect to the Docker daemon"

    monkeypatch.setattr(
        image_resolution, "_resolve_running_server_image", running_server
    )
    monkeypatch.setattr(image_resolution, "_resolve_image", resolve_image)
    monkeypatch.setattr(image_resolution, "_image_build_identity", unobservable)
    monkeypatch.setattr(image_resolution, "_image_omnigent_version", unobservable)
    monkeypatch.setattr(image_resolution, "_run", run)
    monkeypatch.setattr(store, "load_resolved_state", lambda: previous)

    resolved = await image_resolution.resolve_omnigent_images(
        {
            "OMNIGENT_IMAGE": "ghcr.io/omnigent-ai/omnigent-server",
            "OMNIGENT_IMAGE_TAG": "latest",
        }
    )

    assert resolved.details["hostImageProvenance"] == {
        HOST_REF: {"buildDigest": BUILD_DIGEST, "version": "0.12.0"}
    }
    # The server judgment is not fabricated from the retained host evidence.
    assert resolved.details["opencodeHostCompatibility"]["failureCode"] == (
        "omnigent_server_build_unavailable"
    )


@pytest.mark.asyncio
async def test_running_server_resolution_selects_the_compose_repository_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    image_id = "sha256:" + "8" * 64
    unrelated = "ghcr.io/example/unrelated@sha256:" + "7" * 64
    calls: list[list[str]] = []

    async def run(cmd, timeout=30):
        del timeout
        if cmd[0] == "sh":
            assert cmd[1].endswith("services/omnigent/moonmind-host/verify-warm-plugin-cache.sh")
            return 0, '', ''
        calls.append(cmd)
        if cmd[1] == "ps":
            return 0, "container-id\n", ""
        if cmd[1] == "inspect":
            return 0, image_id + "\n", ""
        if cmd[1:3] == ["image", "inspect"]:
            return 0, f'["{unrelated}", "{SERVER_REF}"]\n', ""
        raise AssertionError(cmd)

    monkeypatch.setattr(image_resolution, "_run", run)

    resolved = await image_resolution._resolve_running_server_image(
        "ghcr.io/omnigent-ai/omnigent-server",
        {"MOONMIND_DEPLOYMENT_PROJECT_NAME": "moonmind-test"},
    )

    assert resolved == SERVER_REF
    assert "label=com.docker.compose.project=moonmind-test" in calls[0]
    assert "label=com.docker.compose.service=omnigent" in calls[0]


@pytest.mark.asyncio
async def test_publication_exports_resolved_digests_and_persists_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from moonmind.omnigent.bootstrap import store
    from moonmind.omnigent.harness_platform.host_classes import (
        get_opencode_host_image_ref,
    )

    saved: list[ResolvedOmnigentDeploymentState] = []

    async def resolve(env=None) -> ResolvedOmnigentDeploymentState:
        del env
        return _state()

    monkeypatch.setattr(image_resolution, "resolve_omnigent_images", resolve)
    monkeypatch.setattr(store, "save_resolved_state", saved.append)
    monkeypatch.setattr(store, "load_resolved_state", _state)
    image_resolution.reset_operator_image_configuration()
    # The default Compose path ships these unset.
    for key in (
        "OMNIGENT_IMAGE_REF",
        "OMNIGENT_BUILD_DIGEST",
        "OMNIGENT_OPENCODE_HOST_IMAGE_REF",
    ):
        monkeypatch.delenv(key, raising=False)

    published = await image_resolution.publish_resolved_omnigent_images()

    assert published.opencode_host_image_ref == HOST_REF
    assert [item.opencode_host_image_ref for item in saved] == [HOST_REF]
    # Host Class selection reads the digest straight from the environment, so
    # publication is what makes it selectable at all.
    assert get_opencode_host_image_ref() == HOST_REF


@pytest.mark.asyncio
async def test_default_resolution_records_independent_build_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default tag path records the server and host identities separately."""

    from moonmind.omnigent.bootstrap import store

    server_image_digest = BUILD_DIGEST
    host_image_digest = "sha256:" + "2" * 64

    async def resolve_image(image_env, tag_env, ref_env, env=None):
        del tag_env, env
        if image_env == "OMNIGENT_IMAGE":
            return SERVER_REF, server_image_digest
        if image_env == "OMNIGENT_OPENCODE_HOST_IMAGE":
            return HOST_REF, host_image_digest
        if ref_env == "OMNIGENT_PI_HOST_IMAGE_REF":
            return None, None
        if ref_env == "OMNIGENT_SHARED_HOST_IMAGE_REF":
            return None, None
        raise AssertionError(image_env)

    async def run(cmd, timeout=30):
        del timeout
        if cmd[-1] == image_resolution._PLATFORM_FORMAT:
            return 0, "linux/amd64", ""
        if cmd[0] == "sh":
            assert cmd[1].endswith("services/omnigent/moonmind-host/verify-warm-plugin-cache.sh")
            return 0, '', ''
        if cmd[:4] == ["docker", "image", "inspect", HOST_REF]:
            if cmd[-1] == "{{json .Config.Labels}}":
                return (
                    0,
                    '{"moonmind.omnigent.build_digest":"' + BUILD_DIGEST + '"}',
                    "",
                )
            if cmd[-1] == "{{.Architecture}}":
                return 0, "amd64", ""
        if cmd[:5] == [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "/opt/venv/bin/omnigent",
        ]:
            return 0, "omnigent 0.12.0 (built for test)\n", ""
        raise AssertionError(cmd)

    monkeypatch.setattr(image_resolution, "_resolve_image", resolve_image)
    monkeypatch.setattr(image_resolution, "_run", run)
    monkeypatch.setattr(store, "load_resolved_state", lambda: None)

    resolved = await image_resolution.resolve_omnigent_images({})

    assert resolved.server_image_ref == SERVER_REF
    assert resolved.opencode_host_image_ref == HOST_REF
    assert resolved.omnigent_build_digest == BUILD_DIGEST
    assert resolved.details == {
        "serverImageDigest": server_image_digest,
        "sharedHostImageSelection": None,
        "hostImageProvenance": {
            HOST_REF: {"buildDigest": BUILD_DIGEST, "version": "0.12.0"}
        },
        "buildIdentitySource": "server-image-digest",
        "opencodeHostCompatibility": {
            "status": "ready",
            "failureCode": None,
            "serverImageRef": SERVER_REF,
            "hostImageRef": HOST_REF,
            "serverBuildDigest": server_image_digest,
            "hostBuildDigest": BUILD_DIGEST,
            "serverVersion": "0.12.0",
            "hostVersion": "0.12.0",
            "pendingHost": None,
        },
    }


@pytest.mark.asyncio
async def test_resolution_quarantines_operator_and_host_build_identity_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from moonmind.omnigent.bootstrap import store

    async def resolve_image(image_env, tag_env, ref_env, env=None):
        del tag_env, ref_env, env
        if image_env == "OMNIGENT_IMAGE":
            return SERVER_REF, BUILD_DIGEST
        if image_env == "OMNIGENT_OPENCODE_HOST_IMAGE":
            return HOST_REF, "sha256:" + "2" * 64
        return None, None

    async def run(cmd, timeout=30):
        del timeout
        if cmd[-1] == image_resolution._PLATFORM_FORMAT:
            return 0, "linux/amd64", ""
        if cmd[0] == "sh":
            assert cmd[1].endswith("services/omnigent/moonmind-host/verify-warm-plugin-cache.sh")
            return 0, '', ''
        if cmd[:4] == ["docker", "image", "inspect", HOST_REF]:
            if cmd[-1] == "{{json .Config.Labels}}":
                return (
                    0,
                    '{"moonmind.omnigent.build_digest":"' + BUILD_DIGEST + '"}',
                    "",
                )
            if cmd[-1] == "{{.Architecture}}":
                return 0, "amd64", ""
        if cmd[:5] == [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "/opt/venv/bin/omnigent",
        ]:
            return 0, "omnigent 0.12.0 (built for test)\n", ""
        raise AssertionError(cmd)

    monkeypatch.setattr(image_resolution, "_resolve_image", resolve_image)
    monkeypatch.setattr(image_resolution, "_run", run)
    monkeypatch.setattr(store, "load_resolved_state", lambda: None)

    resolved = await image_resolution.resolve_omnigent_images(
        {"OMNIGENT_BUILD_DIGEST": "sha256:" + "4" * 64}
    )

    assert resolved.omnigent_build_digest == BUILD_DIGEST
    assert resolved.details["buildIdentitySource"] == "server-image-quarantine"
    assert resolved.details["opencodeHostCompatibility"] == {
        "status": "blocked",
        "failureCode": "omnigent_operator_host_build_mismatch",
        "serverImageRef": SERVER_REF,
        "hostImageRef": HOST_REF,
        "serverBuildDigest": BUILD_DIGEST,
        "hostBuildDigest": BUILD_DIGEST,
        "serverVersion": "0.12.0",
        "hostVersion": "0.12.0",
        "pendingHost": None,
    }


@pytest.mark.asyncio
async def test_resolution_accepts_an_explicit_independently_paired_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Operator build authority need not equal a registry manifest digest."""

    from moonmind.omnigent.bootstrap import store

    async def resolve_image(image_env, tag_env, ref_env, env=None):
        del tag_env, ref_env, env
        if image_env == "OMNIGENT_IMAGE":
            return SERVER_REF, "sha256:" + "1" * 64
        if image_env == "OMNIGENT_OPENCODE_HOST_IMAGE":
            return HOST_REF, "sha256:" + "2" * 64
        return None, None

    async def build_identity(_image_ref):
        return BUILD_DIGEST

    async def version(_image_ref):
        return "0.12.0"

    async def run(cmd, timeout=30):
        del timeout
        if cmd[-1] == image_resolution._PLATFORM_FORMAT:
            return 0, "linux/amd64", ""
        if cmd[0] == "sh":
            assert cmd[1].endswith("services/omnigent/moonmind-host/verify-warm-plugin-cache.sh")
            return 0, '', ''
        if cmd[:4] == ["docker", "image", "inspect", HOST_REF]:
            return 0, "amd64", ""
        raise AssertionError(cmd)

    monkeypatch.setattr(image_resolution, "_resolve_image", resolve_image)
    monkeypatch.setattr(image_resolution, "_image_build_identity", build_identity)
    monkeypatch.setattr(image_resolution, "_image_omnigent_version", version)
    monkeypatch.setattr(image_resolution, "_run", run)
    monkeypatch.setattr(store, "load_resolved_state", lambda: None)

    resolved = await image_resolution.resolve_omnigent_images(
        {"OMNIGENT_BUILD_DIGEST": BUILD_DIGEST}
    )

    assert resolved.omnigent_build_digest == "sha256:" + "1" * 64
    assert resolved.details["buildIdentitySource"] == "server-image-digest"
    assert resolved.details["opencodeHostCompatibility"]["status"] == "ready"


@pytest.mark.asyncio
async def test_resolution_records_server_and_host_build_drift_without_quarantine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A release difference alone does not defeat a passing bootstrap probe."""

    from moonmind.omnigent.bootstrap import store

    server_build = "sha256:" + "1" * 64
    stale_host_build = "sha256:" + "2" * 64

    async def resolve_image(image_env, tag_env, ref_env, env=None):
        del tag_env, ref_env, env
        if image_env == "OMNIGENT_IMAGE":
            return SERVER_REF, server_build
        if image_env == "OMNIGENT_OPENCODE_HOST_IMAGE":
            return HOST_REF, "sha256:" + "3" * 64
        return None, None

    async def run(cmd, timeout=30):
        del timeout
        if cmd[-1] == image_resolution._PLATFORM_FORMAT:
            return 0, "linux/amd64", ""
        if cmd[0] == "sh":
            assert cmd[1].endswith("services/omnigent/moonmind-host/verify-warm-plugin-cache.sh")
            return 0, '', ''
        if cmd[:4] == ["docker", "image", "inspect", HOST_REF]:
            if cmd[-1] == "{{json .Config.Labels}}":
                return (
                    0,
                    '{"moonmind.omnigent.build_digest":"' + stale_host_build + '"}',
                    "",
                )
            if cmd[-1] == "{{.Architecture}}":
                return 0, "arm64", ""
        if cmd[:5] == [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "/opt/venv/bin/omnigent",
        ]:
            version = "0.12.0" if cmd[-2] == SERVER_REF else "0.11.0"
            return 0, f"omnigent {version} (built for test)\n", ""
        raise AssertionError(cmd)

    monkeypatch.setattr(image_resolution, "_resolve_image", resolve_image)
    monkeypatch.setattr(image_resolution, "_run", run)
    monkeypatch.setattr(store, "load_resolved_state", lambda: None)

    resolved = await image_resolution.resolve_omnigent_images({})

    assert resolved.server_image_ref == SERVER_REF
    assert resolved.opencode_host_image_ref == HOST_REF
    assert resolved.omnigent_build_digest == server_build
    assert resolved.details["opencodeHostCompatibility"] == {
        "status": "ready",
        "failureCode": None,
        "serverImageRef": SERVER_REF,
        "hostImageRef": HOST_REF,
        "serverBuildDigest": server_build,
        "hostBuildDigest": stale_host_build,
        "serverVersion": "0.12.0",
        "hostVersion": "0.11.0",
        "pendingHost": None,
    }


@pytest.mark.asyncio
async def test_resolution_records_mislabeled_host_version_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from moonmind.omnigent.bootstrap import store

    async def resolve_image(image_env, tag_env, ref_env, env=None):
        del tag_env, ref_env, env
        if image_env == "OMNIGENT_IMAGE":
            return SERVER_REF, BUILD_DIGEST
        if image_env == "OMNIGENT_OPENCODE_HOST_IMAGE":
            return HOST_REF, "sha256:" + "2" * 64
        return None, None

    async def run(cmd, timeout=30):
        del timeout
        if cmd[-1] == image_resolution._PLATFORM_FORMAT:
            return 0, "linux/amd64", ""
        if cmd[0] == "sh":
            assert cmd[1].endswith("services/omnigent/moonmind-host/verify-warm-plugin-cache.sh")
            return 0, '', ''
        if cmd[:4] == ["docker", "image", "inspect", HOST_REF]:
            if cmd[-1] == "{{json .Config.Labels}}":
                return (
                    0,
                    '{"moonmind.omnigent.build_digest":"' + BUILD_DIGEST + '"}',
                    "",
                )
            if cmd[-1] == "{{.Architecture}}":
                return 0, "amd64", ""
        if cmd[:5] == [
            "docker",
            "run",
            "--rm",
            "--entrypoint",
            "/opt/venv/bin/omnigent",
        ]:
            version = "0.12.0" if cmd[-2] == SERVER_REF else "0.11.0"
            return 0, f"omnigent {version} (built for test)\n", ""
        raise AssertionError(cmd)

    monkeypatch.setattr(image_resolution, "_resolve_image", resolve_image)
    monkeypatch.setattr(image_resolution, "_run", run)
    monkeypatch.setattr(store, "load_resolved_state", lambda: None)

    resolved = await image_resolution.resolve_omnigent_images({})

    compatibility = resolved.details["opencodeHostCompatibility"]
    assert compatibility["status"] == "ready"
    assert compatibility["failureCode"] is None
    assert compatibility["hostVersion"] == "0.11.0"


@pytest.mark.asyncio
async def test_resolution_never_reads_a_digest_publication_exported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A published digest must not masquerade as an operator pin.

    ``_resolve_image`` short-circuits on an explicitly pinned ref, and the
    registry-acquiring policy leg keys on the same variables, so resolving
    against a self-published digest would permanently disable tag refresh for
    every configured mutable tag.
    """

    from moonmind.omnigent.bootstrap import store

    observed: list[str] = []

    async def resolve(env=None):
        source = env if env is not None else {}
        observed.append(str(source.get("OMNIGENT_OPENCODE_HOST_IMAGE_REF") or ""))
        return _state()

    monkeypatch.setattr(image_resolution, "resolve_omnigent_images", resolve)
    monkeypatch.setattr(store, "save_resolved_state", lambda _state: None)
    image_resolution.reset_operator_image_configuration()
    monkeypatch.delenv("OMNIGENT_OPENCODE_HOST_IMAGE_REF", raising=False)
    monkeypatch.setenv("OMNIGENT_OPENCODE_HOST_IMAGE", "ghcr.io/example/host")
    monkeypatch.setenv("OMNIGENT_OPENCODE_HOST_IMAGE_TAG", "1.18.11")

    await image_resolution.publish_resolved_omnigent_images()
    # Publication exported the digest into the live environment...
    import os

    assert os.environ["OMNIGENT_OPENCODE_HOST_IMAGE_REF"] == HOST_REF
    await image_resolution.publish_resolved_omnigent_images()

    # ...but the second pass still resolved from the unset operator baseline.
    assert observed == ["", ""]
    image_resolution.reset_operator_image_configuration()


def test_operator_pin_is_preserved_as_resolution_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit operator pin stays authoritative over the tag."""

    pinned = "ghcr.io/example/host@sha256:" + "7" * 64
    image_resolution.reset_operator_image_configuration()
    monkeypatch.setenv("OMNIGENT_OPENCODE_HOST_IMAGE_REF", pinned)

    configuration = image_resolution.operator_image_configuration()
    assert configuration["OMNIGENT_OPENCODE_HOST_IMAGE_REF"] == pinned

    # Even after publication overwrites the live value, the baseline is the pin.
    monkeypatch.setenv("OMNIGENT_OPENCODE_HOST_IMAGE_REF", HOST_REF)
    assert (
        image_resolution.operator_image_configuration()[
            "OMNIGENT_OPENCODE_HOST_IMAGE_REF"
        ]
        == pinned
    )
    image_resolution.reset_operator_image_configuration()


def test_resolution_input_follows_the_installed_release_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """An API that outlived a release resolves the release now installed.

    Compose rendered the previous release's refs into this process at start;
    the desired-state record the release controller wrote since is the
    deployment's image configuration, so no API recreation is needed.
    """

    import json

    previous = "ghcr.io/example/server@sha256:" + "4" * 64
    installed_server = "ghcr.io/example/server@sha256:" + "8" * 64
    installed_host = "ghcr.io/example/host@sha256:" + "9" * 64
    record_file = tmp_path / "desired-state.json"
    monkeypatch.setenv("MOONMIND_DEPLOYMENT_DESIRED_STATE_JSON_FILE", str(record_file))
    image_resolution.reset_operator_image_configuration()
    monkeypatch.setenv("OMNIGENT_IMAGE_REF", previous)
    monkeypatch.delenv("OMNIGENT_OPENCODE_HOST_IMAGE_REF", raising=False)
    monkeypatch.delenv("OMNIGENT_SHARED_HOST_IMAGE_REF", raising=False)

    # Without an installed record the startup configuration stands.
    assert image_resolution.operator_image_configuration()["OMNIGENT_IMAGE_REF"] == (
        previous
    )

    record_file.write_text(
        json.dumps(
            {
                "omnigentRelease": {
                    "revision": 2,
                    "serverImageRef": installed_server,
                    "hostImageRefs": {"shared": installed_host, "opencode": ""},
                }
            }
        )
    )
    configuration = image_resolution.operator_image_configuration()
    assert configuration["OMNIGENT_IMAGE_REF"] == installed_server
    assert configuration["OMNIGENT_SHARED_HOST_IMAGE_REF"] == installed_host
    assert "OMNIGENT_OPENCODE_HOST_IMAGE_REF" not in configuration
    image_resolution.reset_operator_image_configuration()


def test_selectors_fall_back_to_persisted_state_for_worker_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the API resolves images; every host-launching process selects one."""

    from moonmind.omnigent.bootstrap import store
    from moonmind.omnigent.harness_platform import host_classes

    monkeypatch.delenv("OMNIGENT_OPENCODE_HOST_IMAGE_REF", raising=False)
    monkeypatch.setattr(store, "load_resolved_state", lambda: None)
    with pytest.raises(Exception):
        host_classes.get_opencode_host_image_ref()

    # Workers mount the same resolved-state file the API writes.
    monkeypatch.setattr(store, "load_resolved_state", _state)
    assert host_classes.get_opencode_host_image_ref() == HOST_REF

    # A placeholder digest in persisted state still fails closed.
    monkeypatch.setattr(
        store,
        "load_resolved_state",
        lambda: _state(opencodeHostImageRef="ghcr.io/x/y@sha256:" + "0" * 64),
    )
    with pytest.raises(Exception):
        host_classes.get_opencode_host_image_ref()


def test_selectors_reject_a_quarantined_server_host_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All planning and worker processes consume the resolver's verdict."""

    from moonmind.omnigent.bootstrap import store
    from moonmind.omnigent.harness_platform import host_classes

    blocked = _state(
        details={
            "opencodeHostCompatibility": {
                "status": "blocked",
                "failureCode": "omnigent_server_host_version_mismatch",
                "serverImageRef": SERVER_REF,
                "hostImageRef": HOST_REF,
            }
        }
    )
    monkeypatch.setenv("OMNIGENT_OPENCODE_HOST_IMAGE_REF", HOST_REF)
    monkeypatch.setattr(store, "load_resolved_state", lambda: blocked)

    with pytest.raises(
        Exception,
        match="OpenCode Host Class is quarantined.*server_host_version_mismatch",
    ):
        host_classes.get_opencode_host_image_ref()


def test_selectors_follow_the_installed_pair_over_a_stale_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker that outlived a release selects the installed images.

    Compose copied the previous release's refs into this process when it was
    created; the resolved state is what the release and the API image leg
    verified afterwards, so it decides the selection without recreating the
    process.
    """

    from moonmind.omnigent.bootstrap import store
    from moonmind.omnigent.harness_platform import host_classes

    previous_server = "ghcr.io/example/omnigent-server@sha256:" + "4" * 64
    previous_host = "ghcr.io/example/opencode-host@sha256:" + "5" * 64
    monkeypatch.setenv("OMNIGENT_IMAGE_REF", previous_server)
    monkeypatch.setenv("OMNIGENT_OPENCODE_HOST_IMAGE_REF", previous_host)
    monkeypatch.setattr(store, "load_resolved_state", _state)

    assert host_classes.get_opencode_host_image_ref() == HOST_REF


def test_selectors_reject_compatibility_evidence_for_a_different_image_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ready verdict cannot authorize a host it did not judge."""

    from moonmind.omnigent.bootstrap import store
    from moonmind.omnigent.harness_platform import host_classes

    changed_host = "ghcr.io/example/opencode-host@sha256:" + "5" * 64
    monkeypatch.setattr(
        store,
        "load_resolved_state",
        lambda: _state(opencodeHostImageRef=changed_host),
    )

    with pytest.raises(Exception, match="evidence does not match"):
        host_classes.get_opencode_host_image_ref()


@pytest.mark.asyncio
async def test_publication_never_clears_an_operator_pinned_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unresolvable optional image must not erase what the operator pinned."""

    from moonmind.omnigent.bootstrap import store

    async def resolve(env=None) -> ResolvedOmnigentDeploymentState:
        del env
        return _state(piHostImageRef=None)

    pinned_pi = "ghcr.io/moonladderstudios/omnigent-host-pi@sha256:" + "4" * 64
    monkeypatch.setattr(image_resolution, "resolve_omnigent_images", resolve)
    monkeypatch.setattr(store, "save_resolved_state", lambda _state: None)
    image_resolution.reset_operator_image_configuration()
    monkeypatch.setenv("OMNIGENT_PI_HOST_IMAGE_REF", pinned_pi)

    await image_resolution.publish_resolved_omnigent_images()

    import os

    assert os.environ["OMNIGENT_PI_HOST_IMAGE_REF"] == pinned_pi


@pytest.mark.parametrize("explicit_pin", [False, True])
@pytest.mark.parametrize(
    "failure_code",
    [
        "omnigent_host_bootstrap_contract_missing",
        "omnigent_server_host_build_mismatch",  # Persisted pre-compatibility quarantine.
        "omnigent_server_host_version_mismatch",
        "omnigent_server_host_version_probe_failed",
    ],
)
def test_host_selection_preserves_quarantine_reason(
    monkeypatch, explicit_pin, failure_code
):
    """Replay Create's escaped misleading digest error through selection."""
    from types import SimpleNamespace

    from moonmind.omnigent.bootstrap import store
    from moonmind.omnigent.harness_platform.host_classes import (
        OmnigentHostClassSelector,
    )
    from moonmind.omnigent.harness_platform.failures import (
        HarnessPlatformError,
        HarnessPlatformFailure,
    )

    state = _state(
        sharedHostImageRef=HOST_REF,
        details={
            "opencodeHostCompatibility": {
                "status": "blocked",
                "failureCode": failure_code,
                "serverImageRef": SERVER_REF,
                "hostImageRef": HOST_REF,
            }
        },
    )
    monkeypatch.setattr(store, "load_resolved_state", lambda: state)
    environment = {"OMNIGENT_SHARED_HOST_IMAGE_REF": HOST_REF} if explicit_pin else {}
    with pytest.raises(HarnessPlatformError) as caught:
        OmnigentHostClassSelector(environment=environment).select(
            harness=SimpleNamespace(id="opencode-native"),
            omnigent_version="0.12.0",
            integration_mode="native-server",
            materializer_refs=["opencode-auth-json@1"],
            requested_host_class_ref="omnigent-opencode@2",
        )
    assert caught.value.code == HarnessPlatformFailure.OMNIGENT_HOST_CLASS_UNAVAILABLE
    assert failure_code in str(caught.value)
    assert "quarantined" in str(caught.value)
    assert "not digest-pinned" not in str(caught.value)


@pytest.mark.parametrize(
    "image_ref, expected",
    [
        ("", "must be set to a digest-pinned image ref"),
        ("ghcr.io/example/host:latest", "must be set to a digest-pinned image ref"),
        ("ghcr.io/example/host@sha256:" + "0" * 64, "digest must not be a placeholder"),
        (HOST_REF, "compatibility evidence does not match"),
    ],
)
def test_host_selection_preserves_adjacent_image_failures(
    monkeypatch, image_ref, expected
):
    from types import SimpleNamespace

    from moonmind.omnigent.bootstrap import store
    from moonmind.omnigent.harness_platform.host_classes import (
        OmnigentHostClassSelector,
    )
    from moonmind.omnigent.harness_platform.failures import HarnessPlatformError

    monkeypatch.setattr(store, "load_resolved_state", lambda: None)
    with pytest.raises(HarnessPlatformError, match=expected):
        OmnigentHostClassSelector(
            environment={"OMNIGENT_SHARED_HOST_IMAGE_REF": image_ref}
        ).select(
            harness=SimpleNamespace(id="opencode-native"),
            omnigent_version="0.12.0",
            integration_mode="native-server",
            materializer_refs=["opencode-auth-json@1"],
            requested_host_class_ref="omnigent-opencode@2",
        )


# --- Server-keyed host selection -------------------------------------------
#
# Replay of the 2026-09-09 production failure: the host publish workflow
# tracks ``omnigent-server:latest`` and republished the mutable ``1.18.11`` tag
# for Omnigent 0.13.0 while Compose was still running the 0.12.0 server. The
# resolver keeps the admitted host when the new image fails its own bootstrap
# contract, regardless of the observed version numbers.

HOST_REPOSITORY = "ghcr.io/moonladderstudios/omnigent-host-moonmind"
RUNNING_SERVER_BUILD = "sha256:" + "1" * 64
NEWER_SERVER_BUILD = "sha256:" + "9" * 64
ADMITTED_HOST = HOST_REPOSITORY + "@sha256:" + "a" * 64
NEWER_HOST = HOST_REPOSITORY + "@sha256:" + "b" * 64
_HOST_BUILDS = {ADMITTED_HOST: RUNNING_SERVER_BUILD, NEWER_HOST: NEWER_SERVER_BUILD}
_HOST_VERSIONS = {ADMITTED_HOST: "0.12.0", NEWER_HOST: "0.13.0"}


def _install_paired_runtime_fakes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    server_build: str,
    server_version: str,
    fresh_host: str | None,
    shared_host: str | None = None,
    previous: ResolvedOmnigentDeploymentState | None,
    server_unavailable: bool = False,
    bootstrap_fail_hosts: frozenset[str] = frozenset(),
) -> dict[str, list]:
    from moonmind.omnigent.bootstrap import store

    observed: dict[str, list] = {"probes": [], "version_probes": []}

    if server_unavailable:

        async def running_server(_image, _env):
            return None

        monkeypatch.setattr(
            image_resolution, "_resolve_running_server_image", running_server
        )

    async def resolve_image(image_env, tag_env, ref_env, env=None):
        del tag_env, ref_env, env
        if image_env == "OMNIGENT_IMAGE":
            return SERVER_REF, server_build
        if image_env == "OMNIGENT_OPENCODE_HOST_IMAGE":
            return (fresh_host, _extract(fresh_host)) if fresh_host else (None, None)
        if image_env == "OMNIGENT_SHARED_HOST_IMAGE":
            return (shared_host, _extract(shared_host)) if shared_host else (None, None)
        return None, None

    async def run(cmd, timeout=30):
        del timeout
        if cmd[-1] == image_resolution._PLATFORM_FORMAT:
            return 0, "linux/amd64", ""
        if cmd[0] == "sh":
            observed["probes"].append(cmd[2])
            if cmd[2] in bootstrap_fail_hosts:
                return 1, "", "bootstrap failed"
            return 0, "", ""
        if cmd[:3] == ["docker", "image", "inspect"]:
            ref = cmd[3]
            if cmd[-1] == "{{json .Config.Labels}}":
                build = _HOST_BUILDS.get(ref)
                if build is None:
                    return 1, "", "No such image"
                return 0, '{"moonmind.omnigent.build_digest":"' + build + '"}', ""
            if cmd[-1] == "{{.Architecture}}":
                return 0, "arm64", ""
        if cmd[:5] == ["docker", "run", "--rm", "--entrypoint", "/opt/venv/bin/omnigent"]:
            ref = cmd[-2]
            observed["version_probes"].append(ref)
            version = server_version if ref == SERVER_REF else _HOST_VERSIONS.get(ref)
            if version is None:
                return 1, "", "No such image"
            return 0, f"omnigent {version} (built for test)\n", ""
        if cmd[:2] == ["docker", "pull"]:
            return 1, "", "registry unavailable in test"
        raise AssertionError(cmd)

    monkeypatch.setattr(image_resolution, "_resolve_image", resolve_image)
    monkeypatch.setattr(image_resolution, "_run", run)
    monkeypatch.setattr(store, "load_resolved_state", lambda: previous)
    return observed


def _extract(ref: str | None) -> str | None:
    return "sha256:" + ref.rsplit("@sha256:", 1)[-1] if ref else None


def _admitted_previous(host: str = ADMITTED_HOST) -> ResolvedOmnigentDeploymentState:
    return _state(
        opencodeHostImageRef=host,
        sharedHostImageRef=host,
        omnigentBuildDigest=RUNNING_SERVER_BUILD,
        details={
            "opencodeHostCompatibility": {
                "status": "ready",
                "failureCode": None,
                "serverImageRef": SERVER_REF,
                "hostImageRef": host,
            }
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "configuration",
    [
        {},
        {
            "OMNIGENT_SHARED_HOST_IMAGE": "ghcr.io/moonladderstudios/omnigent-host-moonmind",
            "OMNIGENT_SHARED_HOST_IMAGE_TAG": "latest",
        },
    ],
)
async def test_newer_host_with_failed_bootstrap_keeps_the_admitted_host(
    monkeypatch: pytest.MonkeyPatch,
    configuration,
) -> None:
    """Replay: registry host moved to 0.13.0 while Compose still runs 0.12.0."""

    observed = _install_paired_runtime_fakes(
        monkeypatch,
        server_build=RUNNING_SERVER_BUILD,
        server_version="0.12.0",
        fresh_host=NEWER_HOST,
        shared_host=NEWER_HOST,
        previous=_admitted_previous(),
        bootstrap_fail_hosts=frozenset({NEWER_HOST}),
    )

    resolved = await image_resolution.resolve_omnigent_images(configuration)

    assert resolved.opencode_host_image_ref == ADMITTED_HOST
    # The shared host follows the admitted digest after the fresh image fails.
    assert resolved.shared_host_image_ref == ADMITTED_HOST
    assert resolved.omnigent_build_digest == RUNNING_SERVER_BUILD
    assert resolved.details["buildIdentitySource"] == "server-image-digest"
    assert resolved.details["opencodeHostCompatibility"] == {
        "status": "ready",
        "failureCode": None,
        "serverImageRef": SERVER_REF,
        "hostImageRef": ADMITTED_HOST,
        "serverBuildDigest": RUNNING_SERVER_BUILD,
        "hostBuildDigest": RUNNING_SERVER_BUILD,
        "serverVersion": "0.12.0",
        "hostVersion": "0.12.0",
        "pendingHost": {
            "imageRef": NEWER_HOST,
            "buildDigest": NEWER_SERVER_BUILD,
            "version": "0.13.0",
            "failureCode": "omnigent_host_bootstrap_contract_missing",
        },
    }
    assert observed["probes"] == [NEWER_HOST, ADMITTED_HOST]


@pytest.mark.asyncio
async def test_updated_server_adopts_the_pending_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The operator recovery path: once Compose runs 0.13.0 the fresh tag wins."""

    observed = _install_paired_runtime_fakes(
        monkeypatch,
        server_build=NEWER_SERVER_BUILD,
        server_version="0.13.0",
        fresh_host=NEWER_HOST,
        shared_host=NEWER_HOST,
        previous=_admitted_previous(),
    )

    resolved = await image_resolution.resolve_omnigent_images({})

    assert resolved.opencode_host_image_ref == NEWER_HOST
    assert resolved.shared_host_image_ref == NEWER_HOST
    compatibility = resolved.details["opencodeHostCompatibility"]
    assert compatibility["status"] == "ready"
    assert compatibility["pendingHost"] is None
    # The fresh candidate was admitted first; the old host was never probed.
    assert ADMITTED_HOST not in observed["version_probes"]
    assert observed["probes"] == [NEWER_HOST]


@pytest.mark.asyncio
async def test_no_bootstrap_ready_host_quarantines_the_fresh_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither candidate can start OpenCode with the required offline cache."""

    unrelated_server_build = "sha256:" + "5" * 64
    observed = _install_paired_runtime_fakes(
        monkeypatch,
        server_build=unrelated_server_build,
        server_version="0.14.0",
        fresh_host=NEWER_HOST,
        previous=_admitted_previous(),
        bootstrap_fail_hosts=frozenset({NEWER_HOST, ADMITTED_HOST}),
    )

    resolved = await image_resolution.resolve_omnigent_images({})

    assert resolved.opencode_host_image_ref == NEWER_HOST
    assert resolved.omnigent_build_digest == unrelated_server_build
    assert resolved.details["buildIdentitySource"] == "server-image-quarantine"
    compatibility = resolved.details["opencodeHostCompatibility"]
    assert compatibility["status"] == "blocked"
    assert compatibility["failureCode"] == "omnigent_host_bootstrap_contract_missing"
    assert compatibility["hostImageRef"] == NEWER_HOST
    assert compatibility["hostBuildDigest"] == NEWER_SERVER_BUILD
    assert compatibility["pendingHost"] is None
    # Both candidates were judged and failed the bootstrap probe.
    assert set(observed["version_probes"]) >= {ADMITTED_HOST, NEWER_HOST}
    assert observed["probes"] == [NEWER_HOST, ADMITTED_HOST]
    # The retained shared host reuses its verdict from that same judgment.
    shared = resolved.details["sharedHostOpencodeCompatibility"]
    assert shared["hostImageRef"] == ADMITTED_HOST
    assert shared["status"] == "blocked"


@pytest.mark.asyncio
async def test_explicit_operator_pin_is_quarantined_never_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed = _install_paired_runtime_fakes(
        monkeypatch,
        server_build=RUNNING_SERVER_BUILD,
        server_version="0.12.0",
        fresh_host=NEWER_HOST,
        previous=_admitted_previous(),
        bootstrap_fail_hosts=frozenset({NEWER_HOST}),
    )

    resolved = await image_resolution.resolve_omnigent_images(
        {"OMNIGENT_OPENCODE_HOST_IMAGE_REF": NEWER_HOST}
    )

    assert resolved.opencode_host_image_ref == NEWER_HOST
    compatibility = resolved.details["opencodeHostCompatibility"]
    assert compatibility["status"] == "blocked"
    assert compatibility["failureCode"] == "omnigent_host_bootstrap_contract_missing"
    assert compatibility["pendingHost"] is None
    # The explicit OpenCode image is not substituted. The separately selected
    # shared image is judged on its own, since omnigent-opencode@2 runs it.
    assert observed["probes"] == [NEWER_HOST, ADMITTED_HOST]
    assert ADMITTED_HOST in resolved.details["hostImageProvenance"]
    shared = resolved.details["sharedHostOpencodeCompatibility"]
    assert shared["hostImageRef"] == ADMITTED_HOST
    assert shared["status"] == "ready"


@pytest.mark.asyncio
async def test_previous_host_from_another_repository_is_not_a_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    foreign_host = "ghcr.io/example/other-host@sha256:" + "d" * 64
    observed = _install_paired_runtime_fakes(
        monkeypatch,
        server_build=RUNNING_SERVER_BUILD,
        server_version="0.12.0",
        fresh_host=NEWER_HOST,
        previous=_admitted_previous(foreign_host),
        bootstrap_fail_hosts=frozenset({NEWER_HOST}),
    )

    resolved = await image_resolution.resolve_omnigent_images({})

    assert resolved.opencode_host_image_ref == NEWER_HOST
    assert resolved.details["opencodeHostCompatibility"]["status"] == "blocked"
    assert foreign_host not in observed["probes"]
    assert foreign_host in resolved.details["hostImageProvenance"]


@pytest.mark.asyncio
async def test_unresolvable_tag_still_judges_the_admitted_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Registry outage: the persisted host is a candidate, not blind authority."""

    observed = _install_paired_runtime_fakes(
        monkeypatch,
        server_build=RUNNING_SERVER_BUILD,
        server_version="0.12.0",
        fresh_host=None,
        previous=_admitted_previous(),
    )

    resolved = await image_resolution.resolve_omnigent_images({})

    assert resolved.opencode_host_image_ref == ADMITTED_HOST
    compatibility = resolved.details["opencodeHostCompatibility"]
    assert compatibility["status"] == "ready"
    assert compatibility["pendingHost"] is None
    assert observed["probes"] == [ADMITTED_HOST]


def test_quarantine_error_names_the_judged_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The escaped failure only said 'mismatch'; operators need the pair."""

    from moonmind.omnigent.bootstrap import store
    from moonmind.omnigent.harness_platform import host_classes

    blocked = _state(
        details={
            "opencodeHostCompatibility": {
                "status": "blocked",
                "failureCode": "omnigent_server_host_version_mismatch",
                "serverImageRef": SERVER_REF,
                "hostImageRef": HOST_REF,
                "serverBuildDigest": RUNNING_SERVER_BUILD,
                "hostBuildDigest": NEWER_SERVER_BUILD,
                "serverVersion": "0.12.0",
                "hostVersion": "0.13.0",
            }
        }
    )
    monkeypatch.setenv("OMNIGENT_OPENCODE_HOST_IMAGE_REF", HOST_REF)
    monkeypatch.setattr(store, "load_resolved_state", lambda: blocked)

    with pytest.raises(Exception) as caught:
        host_classes.get_opencode_host_image_ref()

    message = str(caught.value)
    assert "omnigent_server_host_version_mismatch" in message
    assert "server omnigent 0.12.0 build sha256:111111111111" in message
    assert "host omnigent 0.13.0 build sha256:999999999999" in message
    assert "recheck host qualification" in message


@pytest.mark.asyncio
async def test_unavailable_server_evidence_retains_the_admitted_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restarting Omnigent container must not let the fresh tag replace the
    admitted digest before anything has been judged (PR #4170 review)."""

    observed = _install_paired_runtime_fakes(
        monkeypatch,
        server_build=RUNNING_SERVER_BUILD,
        server_version="0.12.0",
        fresh_host=NEWER_HOST,
        previous=_admitted_previous(),
        server_unavailable=True,
    )

    resolved = await image_resolution.resolve_omnigent_images(
        {
            "OMNIGENT_IMAGE": "ghcr.io/omnigent-ai/omnigent-server",
            "OMNIGENT_IMAGE_TAG": "latest",
        }
    )

    assert resolved.server_image_ref is None
    # The persisted ref is still the admitted host, so the next pass judges it.
    assert resolved.opencode_host_image_ref == ADMITTED_HOST
    compatibility = resolved.details["opencodeHostCompatibility"]
    assert compatibility["status"] == "blocked"
    assert compatibility["failureCode"] == "omnigent_server_build_unavailable"
    assert compatibility["hostImageRef"] == ADMITTED_HOST
    assert compatibility["pendingHost"] is None
    assert NEWER_HOST not in observed["version_probes"]
    assert observed["probes"] == []


@pytest.mark.parametrize(
    "failure_code, expects_server_update",
    [
        ("omnigent_server_host_build_mismatch", True),  # Historical persisted state.
        ("omnigent_server_host_version_mismatch", False),
        ("omnigent_operator_host_build_mismatch", False),
        ("omnigent_host_build_identity_unavailable", False),
        ("omnigent_server_host_version_probe_failed", False),
        ("omnigent_host_bootstrap_contract_missing", False),
        ("", False),
    ],
)
def test_pending_host_remediation_matches_the_failure(
    failure_code: str, expects_server_update: bool
) -> None:
    """Only server drift is cured by moving the server (PR #4170 review)."""

    remediation = image_resolution.pending_host_remediation(failure_code)
    if failure_code == "omnigent_server_host_version_mismatch":
        assert "recheck" in remediation
        return
    prescribes_update = remediation.startswith(
        "the newer host targets a newer Omnigent server"
    )
    assert prescribes_update is expects_server_update
    if not expects_server_update:
        assert "repair or republish" in remediation or "OMNIGENT_BUILD_DIGEST" in remediation


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key", ["OMNIGENT_SHARED_HOST_IMAGE_REF", "OMNIGENT_HOST_IMAGE_REF"]
)
@pytest.mark.parametrize("available", [True, False])
async def test_shared_image_resolution_honors_explicit_coordinate(
    monkeypatch, key, available
):
    from unittest.mock import AsyncMock

    from moonmind.omnigent.bootstrap import store

    previous = "registry.example/old-host@sha256:" + "7" * 64
    selected = "registry.example/operator-host@sha256:" + "8" * 64
    monkeypatch.setattr(
        store, "load_resolved_state", lambda: _state(sharedHostImageRef=previous)
    )
    pulls = []

    async def pull(image, tag):
        pulls.append((image, tag))
        return selected if available else None

    monkeypatch.setattr(image_resolution, "_resolve_via_docker_pull", pull)
    monkeypatch.setattr(
        image_resolution, "_resolve_via_docker_inspect", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(image_resolution, "_run", AsyncMock(return_value=(1, "", "")))
    monkeypatch.setattr(
        image_resolution, "_image_build_identity", AsyncMock(return_value=BUILD_DIGEST)
    )
    monkeypatch.setattr(
        image_resolution, "_image_omnigent_version", AsyncMock(return_value="1.0.0")
    )
    monkeypatch.setattr(
        image_resolution,
        "_image_opencode_bootstrap_ready",
        AsyncMock(return_value=True),
    )
    state = await image_resolution.resolve_omnigent_images(
        {
            "OMNIGENT_IMAGE_REF": SERVER_REF,
            "OMNIGENT_SHARED_HOST_IMAGE": "registry.example/default-host",
            "OMNIGENT_SHARED_HOST_IMAGE_TAG": "latest",
            key: "registry.example/operator-host:chosen",
        }
    )
    assert pulls == [("registry.example/operator-host", "chosen")]
    assert state.shared_host_image_ref == (selected if available else None)


@pytest.mark.asyncio
async def test_image_cache_fallback_does_not_substitute_another_tag(monkeypatch):
    from unittest.mock import AsyncMock

    wrong = "registry.example/host:other@sha256:" + "9" * 64
    monkeypatch.setattr(
        image_resolution, "_resolve_via_docker_pull", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        image_resolution, "_resolve_via_docker_inspect", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        image_resolution, "_run", AsyncMock(return_value=(0, wrong + " image-id", ""))
    )
    ref, _ = await image_resolution._resolve_image(
        "IMAGE", "TAG", "REF", {"IMAGE": "registry.example/host", "TAG": "chosen"}
    )
    assert ref is None


@pytest.mark.asyncio
async def test_unresolved_shared_host_does_not_block_other_images(monkeypatch):
    from unittest.mock import AsyncMock, Mock

    from moonmind.omnigent.bootstrap import store

    state = _state(
        serverImageRef=SERVER_REF, opencodeHostImageRef=None, sharedHostImageRef=None
    )
    monkeypatch.setattr(image_resolution, "operator_image_configuration", lambda: {})
    monkeypatch.setattr(
        image_resolution, "resolve_omnigent_images", AsyncMock(return_value=state)
    )
    save = Mock()
    monkeypatch.setattr(store, "save_resolved_state", save)
    monkeypatch.setenv("OMNIGENT_IMAGE_REF", "previous")
    assert await image_resolution.publish_resolved_omnigent_images() is state
    save.assert_called_once_with(state)
    import os

    assert os.environ["OMNIGENT_IMAGE_REF"] == SERVER_REF


@pytest.mark.asyncio
async def test_failed_shared_resolution_does_not_reexport_stale_selection(monkeypatch):
    from unittest.mock import AsyncMock

    from moonmind.omnigent.bootstrap import store

    chosen = "registry.example/selected:chosen"
    monkeypatch.setattr(
        image_resolution,
        "operator_image_configuration",
        lambda: {"OMNIGENT_SHARED_HOST_IMAGE_REF": chosen},
    )
    monkeypatch.setattr(
        image_resolution,
        "resolve_omnigent_images",
        AsyncMock(return_value=_state(sharedHostImageRef=None)),
    )
    monkeypatch.setattr(store, "save_resolved_state", lambda state: None)
    monkeypatch.setenv("OMNIGENT_SHARED_HOST_IMAGE_REF", HOST_REF)
    await image_resolution.publish_resolved_omnigent_images()
    import os

    assert os.environ["OMNIGENT_SHARED_HOST_IMAGE_REF"] == chosen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "configuration",
    [
        {"OMNIGENT_HOST_IMAGE_REF": NEWER_HOST},
        {"OMNIGENT_HOST_IMAGE_REF": "registry.example/host:chosen"},
        {"OMNIGENT_SHARED_HOST_IMAGE_REF": "registry.example/host:chosen"},
    ],
)
async def test_explicit_shared_choice_does_not_follow_opencode_fallback(
    monkeypatch, configuration
):
    _install_paired_runtime_fakes(
        monkeypatch,
        server_build=RUNNING_SERVER_BUILD,
        server_version="0.12.0",
        fresh_host=NEWER_HOST,
        shared_host=NEWER_HOST,
        previous=_admitted_previous(),
        bootstrap_fail_hosts=frozenset({NEWER_HOST}),
    )
    resolved = await image_resolution.resolve_omnigent_images(configuration)
    assert resolved.opencode_host_image_ref == ADMITTED_HOST
    assert resolved.shared_host_image_ref == NEWER_HOST


@pytest.mark.asyncio
@pytest.mark.parametrize("shared_bootstrap_fails", [True, False])
async def test_distinct_shared_host_carries_its_own_opencode_verdict(
    monkeypatch, shared_bootstrap_fails
):
    """omnigent-opencode@2 launches the shared image, so it is judged too."""

    observed = _install_paired_runtime_fakes(
        monkeypatch,
        server_build=RUNNING_SERVER_BUILD,
        server_version="0.12.0",
        fresh_host=ADMITTED_HOST,
        shared_host=NEWER_HOST,
        previous=_admitted_previous(),
        bootstrap_fail_hosts=(
            frozenset({NEWER_HOST}) if shared_bootstrap_fails else frozenset()
        ),
    )
    resolved = await image_resolution.resolve_omnigent_images(
        {"OMNIGENT_SHARED_HOST_IMAGE_REF": NEWER_HOST}
    )

    assert resolved.opencode_host_image_ref == ADMITTED_HOST
    assert resolved.shared_host_image_ref == NEWER_HOST
    assert NEWER_HOST in observed["probes"]
    shared = resolved.details["sharedHostOpencodeCompatibility"]
    assert shared["hostImageRef"] == NEWER_HOST
    assert shared["serverImageRef"] == SERVER_REF
    assert shared["hostBuildDigest"] == NEWER_SERVER_BUILD
    if shared_bootstrap_fails:
        assert shared["status"] == "blocked"
        assert shared["failureCode"] == "omnigent_host_bootstrap_contract_missing"
    else:
        assert shared["status"] == "ready"
        assert shared["failureCode"] is None
    # The OpenCode image verdict is unchanged by the shared image's verdict.
    assert resolved.details["opencodeHostCompatibility"]["hostImageRef"] == (
        ADMITTED_HOST
    )
    assert resolved.details["opencodeHostCompatibility"]["status"] == "ready"


@pytest.mark.asyncio
async def test_aligned_shared_host_reuses_the_opencode_verdict(monkeypatch):
    observed = _install_paired_runtime_fakes(
        monkeypatch,
        server_build=RUNNING_SERVER_BUILD,
        server_version="0.12.0",
        fresh_host=ADMITTED_HOST,
        shared_host=ADMITTED_HOST,
        previous=_admitted_previous(),
    )
    resolved = await image_resolution.resolve_omnigent_images({})

    assert resolved.shared_host_image_ref == ADMITTED_HOST
    assert "sharedHostOpencodeCompatibility" not in resolved.details
    assert observed["probes"].count(ADMITTED_HOST) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "configuration, previous_selection, previous_ref, retained",
    [
        (
            {
                "OMNIGENT_SHARED_HOST_IMAGE": HOST_REPOSITORY,
                "OMNIGENT_SHARED_HOST_IMAGE_TAG": "latest",
            },
            None,
            ADMITTED_HOST,
            True,
        ),
        (
            {
                "OMNIGENT_SHARED_HOST_IMAGE": HOST_REPOSITORY,
                "OMNIGENT_SHARED_HOST_IMAGE_TAG": "chosen",
            },
            HOST_REPOSITORY + ":chosen",
            ADMITTED_HOST,
            True,
        ),
        (
            {"OMNIGENT_SHARED_HOST_IMAGE_REF": HOST_REPOSITORY + ":chosen"},
            HOST_REPOSITORY + ":chosen",
            ADMITTED_HOST,
            True,
        ),
        (
            {
                "OMNIGENT_SHARED_HOST_IMAGE": HOST_REPOSITORY,
                "OMNIGENT_SHARED_HOST_IMAGE_TAG": "new",
            },
            HOST_REPOSITORY + ":old",
            ADMITTED_HOST,
            False,
        ),
        (
            {
                "OMNIGENT_SHARED_HOST_IMAGE": "registry.example/new",
                "OMNIGENT_SHARED_HOST_IMAGE_TAG": "latest",
            },
            None,
            ADMITTED_HOST,
            False,
        ),
        (
            {"OMNIGENT_SHARED_HOST_IMAGE_REF": HOST_REPOSITORY + ":chosen"},
            None,
            ADMITTED_HOST,
            False,
        ),
        (
            {
                "OMNIGENT_SHARED_HOST_IMAGE": HOST_REPOSITORY,
                "OMNIGENT_SHARED_HOST_IMAGE_TAG": "latest",
            },
            None,
            HOST_REPOSITORY + ":old@sha256:" + "a" * 64,
            False,
        ),
    ],
)
async def test_shared_resolution_failure_retains_only_the_installed_selection(
    monkeypatch, configuration, previous_selection, previous_ref, retained
):
    from unittest.mock import AsyncMock
    from moonmind.omnigent.bootstrap import store

    previous = _state(
        sharedHostImageRef=previous_ref,
        details={"sharedHostImageSelection": previous_selection},
    )
    monkeypatch.setattr(store, "load_resolved_state", lambda: previous)
    monkeypatch.setattr(
        image_resolution, "_resolve_via_docker_pull", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        image_resolution, "_resolve_via_docker_inspect", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(image_resolution, "_run", AsyncMock(return_value=(1, "", "")))
    monkeypatch.setattr(
        image_resolution, "_image_build_identity", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        image_resolution, "_image_omnigent_version", AsyncMock(return_value=None)
    )
    result = await image_resolution.resolve_omnigent_images(configuration)
    assert result.shared_host_image_ref == (previous_ref if retained else None)
    monkeypatch.setattr(store, "load_resolved_state", lambda: result)
    repeated = await image_resolution.resolve_omnigent_images(configuration)
    assert repeated.shared_host_image_ref == (previous_ref if retained else None)
    if retained:
        monkeypatch.setattr(
            image_resolution,
            "_resolve_via_docker_pull",
            AsyncMock(return_value=NEWER_HOST),
        )
        refreshed = await image_resolution.resolve_omnigent_images(configuration)
        assert refreshed.shared_host_image_ref == NEWER_HOST


@pytest.mark.asyncio
async def test_shared_selection_survives_immutable_record_refresh(monkeypatch):
    from unittest.mock import AsyncMock
    from moonmind.omnigent.bootstrap import store

    selection = HOST_REPOSITORY + ":chosen"
    previous = _state(
        sharedHostImageRef=ADMITTED_HOST,
        details={"sharedHostImageSelection": selection},
    )
    monkeypatch.setattr(store, "load_resolved_state", lambda: previous)
    monkeypatch.setattr(image_resolution, "_run", AsyncMock(return_value=(1, "", "")))
    monkeypatch.setattr(
        image_resolution, "_image_build_identity", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        image_resolution, "_image_omnigent_version", AsyncMock(return_value=None)
    )
    refreshed = await image_resolution.resolve_omnigent_images(
        {"OMNIGENT_SHARED_HOST_IMAGE_REF": ADMITTED_HOST}
    )
    assert refreshed.shared_host_image_ref == ADMITTED_HOST
    assert refreshed.details["sharedHostImageSelection"] == selection
    monkeypatch.setattr(store, "load_resolved_state", lambda: refreshed)
    monkeypatch.setattr(
        image_resolution, "_resolve_via_docker_pull", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        image_resolution, "_resolve_via_docker_inspect", AsyncMock(return_value=None)
    )
    retried = await image_resolution.resolve_omnigent_images(
        {"OMNIGENT_SHARED_HOST_IMAGE_REF": selection}
    )
    assert retried.shared_host_image_ref == ADMITTED_HOST


@pytest.mark.asyncio
async def test_unconfigured_shared_retention_does_not_invent_selection(monkeypatch):
    from unittest.mock import AsyncMock
    from moonmind.omnigent.bootstrap import store

    previous = _state(sharedHostImageRef=HOST_REPOSITORY + ":old@sha256:" + "a" * 64)
    monkeypatch.setattr(store, "load_resolved_state", lambda: previous)
    monkeypatch.setattr(image_resolution, "_run", AsyncMock(return_value=(1, "", "")))
    monkeypatch.setattr(
        image_resolution, "_image_build_identity", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        image_resolution, "_image_omnigent_version", AsyncMock(return_value=None)
    )
    result = await image_resolution.resolve_omnigent_images({})
    assert result.shared_host_image_ref == previous.shared_host_image_ref
    assert result.details["sharedHostImageSelection"] is None
    monkeypatch.setattr(store, "load_resolved_state", lambda: result)
    monkeypatch.setattr(
        image_resolution, "_resolve_via_docker_pull", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        image_resolution, "_resolve_via_docker_inspect", AsyncMock(return_value=None)
    )
    retried = await image_resolution.resolve_omnigent_images(
        {
            "OMNIGENT_SHARED_HOST_IMAGE": HOST_REPOSITORY,
            "OMNIGENT_SHARED_HOST_IMAGE_TAG": "latest",
        }
    )
    assert retried.shared_host_image_ref is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "configuration",
    [
        {"OMNIGENT_SHARED_HOST_IMAGE_REF": "registry.example/host:"},
        {"OMNIGENT_SHARED_HOST_IMAGE": "registry.example/host/"},
        {
            "OMNIGENT_SHARED_HOST_IMAGE": "registry.example/host",
            "OMNIGENT_SHARED_HOST_IMAGE_TAG": "chosen/",
        },
    ],
)
async def test_malformed_shared_selection_never_pulls_a_substituted_image(
    monkeypatch, configuration
):
    from unittest.mock import AsyncMock
    from moonmind.omnigent.bootstrap import store

    monkeypatch.setattr(store, "load_resolved_state", lambda: None)
    pull = AsyncMock(return_value=None)
    monkeypatch.setattr(image_resolution, "_resolve_via_docker_pull", pull)
    result = await image_resolution.resolve_omnigent_images(configuration)
    assert result.shared_host_image_ref is None
    pull.assert_not_awaited()


# --- Reconciliation passes over unchanged inputs ----------------------------
#
# The API reconciler resolves images 5 s after startup and every 120 s after
# that. Live server observation, tag refresh and the admission ladder run on
# every pass; the probe containers run only when their exact inputs are new,
# changed, expired or previously failed.

SERVER_REPOSITORY = "ghcr.io/omnigent-ai/omnigent-server"
SERVER_A = SERVER_REPOSITORY + "@sha256:" + "1" * 64
SERVER_B = SERVER_REPOSITORY + "@sha256:" + "4" * 64
HOST_A = HOST_REPOSITORY + "@sha256:" + "c" * 64
HOST_B = HOST_REPOSITORY + "@sha256:" + "d" * 64
_PASS_BUILDS = {
    SERVER_A: RUNNING_SERVER_BUILD,
    SERVER_B: NEWER_SERVER_BUILD,
    HOST_A: RUNNING_SERVER_BUILD,
    HOST_B: NEWER_SERVER_BUILD,
}
_COMPOSE_DEFAULTS = {
    "OMNIGENT_IMAGE_REF": "",
    "OMNIGENT_IMAGE": SERVER_REPOSITORY,
    "OMNIGENT_IMAGE_TAG": "latest",
    "OMNIGENT_OPENCODE_HOST_IMAGE_REF": "",
    "OMNIGENT_OPENCODE_HOST_IMAGE": HOST_REPOSITORY,
    "OMNIGENT_OPENCODE_HOST_IMAGE_TAG": "latest",
    "OMNIGENT_PI_HOST_IMAGE_REF": "",
    "OMNIGENT_SHARED_HOST_IMAGE_REF": "",
    "OMNIGENT_SHARED_HOST_IMAGE": HOST_REPOSITORY,
    "OMNIGENT_SHARED_HOST_IMAGE_TAG": "latest",
}


class _FakeDockerHost:
    """One Docker daemon and registry serving the default Compose coordinates."""

    def __init__(self) -> None:
        self.registry = {
            SERVER_REPOSITORY + ":latest": SERVER_A,
            HOST_REPOSITORY + ":latest": HOST_A,
        }
        self.local_tags: dict[str, str] = {}
        self.running_server: str | None = SERVER_A
        self.platform = "linux/amd64"
        self.failing_bootstrap: set[str] = set()
        self.calls: list[list[str]] = []

    @staticmethod
    def _image_id(ref: str) -> str:
        import hashlib

        return "sha256:" + hashlib.sha256(ref.encode()).hexdigest()

    def _local_ref(self, target: str) -> str | None:
        if target in _PASS_BUILDS:
            return target
        if self.running_server and target == self._image_id(self.running_server):
            return self.running_server
        return self.local_tags.get(target)

    async def run(self, cmd, timeout=30):
        import json

        del timeout
        self.calls.append(list(cmd))
        if cmd[0] == "sh":
            assert cmd[1].endswith("verify-warm-plugin-cache.sh")
            if cmd[2] in self.failing_bootstrap:
                return 1, "", "opencode plugin did not become active"
            return 0, "plugin became active offline", ""
        if cmd[:2] == ["docker", "ps"]:
            return 0, "omnigent-1\n" if self.running_server else "", ""
        if cmd[:2] == ["docker", "inspect"]:
            assert self.running_server and cmd[-1] == "omnigent-1"
            return 0, self._image_id(self.running_server) + "\n", ""
        if cmd[:2] == ["docker", "pull"]:
            if cmd[2] in self.registry:
                self.local_tags[cmd[2]] = self.registry[cmd[2]]
                return 0, "", ""
            return (0, "", "") if cmd[2] in _PASS_BUILDS else (1, "", "not found")
        if cmd[:3] == ["docker", "image", "inspect"]:
            ref = self._local_ref(cmd[3])
            if ref is None:
                return 1, "", "No such image"
            if cmd[-1] == "{{json .RepoDigests}}":
                return 0, json.dumps([ref]), ""
            if cmd[-1] == "{{json .Config.Labels}}":
                labels = {"moonmind.omnigent.build_digest": _PASS_BUILDS[ref]}
                return 0, json.dumps(labels), ""
            if cmd[-1] == "{{.Architecture}}":
                return 0, self.platform.split("/")[1], ""
            return 0, self.platform + "\n", ""
        if cmd[:3] == ["docker", "run", "--rm"]:
            return 0, "omnigent 0.12.0 (built for test)\n", ""
        if cmd[:2] == ["docker", "images"]:
            return 0, "", ""
        raise AssertionError(cmd)

    def take_calls(self) -> list[list[str]]:
        calls, self.calls = self.calls, []
        return calls


def _probe_containers(calls: list[list[str]]) -> list[tuple[str, str]]:
    """Short-lived containers started outside Compose, as (probe, image)."""

    probes = []
    for cmd in calls:
        if cmd[0] == "sh":
            probes.append(("bootstrap", cmd[2]))
        elif cmd[:2] == ["docker", "run"]:
            probes.append(("version", cmd[-2]))
    return probes


@pytest.fixture
def docker_host(monkeypatch, tmp_path) -> _FakeDockerHost:
    host = _FakeDockerHost()
    monkeypatch.setenv(
        "MOONMIND_OMNIGENT_RESOLVED_IMAGES_PATH", str(tmp_path / "resolved.json")
    )
    monkeypatch.setattr(image_resolution, "_run", host.run)
    return host


async def _reconcile_pass(configuration=None) -> ResolvedOmnigentDeploymentState:
    from moonmind.omnigent.bootstrap import store

    state = await image_resolution.resolve_omnigent_images(
        dict(_COMPOSE_DEFAULTS, **(configuration or {}))
    )
    store.save_resolved_state(state)
    return state


def _assert_ready(state, server=SERVER_A, host=HOST_A) -> None:
    compatibility = state.details["opencodeHostCompatibility"]
    assert compatibility["status"] == "ready", compatibility
    assert state.server_image_ref == server
    assert state.opencode_host_image_ref == host
    assert state.shared_host_image_ref == host


@pytest.mark.asyncio
async def test_unchanged_idle_passes_start_no_probe_containers(docker_host):
    full_check = [
        ("version", SERVER_A),
        ("version", HOST_A),
        ("bootstrap", HOST_A),
    ]
    for index in range(4):  # startup plus three healthy idle passes
        state = await _reconcile_pass()
        calls = docker_host.take_calls()

        _assert_ready(state)
        assert _probe_containers(calls) == (full_check if index == 0 else [])
        # The live server is observed and the shared default host coordinate
        # is refreshed against the registry once per pass.
        assert sum(cmd[:2] == ["docker", "ps"] for cmd in calls) == 1
        assert [cmd for cmd in calls if cmd[:2] == ["docker", "pull"]] == [
            ["docker", "pull", HOST_REPOSITORY + ":latest"]
        ]


def _change_server(docker_host, _monkeypatch):
    docker_host.running_server = SERVER_B
    return {}


def _change_host(docker_host, _monkeypatch):
    docker_host.registry[HOST_REPOSITORY + ":latest"] = HOST_B
    return {}


def _change_build_pin(_docker_host, _monkeypatch):
    return {"OMNIGENT_BUILD_DIGEST": _PASS_BUILDS[HOST_A]}


def _change_platform(docker_host, _monkeypatch):
    docker_host.platform = "linux/arm64"
    return {}


def _change_probe(_docker_host, monkeypatch):
    monkeypatch.setattr(
        image_resolution, "_bootstrap_probe_identity", lambda: "changed-probe"
    )
    return {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change, expected_server, expected_host, rechecked",
    [
        (
            _change_server,
            SERVER_B,
            HOST_A,
            [("version", SERVER_B), ("version", HOST_A), ("bootstrap", HOST_A)],
        ),
        (_change_host, SERVER_A, HOST_B, [("version", HOST_B), ("bootstrap", HOST_B)]),
        (
            _change_build_pin,
            SERVER_A,
            HOST_A,
            [("version", HOST_A), ("bootstrap", HOST_A)],
        ),
        (
            _change_platform,
            SERVER_A,
            HOST_A,
            [("version", SERVER_A), ("version", HOST_A), ("bootstrap", HOST_A)],
        ),
        (_change_probe, SERVER_A, HOST_A, [("version", HOST_A), ("bootstrap", HOST_A)]),
    ],
    ids=["server", "host", "build-pin", "platform", "probe-version"],
)
async def test_changed_inputs_rerun_the_full_check(
    docker_host, monkeypatch, change, expected_server, expected_host, rechecked
):
    await _reconcile_pass()
    await _reconcile_pass()
    docker_host.take_calls()

    configuration = change(docker_host, monkeypatch)
    changed = await _reconcile_pass(configuration)
    _assert_ready(changed, expected_server, expected_host)
    assert _probe_containers(docker_host.take_calls()) == rechecked

    # The new success is reused while its inputs stay unchanged.
    _assert_ready(await _reconcile_pass(configuration), expected_server, expected_host)
    assert _probe_containers(docker_host.take_calls()) == []


@pytest.mark.asyncio
async def test_missing_live_server_evidence_never_admits_on_a_cached_success(
    docker_host,
):
    _assert_ready(await _reconcile_pass())

    docker_host.running_server = None
    unavailable = await _reconcile_pass()
    compatibility = unavailable.details["opencodeHostCompatibility"]
    assert unavailable.server_image_ref is None
    assert compatibility["status"] == "blocked"
    assert compatibility["failureCode"] == "omnigent_server_build_unavailable"
    # The admitted host is retained, not replaced or newly admitted.
    assert unavailable.opencode_host_image_ref == HOST_A

    docker_host.running_server = SERVER_A
    docker_host.take_calls()
    _assert_ready(await _reconcile_pass())
    assert _probe_containers(docker_host.take_calls()) == []


@pytest.mark.asyncio
async def test_mismatched_build_pin_never_admits_on_a_cached_success(docker_host):
    _assert_ready(await _reconcile_pass())

    mismatched = await _reconcile_pass({"OMNIGENT_BUILD_DIGEST": "sha256:" + "7" * 64})

    compatibility = mismatched.details["opencodeHostCompatibility"]
    assert compatibility["status"] == "blocked"
    assert compatibility["failureCode"] == "omnigent_operator_host_build_mismatch"


@pytest.mark.asyncio
async def test_failed_probe_is_rechecked_until_recovery(docker_host):
    docker_host.failing_bootstrap.add(HOST_A)
    for _ in range(2):
        failed = await _reconcile_pass()
        compatibility = failed.details["opencodeHostCompatibility"]
        assert compatibility["failureCode"] == (
            "omnigent_host_bootstrap_contract_missing"
        )
        # A failure is never reused: every pass probes the host again.
        assert ("bootstrap", HOST_A) in _probe_containers(docker_host.take_calls())

    docker_host.failing_bootstrap.clear()
    _assert_ready(await _reconcile_pass())
    assert ("bootstrap", HOST_A) in _probe_containers(docker_host.take_calls())
    _assert_ready(await _reconcile_pass())
    assert _probe_containers(docker_host.take_calls()) == []


@pytest.mark.asyncio
async def test_reused_checks_expire_after_the_freshness_window(
    docker_host, monkeypatch
):
    now = [1000.0]
    monkeypatch.setattr(image_resolution, "_monotonic", lambda: now[0])
    window = image_resolution._CHECK_REUSE_SECONDS

    await _reconcile_pass()
    docker_host.take_calls()

    now[0] += window - 1
    _assert_ready(await _reconcile_pass())
    assert _probe_containers(docker_host.take_calls()) == []

    now[0] += 2
    _assert_ready(await _reconcile_pass())
    assert _probe_containers(docker_host.take_calls()) == [
        ("version", SERVER_A),
        ("version", HOST_A),
        ("bootstrap", HOST_A),
    ]


@pytest.mark.asyncio
async def test_failed_newer_host_keeps_the_reused_admitted_host(docker_host):
    _assert_ready(await _reconcile_pass())

    docker_host.registry[HOST_REPOSITORY + ":latest"] = HOST_B
    docker_host.failing_bootstrap.add(HOST_B)
    docker_host.take_calls()
    for _ in range(2):
        state = await _reconcile_pass()

        _assert_ready(state)
        pending = state.details["opencodeHostCompatibility"]["pendingHost"]
        assert pending["imageRef"] == HOST_B
        assert pending["failureCode"] == "omnigent_host_bootstrap_contract_missing"
        # The failing candidate is probed again; the admitted pair is reused.
        assert _probe_containers(docker_host.take_calls()) == [
            ("version", HOST_B),
            ("bootstrap", HOST_B),
        ]
