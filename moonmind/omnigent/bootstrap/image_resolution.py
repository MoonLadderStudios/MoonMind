"""Automatic immutable image resolution for Omnigent deployment."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from moonmind.omnigent.bootstrap.models import ResolvedOmnigentDeploymentState
from moonmind.omnigent.compatibility import versions_compatible

_DIGEST_RE = re.compile(r"^.+@sha256:[0-9a-f]{64}$")
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_OMNIGENT_VERSION_RE = re.compile(r"\bomnigent\s+([0-9]+\.[0-9]+\.[0-9]+)\b")
_PLATFORM_FORMAT = "{{.Os}}/{{.Architecture}}{{with .Variant}}/{{.}}{{end}}"
_PLATFORM_RE = re.compile(r"^[a-z0-9_]+/[a-z0-9_]+(?:/[a-z0-9_]+)?$")
_VERSION_PROBE = ("/opt/venv/bin/omnigent", "--version")
_BOOTSTRAP_PROBE = (
    Path(__file__).resolve().parents[3]
    / "services/omnigent/moonmind-host/verify-warm-plugin-cache.sh"
)
logger = logging.getLogger(__name__)

# The API reconciler resolves images on every pass, even when nothing changed. A
# successful probe-container check is reused only for the same immutable image,
# the platform Docker reports for it and the same probe, and only within this
# window; a failure is never recorded. Live server observation, tag refresh,
# build labels and the admission ladder still run on every pass.
_CHECK_REUSE_SECONDS = 60 * 60
_successful_checks: dict[tuple[str, ...], tuple[float, str]] = {}


def _monotonic() -> float:
    return time.monotonic()


def _reused_check(key: tuple[str, ...] | None) -> str | None:
    entry = _successful_checks.get(key) if key else None
    if entry is None or _monotonic() - entry[0] >= _CHECK_REUSE_SECONDS:
        return None
    return entry[1]


def _record_check(key: tuple[str, ...] | None, result: str) -> None:
    if not key:
        return
    now = _monotonic()
    for expired in [
        stored
        for stored, (recorded_at, _) in _successful_checks.items()
        if now - recorded_at >= _CHECK_REUSE_SECONDS
    ]:
        _successful_checks.pop(expired, None)
    _successful_checks[key] = (now, result)


def reset_image_check_reuse() -> None:
    """Forget reused probe results (tests only)."""

    _successful_checks.clear()


async def _run(cmd: list[str], timeout: int = 30) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        return 124, "", "timeout"
    return (
        proc.returncode or 0,
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


def _is_digest_pinned(ref: str) -> bool:
    return bool(_DIGEST_RE.fullmatch(ref.strip()))


def _extract_digest(ref: str) -> str | None:
    if "@sha256:" in ref:
        digest = ref.rsplit("@sha256:", 1)[-1]
        if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest.lower()):
            return "sha256:" + digest.lower()
    return None


def _is_operator_pin(value: object) -> bool:
    """Return whether ``value`` is an explicit, non-placeholder digest pin."""

    pinned = str(value or "").strip()
    return bool(
        pinned
        and _is_digest_pinned(pinned)
        and not pinned.endswith("0" * 64)
        and not pinned.endswith("c" * 64)
    )


def _image_repository(image: str) -> str:
    """Return the repository portion of an image tag or digest reference."""

    candidate = image.strip().split("@", 1)[0]
    slash = candidate.rfind("/")
    colon = candidate.rfind(":")
    return candidate[:colon] if colon > slash else candidate


async def _resolve_via_docker_inspect(
    image: str, *, inspect_ref: str | None = None
) -> str | None:
    # Try docker image inspect to get RepoDigests
    code, out, _ = await _run(
        [
            "docker",
            "image",
            "inspect",
            inspect_ref or image,
            "--format",
            "{{json .RepoDigests}}",
        ]
    )
    if code != 0:
        return None
    try:
        digests = json.loads(out.strip())
        if isinstance(digests, list) and digests:
            repository = _image_repository(image)
            for d in digests:
                candidate = str(d)
                if (
                    _is_digest_pinned(candidate)
                    and _image_repository(candidate) == repository
                ):
                    return candidate
    except json.JSONDecodeError:
        # Best-effort: docker inspect output was not JSON; treat as unresolved
        pass
    return None


async def running_server_container_id(env: Mapping[str, str]) -> str | None:
    """Return this deployment's one running server container, if it has one."""

    project_name = (
        str(env.get("MOONMIND_DEPLOYMENT_PROJECT_NAME") or "moonmind").strip()
        or "moonmind"
    )
    code, out, _ = await _run(
        [
            "docker",
            "ps",
            "--filter",
            f"label=com.docker.compose.project={project_name}",
            "--filter",
            "label=com.docker.compose.service=omnigent",
            "--format",
            "{{.ID}}",
        ]
    )
    container_ids = [line.strip() for line in out.splitlines() if line.strip()]
    if code != 0 or len(container_ids) != 1:
        return None
    return container_ids[0]


async def _resolve_running_server_image(
    image: str, env: Mapping[str, str]
) -> str | None:
    """Resolve the immutable image used by this deployment's live server."""

    container_id = await running_server_container_id(env)
    if container_id is None:
        return None
    code, out, _ = await _run(
        ["docker", "inspect", "--format", "{{.Image}}", container_id]
    )
    image_id = out.strip()
    if code != 0 or not _SHA256_RE.fullmatch(image_id):
        return None
    return await _resolve_via_docker_inspect(image, inspect_ref=image_id)


async def resolve_live_server_image_ref(image: str) -> str | None:
    """Resolve the immutable image used by this deployment's live server."""

    return await _resolve_running_server_image(image, dict(os.environ))


async def _resolve_via_docker_pull(image: str, tag: str) -> str | None:
    # Try docker pull
    ref = f"{image}:{tag}"
    code, out, err = await _run(["docker", "pull", ref], timeout=120)
    if code != 0:
        # Try without explicit tag if image already includes tag?
        return None
    # After pull, inspect
    return await _resolve_via_docker_inspect(ref)


def _image_coordinate(
    image_env: str, tag_env: str, ref_env: str, source: Mapping[str, str]
) -> str | None:
    """Return the configured choice: an operator pin, else ``image:tag``."""

    pinned = str(source.get(ref_env) or "").strip()
    if _is_operator_pin(pinned):
        return pinned
    image = str(source.get(image_env) or "").strip()
    if not image:
        return None
    return f"{image}:{str(source.get(tag_env) or '').strip() or 'latest'}"


async def _resolve_image(
    image_env: str,
    tag_env: str,
    ref_env: str,
    env: Mapping[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """Resolve one image to a digest-pinned ref and its image digest."""
    source = os.environ if env is None else env
    candidate = _image_coordinate(image_env, tag_env, ref_env, source)
    if candidate is None:
        return None, None
    if _is_operator_pin(candidate):
        return candidate, _extract_digest(candidate)
    # Mutable coordinates are refreshable deployment input, not launch
    # authority. Ask the registry first on every reconciliation pass so a
    # newly published default host replaces a cached stale tag. If the registry
    # is temporarily unavailable, the last locally resolved image remains a
    # bounded degraded fallback.
    image, _, tag = candidate.rpartition(":")
    pulled = await _resolve_via_docker_pull(image, tag)
    if pulled and _is_digest_pinned(pulled):
        return pulled, _extract_digest(pulled)
    resolved = await _resolve_via_docker_inspect(candidate)
    if resolved and _is_digest_pinned(resolved):
        return resolved, _extract_digest(resolved)
    # Fallback: try docker images --digests
    code, out, _ = await _run(
        [
            "docker",
            "images",
            "--digests",
            "--format",
            "{{.Repository}}:{{.Tag}}@{{.Digest}} {{.ID}}",
        ]
    )
    if code == 0:
        for line in out.splitlines():
            part = line.strip().split()[0] if line.strip() else ""
            if part.partition("@")[0] == candidate and _is_digest_pinned(part):
                return part, _extract_digest(part)
    return None, None


async def _image_build_identity(image_ref: str) -> str | None:
    """Read the portable Omnigent build identity embedded in a host image.

    A repository manifest digest identifies the container image, not the
    Omnigent build shared by the server and host. Harness-specific host images
    publish that separate identity in a required OCI label. Pull an explicitly
    pinned image once when necessary so operator pins and mutable-tag defaults
    exercise the same inspection path.
    """

    async def inspect() -> str | None:
        code, out, _ = await _run(
            [
                "docker",
                "image",
                "inspect",
                image_ref,
                "--format",
                "{{json .Config.Labels}}",
            ]
        )
        if code != 0:
            return None
        try:
            labels = json.loads(out.strip())
        except json.JSONDecodeError:
            return None
        if not isinstance(labels, Mapping):
            return None
        candidate = str(labels.get("moonmind.omnigent.build_digest") or "").strip()
        return candidate if _SHA256_RE.fullmatch(candidate) else None

    observed = await inspect()
    if observed:
        return observed
    code, _, _ = await _run(["docker", "pull", image_ref], timeout=120)
    if code != 0:
        return None
    return await inspect()


async def _image_omnigent_version(image_ref: str) -> str | None:
    """Read the executable Omnigent version from one immutable image.

    The portable build label is release authority, but it is still metadata.
    Probing the binary at this trusted image-resolution boundary prevents a
    stale or incorrectly labelled runtime pack from becoming launch authority
    and defers the more expensive exact-host check to defense in depth.
    """

    entrypoint, *arguments = _VERSION_PROBE
    code, stdout, _ = await _run(
        ["docker", "run", "--rm", "--entrypoint", entrypoint, image_ref, *arguments],
        timeout=90,
    )
    if code != 0:
        return None
    match = _OMNIGENT_VERSION_RE.search(stdout.strip())
    return (
        match.group(1)
        if match is not None and versions_compatible(match.group(1), stdout.strip())
        else None
    )


async def _image_platform(image_ref: str) -> str | None:
    """Return the platform Docker runs for one local image, without a container."""

    code, out, _ = await _run(
        ["docker", "image", "inspect", image_ref, "--format", _PLATFORM_FORMAT]
    )
    platform = out.strip().lower()
    return platform if code == 0 and _PLATFORM_RE.fullmatch(platform) else None


def _bootstrap_probe_identity() -> str | None:
    """Identify the bootstrap probe script so an edited probe is rerun."""

    try:
        return "sha256:" + hashlib.sha256(_BOOTSTRAP_PROBE.read_bytes()).hexdigest()
    except OSError:
        return None


async def _checked_omnigent_version(image_ref: str) -> str | None:
    """Probe one image's Omnigent version, reusing a fresh success for it."""

    key = None
    if _is_digest_pinned(image_ref):
        platform = await _image_platform(image_ref)
        if platform:
            key = ("omnigent-version", image_ref, platform, " ".join(_VERSION_PROBE))
    version = _reused_check(key)
    if version is None:
        version = await _image_omnigent_version(image_ref)
        if version:
            _record_check(key, version)
    return version


@dataclass(frozen=True)
class _OpenCodeHostVerdict:
    """Compatibility verdict for one OpenCode host image candidate."""

    image_ref: str
    failure_code: str | None
    build_digest: str | None
    version: str | None

    def pending_payload(self) -> dict[str, str | None]:
        return {
            "imageRef": self.image_ref,
            "buildDigest": self.build_digest,
            "version": self.version,
            "failureCode": self.failure_code,
        }


async def _evaluate_opencode_host(
    image_ref: str,
    *,
    server_ref: str | None,
    server_image_digest: str | None,
    server_version: str | None,
    configured_build_digest: str,
) -> _OpenCodeHostVerdict:
    """Judge one host image against the running server's build identity.

    Version probes establish that both binaries report parseable releases;
    differing release numbers alone do not reject a candidate. The selected
    immutable host must pass the functional bootstrap probe, and an explicit
    operator build pin remains authoritative. Digests retain provenance.

    The probes are reused only for a pair this pass's evidence still admits:
    live server, host build label and operator pin are checked first, and the
    reuse key covers both digests, the pin, the host platform and the probes.
    """

    build_digest = await _image_build_identity(image_ref)
    reuse_key = None
    if (
        server_ref
        and server_image_digest
        and server_version is not None
        and build_digest
        and configured_build_digest in ("", build_digest)
        and _is_digest_pinned(image_ref)
    ):
        platform = await _image_platform(image_ref)
        probe = _bootstrap_probe_identity()
        if platform and probe:
            reuse_key = (
                "opencode-host",
                image_ref,
                platform,
                " ".join(_VERSION_PROBE),
                probe,
                server_ref,
                configured_build_digest,
            )
    reused_version = _reused_check(reuse_key)
    if reused_version is not None:
        return _OpenCodeHostVerdict(image_ref, None, build_digest, reused_version)
    version = await _image_omnigent_version(image_ref)
    failure: str | None
    if not server_ref or not server_image_digest:
        failure = "omnigent_server_build_unavailable"
    elif not build_digest:
        failure = "omnigent_host_build_identity_unavailable"
    elif configured_build_digest and configured_build_digest != build_digest:
        failure = "omnigent_operator_host_build_mismatch"
    elif server_version is None or version is None:
        failure = "omnigent_server_host_version_probe_failed"
    elif not await _image_opencode_bootstrap_ready(image_ref):
        failure = "omnigent_host_bootstrap_contract_missing"
    else:
        failure = None
    if failure is None and version:
        _record_check(reuse_key, version)
    return _OpenCodeHostVerdict(image_ref, failure, build_digest, version)


_SERVER_DRIFT_FAILURES = frozenset(
    {
        "omnigent_server_host_build_mismatch",
    }
)
_HOST_QUALIFICATION_FAILURES = frozenset(
    {
        "omnigent_host_build_identity_unavailable",
        "omnigent_server_host_version_probe_failed",
        "omnigent_host_bootstrap_contract_missing",
    }
)


def pending_host_remediation(failure_code: object) -> str:
    """Name the operator action that lets a pending host become admissible.

    Only a server/host drift is cured by moving the Omnigent server. A host
    that failed its own qualification, or that contradicts an operator build
    pin, must be repaired or republished; updating the server would only move
    the deployment onto an unusable pair.
    """

    code = str(failure_code or "").strip()
    if code == "omnigent_server_host_version_mismatch":
        # Historical state from the former version-equality gate. The current
        # resolver must rejudge the image by its bootstrap result, not instruct
        # the operator to move the server based on version numbers alone.
        return "recheck host qualification with the current MoonMind release"
    if code in _SERVER_DRIFT_FAILURES:
        return (
            "the newer host targets a newer Omnigent server; update the "
            "omnigent Compose service to adopt the pair"
        )
    if code == "omnigent_operator_host_build_mismatch":
        return (
            "the newer host does not match OMNIGENT_BUILD_DIGEST; update the "
            "operator build identity or publish a host built for it (do not "
            "update the omnigent server for this)"
        )
    if code in _HOST_QUALIFICATION_FAILURES:
        return (
            "the newer host failed its own qualification; repair or republish "
            "the host image (no omnigent server update is indicated)"
        )
    return (
        "repair or republish the host image, or update the omnigent Compose "
        "service only if the host targets a newer server"
    )


async def resolve_omnigent_images(
    env: Mapping[str, str] | None = None,
) -> ResolvedOmnigentDeploymentState:
    """Resolve server and OpenCode host images to immutable digests.

    This is best-effort: if docker is unavailable or images cannot be pulled,
    returns whatever is configured via env or previously persisted state.

    ``env`` exists so callers can resolve against the deployment's own image
    configuration rather than a digest a previous pass published. Resolving
    against a self-published digest would make every configured mutable tag look
    explicitly pinned and silently disable tag refresh.
    """
    from moonmind.omnigent.bootstrap.store import load_resolved_state

    source = os.environ if env is None else env
    previous = load_resolved_state()

    # Compose defaults the OpenCode and shared host to one coordinate. Refresh
    # each distinct coordinate against the registry once per pass.
    resolved_coordinates: dict[str, tuple[str | None, str | None]] = {}

    async def resolve_once(
        image_env: str, tag_env: str, ref_env: str, values: Mapping[str, str]
    ) -> tuple[str | None, str | None]:
        coordinate = _image_coordinate(image_env, tag_env, ref_env, values)
        if coordinate is None:
            return await _resolve_image(image_env, tag_env, ref_env, values)
        if coordinate not in resolved_coordinates:
            resolved_coordinates[coordinate] = await _resolve_image(
                image_env, tag_env, ref_env, values
            )
        return resolved_coordinates[coordinate]

    # A configured digest is direct authority. For the default mutable-tag
    # path, compatibility must describe the image the Compose service is
    # actually running, not a newer image that a reconciliation pull merely
    # placed in the local cache.
    configured_server_ref = str(source.get("OMNIGENT_IMAGE_REF") or "").strip()
    configured_server_image = str(source.get("OMNIGENT_IMAGE") or "").strip()
    server_requires_live_evidence = bool(
        not configured_server_ref and configured_server_image
    )
    running_server_ref = None
    if server_requires_live_evidence:
        running_server_ref = await _resolve_running_server_image(
            configured_server_image, source
        )
    if running_server_ref:
        server_ref = running_server_ref
        server_image_digest = _extract_digest(running_server_ref)
    elif server_requires_live_evidence:
        # A registry digest or an old persisted ref cannot prove which mutable
        # tag Compose is serving. Leave server authority unavailable so the
        # compatibility gate retries instead of admitting an unverified pair.
        server_ref = None
        server_image_digest = None
    else:
        server_ref, server_image_digest = await resolve_once(
            "OMNIGENT_IMAGE", "OMNIGENT_IMAGE_TAG", "OMNIGENT_IMAGE_REF", source
        )

    # OpenCode host image. The configured coordinate is a refreshable input;
    # the running server's build identity is the admission key. Every
    # candidate is judged against that key, so a newer registry image cannot
    # displace a compatible admitted host until the server itself moves.
    host_pinned = _is_operator_pin(source.get("OMNIGENT_OPENCODE_HOST_IMAGE_REF"))
    fresh_host_ref, _ = await resolve_once(
        "OMNIGENT_OPENCODE_HOST_IMAGE",
        "OMNIGENT_OPENCODE_HOST_IMAGE_TAG",
        "OMNIGENT_OPENCODE_HOST_IMAGE_REF",
        source,
    )
    host_candidates: list[str] = [fresh_host_ref] if fresh_host_ref else []
    previous_host_ref = (
        str(previous.opencode_host_image_ref or "").strip() if previous else ""
    )
    configured_host_repository = _image_repository(
        fresh_host_ref or str(source.get("OMNIGENT_OPENCODE_HOST_IMAGE") or "").strip()
    )
    if (
        not host_pinned
        and previous_host_ref
        and previous_host_ref not in host_candidates
        and _is_digest_pinned(previous_host_ref)
        and (
            not configured_host_repository
            or _image_repository(previous_host_ref) == configured_host_repository
        )
    ):
        # The currently admitted host stays a candidate on the mutable-tag
        # path as long as it belongs to the configured repository. An explicit
        # operator pin is quarantined, never replaced.
        host_candidates.append(previous_host_ref)

    # Pi host (optional)
    pi_ref, _ = await resolve_once(
        "OMNIGENT_PI_HOST_IMAGE",
        "OMNIGENT_PI_HOST_IMAGE_TAG",
        "OMNIGENT_PI_HOST_IMAGE_REF",
        source,
    )
    # Shared neutral host image (optional until Codex/Claude Host Classes are
    # selected; resolution stays best-effort so OpenCode-only deployments do
    # not require it).
    shared_source = dict(source)
    shared_choice_keys = (
        "OMNIGENT_SHARED_HOST_IMAGE_REF",
        "OMNIGENT_HOST_IMAGE_REF",
        "OMNIGENT_SHARED_HOST_IMAGE",
        "OMNIGENT_SHARED_HOST_IMAGE_TAG",
    )
    shared_choice_configured = any(
        str(source.get(key) or "").strip() for key in shared_choice_keys
    )
    explicit_shared = (
        str(source.get("OMNIGENT_SHARED_HOST_IMAGE_REF") or "").strip()
        or str(source.get("OMNIGENT_HOST_IMAGE_REF") or "").strip()
    )
    from moonmind.omnigent.harness_platform.shared_host_image import (
        classify_effective_shared_host_image,
    )

    selected_image, supported, _ = classify_effective_shared_host_image(source)
    if not supported:
        shared_source = {}
    elif explicit_shared:
        if _is_digest_pinned(selected_image):
            shared_source["OMNIGENT_SHARED_HOST_IMAGE_REF"] = selected_image
        else:
            # REF accepts an operator coordinate as well as a digest. Resolve
            # that choice through the existing image owner, never the default
            # IMAGE/TAG that may also be present in the deployment environment.
            shared_source["OMNIGENT_SHARED_HOST_IMAGE_REF"] = ""
            shared_source["OMNIGENT_SHARED_HOST_IMAGE"] = _image_repository(
                selected_image
            )
            shared_source["OMNIGENT_SHARED_HOST_IMAGE_TAG"] = (
                selected_image.rsplit(":", 1)[1]
                if ":" in selected_image.rsplit("/", 1)[-1]
                else "latest"
            )
    shared_ref, _ = await resolve_once(
        "OMNIGENT_SHARED_HOST_IMAGE",
        "OMNIGENT_SHARED_HOST_IMAGE_TAG",
        "OMNIGENT_SHARED_HOST_IMAGE_REF",
        shared_source,
    )
    shared_selection = selected_image if shared_ref and supported else None
    # Fall back to previous if still None
    if (
        not server_requires_live_evidence
        and not server_ref
        and previous
        and previous.server_image_ref
    ):
        server_ref = previous.server_image_ref
        server_image_digest = _extract_digest(server_ref)
    if not pi_ref and previous and previous.pi_host_image_ref:
        pi_ref = previous.pi_host_image_ref
    # A transient daemon/registry outage must not erase an unchanged installed
    # selection. Record its coordinate separately from the resolved artifact so
    # a later explicit repository/tag change cannot inherit the old artifact.
    prior_selection = (
        previous.details.get("sharedHostImageSelection") if previous else None
    )
    prior_shared = previous.shared_host_image_ref if previous else None
    same_shared_selection = bool(
        supported
        and selected_image
        and prior_shared
        and _is_digest_pinned(prior_shared)
        and _image_repository(prior_shared) == _image_repository(selected_image)
        and (
            prior_selection == selected_image
            or (
                not prior_selection
                and not explicit_shared
                and selected_image == f"{_image_repository(prior_shared)}:latest"
                and prior_shared.partition("@")[0]
                in {_image_repository(prior_shared), selected_image}
            )
        )
    )
    if (
        not shared_ref
        and (not shared_choice_configured or same_shared_selection)
        and prior_shared
    ):
        shared_ref = prior_shared
        shared_selection = selected_image if same_shared_selection else prior_selection
    if prior_selection and selected_image == prior_shared == shared_ref:
        # Release records republish the resolved digest, not a new selection.
        shared_selection = prior_selection

    # Server and host build digests retain independent provenance. An explicit
    # operator build pin still requires that exact host label; default server
    # readiness is decided by observed binaries and the bootstrap contract.
    if not server_image_digest and server_ref:
        server_image_digest = _extract_digest(server_ref)
    configured_build_digest = str(source.get("OMNIGENT_BUILD_DIGEST") or "").strip()
    if configured_build_digest and not _SHA256_RE.fullmatch(configured_build_digest):
        raise ValueError("OMNIGENT_BUILD_DIGEST must be an exact sha256 identity")
    server_version = await _checked_omnigent_version(server_ref) if server_ref else None
    if host_candidates and (not server_ref or not server_image_digest):
        # Without server authority nothing can be judged. Retain the admitted
        # host as the persisted ref so this recoverable evidence gap (for
        # example a restarting Omnigent container) cannot replace it with the
        # unjudged fresh digest; the retry judges both once the server is
        # observable again.
        retained = (
            previous_host_ref
            if previous_host_ref in host_candidates
            else host_candidates[0]
        )
        host_candidates = [retained]
    verdicts: list[_OpenCodeHostVerdict] = []
    admitted: _OpenCodeHostVerdict | None = None
    for candidate in host_candidates:
        verdict = await _evaluate_opencode_host(
            candidate,
            server_ref=server_ref,
            server_image_digest=server_image_digest,
            server_version=server_version,
            configured_build_digest=configured_build_digest,
        )
        verdicts.append(verdict)
        if verdict.failure_code is None:
            admitted = verdict
            break

    pending_host: _OpenCodeHostVerdict | None = None
    if admitted is not None:
        selected: _OpenCodeHostVerdict | None = admitted
        if verdicts[0].image_ref != admitted.image_ref:
            # The registry moved ahead of the running server. Keep the
            # compatible admitted host as launch authority and surface the
            # newer image as pending until the server is updated.
            pending_host = verdicts[0]
    else:
        selected = verdicts[0] if verdicts else None
    opencode_ref = selected.image_ref if selected else None
    host_build_digest = selected.build_digest if selected else None
    host_version = selected.version if selected else None
    compatibility_failure = selected.failure_code if selected else None

    if (
        not explicit_shared
        and shared_ref
        and fresh_host_ref
        and shared_ref == fresh_host_ref
        and opencode_ref
        and opencode_ref != shared_ref
    ):
        # Keep the existing IMAGE/TAG compatibility fallback, including the
        # defaults exported by Compose. An explicit REF choice (including the
        # legacy alias or a mutable tag) must not be silently replaced.
        shared_ref = opencode_ref

    # The shared host also serves OpenCode through omnigent-opencode@2. When it
    # is not the OpenCode host judged above, judge it the same way so its own
    # verdict, never the other image's, admits or quarantines that class.
    shared_verdict: _OpenCodeHostVerdict | None = None
    if shared_ref and shared_ref != opencode_ref:
        shared_verdict = next(
            (verdict for verdict in verdicts if verdict.image_ref == shared_ref),
            None,
        )
        if shared_verdict is None:
            shared_verdict = await _evaluate_opencode_host(
                shared_ref,
                server_ref=server_ref,
                server_image_digest=server_image_digest,
                server_version=server_version,
                configured_build_digest=configured_build_digest,
            )
            verdicts.append(shared_verdict)

    # Catalog/plan authority always identifies the actual server image. The
    # optional operator host-build pin remains a separate admission constraint.
    omnigent_build_digest = server_image_digest
    build_identity_source = (
        "server-image-quarantine" if compatibility_failure else "server-image-digest"
    )

    # Persist provenance for every distinct selected image. Shared and Pi hosts
    # can be built independently of the OpenCode image and of the server.
    # An immutable digest's labels and binary cannot change, so a probe that
    # observed nothing (for example Docker unreachable while an update restarts
    # its proxy) keeps the prior observation of that same digest instead of
    # recording null provenance that blocks every Host Class admission.
    previous_provenance = (
        previous.details.get("hostImageProvenance") if previous else None
    )
    if not isinstance(previous_provenance, Mapping):
        previous_provenance = {}
    host_provenance = {}
    observed_verdicts = {verdict.image_ref: verdict for verdict in verdicts}
    for image_ref in sorted({ref for ref in (opencode_ref, pi_ref, shared_ref) if ref}):
        verdict = observed_verdicts.get(image_ref)
        observed = {
            "buildDigest": (
                verdict.build_digest
                if verdict
                else await _image_build_identity(image_ref)
            ),
            "version": (
                verdict.version
                if verdict
                else await _checked_omnigent_version(image_ref)
            ),
        }
        prior = previous_provenance.get(image_ref)
        if _is_digest_pinned(image_ref) and isinstance(prior, Mapping):
            for key, value in observed.items():
                if not value and prior.get(key):
                    observed[key] = prior[key]
        host_provenance[image_ref] = observed

    # Architecture detection
    arch = "linux/amd64"
    # Try docker inspect for architecture
    target = opencode_ref or server_ref
    if target:
        code, out, _ = await _run(
            ["docker", "image", "inspect", target, "--format", "{{.Architecture}}"]
        )
        if code == 0 and out.strip():
            reported = out.strip().lower()
            if reported in {"amd64", "arm64", "arm"}:
                arch = f"linux/{reported}"
            elif "/" in reported:
                arch = reported

    state = ResolvedOmnigentDeploymentState(
        serverImageRef=server_ref,
        opencodeHostImageRef=opencode_ref,
        piHostImageRef=pi_ref,
        sharedHostImageRef=shared_ref,
        omnigentBuildDigest=omnigent_build_digest,
        architecture=arch,
        resolvedAt=datetime.now(UTC),
        source="auto",
        details={
            "serverImageDigest": server_image_digest,
            "sharedHostImageSelection": shared_selection,
            "hostImageProvenance": host_provenance,
            "buildIdentitySource": build_identity_source,
            "opencodeHostCompatibility": {
                "status": "blocked" if compatibility_failure else "ready",
                "failureCode": compatibility_failure,
                "serverImageRef": server_ref,
                "hostImageRef": opencode_ref,
                "serverBuildDigest": server_image_digest,
                "hostBuildDigest": host_build_digest,
                "serverVersion": server_version,
                "hostVersion": host_version,
                "pendingHost": (
                    pending_host.pending_payload() if pending_host else None
                ),
            },
            **(
                {
                    "sharedHostOpencodeCompatibility": {
                        "status": (
                            "blocked" if shared_verdict.failure_code else "ready"
                        ),
                        "failureCode": shared_verdict.failure_code,
                        "serverImageRef": server_ref,
                        "hostImageRef": shared_ref,
                        "serverBuildDigest": server_image_digest,
                        "hostBuildDigest": shared_verdict.build_digest,
                        "serverVersion": server_version,
                        "hostVersion": shared_verdict.version,
                    }
                }
                if shared_verdict is not None
                else {}
            ),
        },
    )
    return state


async def _image_opencode_bootstrap_ready(image_ref: str) -> bool:
    """Execute the release bootstrap contract against the selected image.

    Labels and matching Omnigent versions cannot attest the derived image's
    contents. Reuse the portable release probe so operator-supplied images also
    prove the full plugin closure and server startup with networking disabled.
    """
    code, stdout, stderr = await _run(
        ["sh", str(_BOOTSTRAP_PROBE), image_ref, "60", "auto"],
        timeout=90,
    )
    if code != 0:
        detail = "\n".join(part.strip() for part in (stderr, stdout) if part.strip())
        logger.warning(
            "Omnigent bootstrap probe failed for %s (exit %d): %s",
            image_ref,
            code,
            detail[-2048:] or "no diagnostic output",
        )
    return code == 0


# The digests published below are written back into the process environment so
# every selector observes one authority. That export must never become an input
# to resolution or to registry acquisition: a self-published digest is
# indistinguishable from an operator pin, and treating it as one would disable
# refresh for every configured mutable tag. These are the keys publication
# writes, captured once at their operator-supplied values.
_PUBLISHED_IMAGE_KEYS = (
    "OMNIGENT_IMAGE_REF",
    "OMNIGENT_OPENCODE_HOST_IMAGE_REF",
    "OMNIGENT_PI_HOST_IMAGE_REF",
    "OMNIGENT_SHARED_HOST_IMAGE_REF",
)
_operator_image_baseline: dict[str, str] | None = None


def operator_image_configuration(
    *, env: Mapping[str, str] | None = None
) -> Mapping[str, str]:
    """Return the deployment's own image configuration, free of published digests.

    Callers that resolve or acquire images must read this instead of the live
    environment so tag refresh keeps working across passes. Callers that only
    consume an already-resolved identity should keep reading the environment.

    When the deployment release controller has installed a release, its record
    is the image configuration: Compose layers the release-owned refs over the
    operator ``.env`` (which the release already honored), and the record is
    read on every call because this process can outlive the release it
    started with.
    """

    from moonmind.omnigent.bootstrap.store import load_installed_release_image_env

    global _operator_image_baseline

    source = os.environ if env is None else env
    if _operator_image_baseline is None:
        _operator_image_baseline = {
            key: str(source.get(key) or "").strip() for key in _PUBLISHED_IMAGE_KEYS
        }
    merged = dict(source)
    for key, value in _operator_image_baseline.items():
        if value:
            merged[key] = value
        else:
            merged.pop(key, None)
    if env is None:
        merged.update(load_installed_release_image_env())
    return merged


def reset_operator_image_configuration() -> None:
    """Forget the captured baseline (tests only)."""

    global _operator_image_baseline
    _operator_image_baseline = None


async def publish_resolved_omnigent_images() -> ResolvedOmnigentDeploymentState:
    """Resolve, persist, and export the deployment's immutable image identities.

    Host Class selection, launch policy compilation, and Provider Profile
    runtime validation all read the digest-pinned refs straight from the process
    environment, and the canonical Compose path leaves
    ``OMNIGENT_OPENCODE_HOST_IMAGE_REF`` unset so the deployment can resolve its
    own digests. This is the single boundary that turns the configured
    image/tag into those exported digests, so every caller observes one
    authority instead of resolving separately.

    Resolution always reads :func:`operator_image_configuration`, never the
    digests this function exports, so a configured mutable tag stays refreshable
    on every pass.
    """

    from moonmind.omnigent.bootstrap.store import save_resolved_state

    configuration = operator_image_configuration()
    state = await resolve_omnigent_images(configuration)
    # An unresolved shared host image does not gate publication for runtimes
    # that do not use it; host admission checks the image before use.
    save_resolved_state(state)
    exported = {
        "OMNIGENT_IMAGE_REF": state.server_image_ref,
        "OMNIGENT_OPENCODE_HOST_IMAGE_REF": state.opencode_host_image_ref,
        "OMNIGENT_PI_HOST_IMAGE_REF": state.pi_host_image_ref,
        "OMNIGENT_SHARED_HOST_IMAGE_REF": state.shared_host_image_ref,
    }
    for key, value in exported.items():
        cleaned = str(value or "").strip()
        if cleaned:
            os.environ[key] = cleaned
        elif key == "OMNIGENT_SHARED_HOST_IMAGE_REF":
            # An unresolved explicit choice is not the old exported artifact.
            # Keep the operator coordinate visible (or remove a stale export
            # for IMAGE/TAG input); managed admission still requires a resolved
            # artifact and can retry without selecting a different image.
            explicit = (
                str(configuration.get(key) or "").strip()
                or str(configuration.get("OMNIGENT_HOST_IMAGE_REF") or "").strip()
            )
            if explicit:
                os.environ[key] = explicit
            elif configuration.get("OMNIGENT_SHARED_HOST_IMAGE") or configuration.get(
                "OMNIGENT_SHARED_HOST_IMAGE_TAG"
            ):
                os.environ.pop(key, None)
    return state


def resolved_server_image_ref(state: ResolvedOmnigentDeploymentState | None) -> str:
    if state and state.server_image_ref:
        return state.server_image_ref
    return os.getenv("OMNIGENT_IMAGE_REF", "").strip()


def resolved_opencode_image_ref(state: ResolvedOmnigentDeploymentState | None) -> str:
    if state and state.opencode_host_image_ref:
        return state.opencode_host_image_ref
    return os.getenv("OMNIGENT_OPENCODE_HOST_IMAGE_REF", "").strip()


def resolved_build_digest(state: ResolvedOmnigentDeploymentState | None) -> str:
    ref = resolved_server_image_ref(state)
    if ref:
        d = _extract_digest(ref)
        if d:
            return d
    return ""
