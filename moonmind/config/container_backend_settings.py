"""Normalized container-job backend settings (MoonLadderStudios/MoonMind#3254).

This is the single place that resolves the deployment-owned container-job
backend configuration: whether the backend is enabled, which backend ``kind``
is selected, the deployment-owned ``defaultBackendRef``, the Docker endpoint
(sourced from deployment configuration only, never from a caller), whether the
raw Docker CLI escape hatch is enabled, and the non-overridable resource
ceilings enforced at the final launch boundary.

Keeping this resolution in one module means public HTTP, MCP, workflow,
managed-session, and Omnigent contracts stay backend-neutral: none of them
carries an endpoint, socket path, or TLS material. Only trusted worker
construction reads these settings.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Mapping

from pydantic import ValidationError

from moonmind.config.runtime_resources import load_runtime_resources
from moonmind.schemas.container_job_models import (
    SENSITIVE_ENVIRONMENT_KEY_PATTERN,
    CacheMount,
    ContainerJobSpec,
)
from moonmind.security.container_services import (
    SERVICE_CONNECTIONS_ENV_KEY,
    ServiceConnection,
    parse_service_connections,
)
from moonmind.security.egress_policy import (
    EGRESS_POLICIES_ENV_KEY,
    ScopedEgressPolicy,
    parse_egress_policies,
)
from moonmind.security.workload_profiles import (
    WORKLOAD_PROFILES_ENV_KEY,
    WorkloadProfile,
    parse_workload_profiles,
)

#: The only backend kind this deployment supports. A second backend kind
#: (Podman, containerd, Kubernetes, endpoint pools) is explicitly out of scope.
SUPPORTED_CONTAINER_BACKEND_KINDS: Final[frozenset[str]] = frozenset({"docker-engine"})

#: Deployment default when the endpoint is not otherwise configured. Matches the
#: ``docker-proxy`` service the ``temporal-worker-agent-runtime`` container reaches.
COMPOSE_DOCKER_ENDPOINT: Final[str] = "tcp://docker-proxy:2375"

_TRUTHY: Final[frozenset[str]] = frozenset({"1", "true", "yes", "on"})
_FALSEY: Final[frozenset[str]] = frozenset({"0", "false", "no", "off", ""})

PYTHON_TEST_IMAGE_SOURCE_REF: Final[str] = "moonmind-python-tests"
PYTHON_TEST_LOCAL_IMAGE: Final[str] = "moonmind-python-tests:local"
PYTHON_TEST_RECIPE_VERSION: Final[str] = "v1"

#: Fixed memory limit of the built-in Python test job, in MiB. The deployment
#: value is projected into agent hosts under the same name, and both built-in
#: submitters put it in the request itself, so admission, the job record, and
#: the Docker container all carry the selected size. Omitted keeps 4096.
PYTHON_TEST_MEMORY_ENV_KEY: Final[str] = "MOONMIND_PYTHON_TEST_MEMORY_MIB"
PYTHON_TEST_DEFAULT_MEMORY_MIB: Final[int] = 4096

#: Deployment-declared registry image sources, as a JSON array of
#: ``{"sourceRef", "image", "pullPolicy", "registryCredentialRef"}`` objects.
IMAGE_SOURCES_ENV_KEY: Final[str] = "MOONMIND_CONTAINER_BACKEND_IMAGE_SOURCES"

#: Deployment-declared named-volume cache sources, as a JSON array of
#: ``{"cacheRef", "volumeName", "target", "readOnly", "compatibilityVersion",
#: "ownerUid", "ownerGid", "initImage"}`` objects.
CACHE_SOURCES_ENV_KEY: Final[str] = "MOONMIND_CONTAINER_BACKEND_CACHE_SOURCES"

#: The complete documented schema of each declaration. A key outside these sets
#: is a configuration error rather than an ignored field, because every omitted
#: key falls back to the permissive default.
_IMAGE_SOURCE_KEYS: Final[frozenset[str]] = frozenset(
    {"sourceRef", "image", "pullPolicy", "registryCredentialRef", "build"}
)
_CACHE_SOURCE_KEYS: Final[frozenset[str]] = frozenset(
    {"cacheRef", "volumeName", "target", "readOnly", "compatibilityVersion", "ownerUid", "ownerGid", "initImage"}
)
PYTHON_TEST_FINGERPRINT_INPUTS: Final[tuple[str, ...]] = (
    ".dockerignore",
    "api_service/Dockerfile",
    "api_service/docker/**/*",
    "pyproject.toml",
    "poetry.lock",
    "README.md",
    "LICENSE",
    "NOTICE",
)


class ContainerBackendConfigError(RuntimeError):
    """Raised when the container-job backend configuration is invalid."""


class ContainerBackendReadinessError(RuntimeError):
    """Raised when a configured backend endpoint is missing or unreachable."""


def _coerce_bool(value: object, *, default: bool, field_name: str) -> bool:
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in _TRUTHY:
        return True
    if text in _FALSEY:
        return default if text == "" else False
    raise ContainerBackendConfigError(
        f"{field_name} must be a truthy/falsey boolean flag"
    )


def _coerce_int(value: object, *, default: int, minimum: int, field_name: str) -> int:
    if value is None or str(value).strip() == "":
        return default
    try:
        parsed = int(str(value).strip())
    except ValueError as exc:
        raise ContainerBackendConfigError(f"{field_name} must be an integer") from exc
    if parsed < minimum:
        raise ContainerBackendConfigError(f"{field_name} must be >= {minimum}")
    return parsed


def _coerce_optional_int(value: object, *, minimum: int, field_name: str) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    return _coerce_int(value, default=minimum, minimum=minimum, field_name=field_name)


def configured_python_test_memory_mib(
    env: Mapping[str, str] | None = None,
) -> int | None:
    """Return the deployment's explicit built-in Python test memory, if set.

    ``None`` means the operator chose nothing, so hosts receive nothing and the
    submitters keep their 4096 MiB default. A malformed value is a
    configuration error rather than a silent fallback.
    """

    source = os.environ if env is None else env
    return _coerce_optional_int(
        source.get(PYTHON_TEST_MEMORY_ENV_KEY),
        minimum=16,
        field_name=PYTHON_TEST_MEMORY_ENV_KEY,
    )


@dataclass(frozen=True)
class RegistryImageSource:
    """Deployment-owned registry image selected through an opaque source name."""

    source_ref: str
    image: str
    pull_policy: str = "if-missing"
    registry_credential_ref: str | None = None


@dataclass(frozen=True)
class LocalImageRecipe:
    """Deployment-owned local build recipe; none of its fields are caller input."""

    source_ref: str
    image: str
    context_root: Path
    dockerfile: str
    target: str
    build_args: tuple[tuple[str, str], ...]
    fingerprint_inputs: tuple[str, ...]
    recipe_version: str
    max_age_seconds: int | None
    validation_command: tuple[str, ...]
    validation_network_mode: str = "none"


ImageSource = RegistryImageSource | LocalImageRecipe


@dataclass(frozen=True)
class CacheSource:
    """Deployment-owned named-volume mount selected through an opaque ref."""

    cache_ref: str
    volume_name: str
    target: str
    read_only: bool = False
    compatibility_version: str | None = None
    owner_uid: int = 0
    owner_gid: int = 0
    init_image: str | None = None


@dataclass(frozen=True)
class ContainerBackendSettings:
    """Resolved, deployment-owned container-job backend configuration.

    The ceilings here are non-overridable: a caller-supplied launch spec that
    requests more than a ceiling is rejected at the final launch boundary rather
    than silently clamped, so billing-relevant resource values never drift.
    """

    enabled: bool
    kind: str
    default_backend_ref: str
    endpoint: str | None
    raw_cli_enabled: bool
    max_cpu_millis: int
    max_memory_mib: int
    #: Maximum container-job containers launching or running at once on this
    #: backend. Fixed count-only concurrency: no machine-budget calculation,
    #: no resource-ledger write. Waiting work reuses the durable capacity-wait
    #: state; the daemon's owned containers are the slot ledger.
    max_active_jobs: int
    max_pids: int
    #: Highest device count a caller may request. ``None`` imposes no MoonMind
    #: ceiling, so host capability remains the only gate; ``0`` refuses every
    #: device request on this deployment.
    max_gpu_count: int | None
    #: Shared-memory size applied when a caller requests none.
    shm_size_mib: int
    #: Highest shared-memory size a caller may request, in MiB. A larger
    #: request is refused at the launch boundary rather than clamped.
    max_shm_size_mib: int
    max_timeout_seconds: int
    max_output_bytes: int
    max_output_files: int
    max_output_total_bytes: int
    image_sources: tuple[ImageSource, ...]
    cache_sources: tuple[CacheSource, ...]
    service_connections: tuple[ServiceConnection, ...] = ()
    egress_policies: tuple[ScopedEgressPolicy, ...] = ()
    workload_profiles: tuple[WorkloadProfile, ...] = ()
    deployment: str = "moonmind"

    def authorize_egress(self, request) -> ScopedEgressPolicy | None:
        if request.spec.egress_policy_ref is None:
            return None
        for policy in self.egress_policies:
            if policy.policy_ref == request.spec.egress_policy_ref:
                if (
                    request.spec.image_source_ref not in policy.allowed_image_source_refs
                    or request.source.workflow_id not in policy.allowed_workflow_ids
                ):
                    raise ValueError("egress policy is not authorized for this workflow and image")
                from moonmind.security.native_network import require_native_subset

                profile = request.spec.workload_profile
                native = profile.native_network if profile is not None else None
                if policy.native_network is not None:
                    if native is None or profile.assessment_ref is None:
                        raise ValueError("native egress requires an assessment-stamped native profile")
                    require_native_subset(native, policy.native_network)
                elif native is not None:
                    raise ValueError("native selection requires a native egress policy")
                if profile is not None and profile.dns_assessment is not None:
                    from urllib.parse import urlsplit

                    from moonmind.security.workload_profiles import dns_profile_plan

                    plan = dns_profile_plan(request.spec, self.workload_profiles)
                    endpoint = urlsplit(plan.resolver.endpoint)
                    if len(policy.destinations) != 1 or any(
                        destination.host != endpoint.hostname
                        or destination.protocol != "https"
                        or destination.port != (endpoint.port or 443)
                        for destination in policy.destinations
                    ):
                        raise ValueError("DNS egress may reach only its deployment resolver")
                if request.spec.feed_refresh is not None:
                    from moonmind.security.scanner_feeds import feed_policy_admits

                    if not feed_policy_admits(
                        policy, request.spec.feed_refresh.components
                    ):
                        raise ValueError(
                            "feed refresh egress may reach only feed hosts"
                        )
                if request.spec.image_assessment is not None:
                    from moonmind.security.image_assessments import image_policy_admits

                    if not image_policy_admits(policy, request.spec.image_assessment):
                        raise ValueError(
                            "image assessment egress may reach only its registry"
                        )
                if request.spec.tls_assessment is not None:
                    from moonmind.security.tls_assessments import tls_policy_admits

                    if not tls_policy_admits(policy, request.spec.tls_assessment):
                        raise ValueError(
                            "TLS egress may reach only its admitted HTTPS target"
                        )
                if request.spec.web_assessment is not None:
                    from moonmind.security.web_assessments import web_policy_admits

                    if not web_policy_admits(policy, request.spec.web_assessment):
                        raise ValueError(
                            "web assessment egress may reach only admitted targets"
                        )
                if request.spec.cloud_assessment is not None:
                    from moonmind.security.cloud_assessments import cloud_policy_admits

                    if not cloud_policy_admits(policy, request.spec.cloud_assessment):
                        raise ValueError(
                            "cloud assessment egress may reach only provider APIs"
                        )
                return policy
        raise ValueError("egress policy is not deployment-authorized")

    def authorize_service(self, spec: ContainerJobSpec) -> ServiceConnection | None:
        if spec.service_ref is None:
            return None
        for connection in self.service_connections:
            if connection.service_ref == spec.service_ref:
                if spec.image_source_ref not in connection.allowed_image_source_refs:
                    raise ValueError("container service access is not authorized for this image source")
                return connection
        raise ValueError("container service access is not deployment-authorized")

    def require_endpoint(self) -> str:
        """Return the configured endpoint or fail readiness with a bounded error."""

        if self.endpoint is None or not self.endpoint.strip():
            raise ContainerBackendReadinessError(
                "container backend endpoint is not configured; set "
                "SYSTEM_DOCKER_HOST (or DOCKER_HOST) on the trusted worker"
            )
        return self.endpoint

    def image_source(self, source_ref: str) -> ImageSource:
        """Resolve one deployment-approved image source or fail closed."""

        for source in self.image_sources:
            if source.source_ref == source_ref:
                return source
        raise ContainerBackendConfigError(
            f"container image source {source_ref!r} is not configured"
        )

    def cache_source(self, cache_ref: str) -> CacheSource:
        """Resolve one deployment-approved cache source or fail closed."""

        for source in self.cache_sources:
            if source.cache_ref == cache_ref:
                return source
        raise ContainerBackendConfigError(
            f"container cache source {cache_ref!r} is not configured"
        )


def _named_volume(value: object, *, field_name: str) -> str:
    normalized = str(value or "").strip()
    if not normalized or not all(
        character.isalnum() or character in "_.-" for character in normalized
    ):
        raise ContainerBackendConfigError(
            f"{field_name} must be a non-empty Docker named volume"
        )
    return normalized


def _registry_pull_policy(value: object, *, default: str, field_name: str) -> str:
    normalized = str(value or default).strip().lower()
    if normalized not in {"if-missing", "always", "never"}:
        raise ContainerBackendConfigError(
            f"{field_name} registry image pull policy must be one of "
            "if-missing, always, never"
        )
    return normalized


def _mount_target(value: object, *, field_name: str) -> str:
    """Validate a declared mount target against the public request contract.

    The backend selects a deployment cache source by matching a request's
    ``CacheMount.target`` against this declared target exactly, so any
    declaration the request contract would reject creates a cache source no
    valid job can ever select. Validating through ``CacheMount`` itself keeps
    one canonical normalization rather than a second, looser copy that fails
    the operator at launch instead of at configuration time.
    """

    normalized = str(value or "").strip()
    try:
        return CacheMount(cacheRef="declared", target=normalized).target
    except ValidationError as exc:
        raise ContainerBackendConfigError(
            f"{field_name} must be a normalized absolute container path"
        ) from exc


def _declaration_objects(
    raw: object, *, field_name: str
) -> tuple[Mapping[str, Any], ...]:
    """Parse one deployment-declared JSON array of source objects."""

    text = str(raw or "").strip()
    if not text:
        return ()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ContainerBackendConfigError(
            f"{field_name} must be a JSON array of objects: {exc.msg}"
        ) from exc
    if not isinstance(parsed, list) or not all(
        isinstance(item, Mapping) for item in parsed
    ):
        raise ContainerBackendConfigError(
            f"{field_name} must be a JSON array of objects"
        )
    return tuple(parsed)


def _reject_unknown_keys(
    item: Mapping[str, Any], *, allowed: frozenset[str], field_name: str
) -> None:
    """Fail a declaration that carries a key outside its documented schema.

    Every key in these declarations is optional-with-a-default, so a misspelling
    is silently permissive rather than merely ignored: ``readonly`` mounts a
    cache read-write, and a misspelled ``pullPolicy`` restores ``if-missing`` for
    an operator who declared ``never``. A deployment-policy mistake fails during
    configuration instead of weakening the requested access policy at launch.
    """

    unknown = sorted(str(key) for key in item if str(key) not in allowed)
    if unknown:
        raise ContainerBackendConfigError(
            f"{field_name} declares unknown key(s); "
            f"allowed keys: {', '.join(sorted(allowed))}"
        )


def _declared_image_sources(
    raw: object, *, reserved_refs: frozenset[str], context_root: Path | None = None
) -> tuple[ImageSource, ...]:
    """Resolve registry sources and installed deployment build recipes.

    MoonMind ships no project image defaults: a caller selects an image through
    an opaque ``sourceRef`` and the deployment decides what that ref resolves
    to. An unknown ref already fails closed in ``image_source``.
    """

    sources: list[ImageSource] = []
    seen: set[str] = set()
    for index, item in enumerate(
        _declaration_objects(raw, field_name=IMAGE_SOURCES_ENV_KEY)
    ):
        field = f"{IMAGE_SOURCES_ENV_KEY}[{index}]"
        _reject_unknown_keys(item, allowed=_IMAGE_SOURCE_KEYS, field_name=field)
        source_ref = str(item.get("sourceRef") or "").strip()
        image = str(item.get("image") or "").strip()
        if not source_ref or not image:
            raise ContainerBackendConfigError(
                f"{field} requires a non-empty sourceRef and image"
            )
        if source_ref in reserved_refs:
            raise ContainerBackendConfigError(
                f"{field}.sourceRef is reserved by MoonMind"
            )
        if source_ref in seen:
            raise ContainerBackendConfigError(f"{field} declares duplicate sourceRef")
        seen.add(source_ref)
        # Reuse the public credential-reference validator; secret values never
        # belong in deployment image declarations either. Empty interpolation
        # has the same meaning as an omitted optional credential reference.
        credential_ref = item.get("registryCredentialRef") or None
        try:
            credential_ref = ContainerJobSpec.model_validate(
                {
                    "image": image,
                    "registryCredentialRef": credential_ref,
                    "workspaceRef": {"kind": "sandbox", "workspaceId": "declaration"},
                    "resources": {"cpuMillis": 100, "memoryMiB": 64},
                }
            ).registry_credential_ref
        except ValidationError as exc:
            raise ContainerBackendConfigError(
                f"{field} requires a valid image and opaque registryCredentialRef"
            ) from exc
        if "build" in item:
            if credential_ref is not None or "pullPolicy" in item:
                raise ContainerBackendConfigError(
                    f"{field} local builds cannot declare registry pull settings"
                )
            sources.append(
                _local_image_recipe(item, context_root=context_root, field=field)
            )
            continue
        sources.append(
            RegistryImageSource(
                source_ref=source_ref,
                image=image,
                registry_credential_ref=credential_ref,
                # First use is cold-start provisioning, not an operator-only
                # prewarm requirement. Private registries still fail through
                # the normal credential-aware pull contract when authorization
                # is unavailable; deployments may explicitly select ``never``.
                pull_policy=_registry_pull_policy(
                    item.get("pullPolicy"),
                    default="if-missing",
                    field_name=f"{field}.pullPolicy",
                ),
            )
        )
    return tuple(sources)


def _local_image_recipe(
    item: Mapping[str, Any], *, context_root: Path | None, field: str
) -> LocalImageRecipe:
    build = item["build"]
    allowed = frozenset(
        {
            "context",
            "dockerfile",
            "target",
            "args",
            "validationCommand",
            "maxAgeSeconds",
        }
    )
    if not isinstance(build, Mapping):
        raise ContainerBackendConfigError(f"{field}.build must be an object")
    _reject_unknown_keys(build, allowed=allowed, field_name=f"{field}.build")
    context = build.get("context", ".")
    dockerfile = build.get("dockerfile", "Dockerfile")
    if (
        context_root is None
        or not isinstance(context, str)
        or not isinstance(dockerfile, str)
    ):
        raise ContainerBackendConfigError(
            f"{field}.build requires an installed context"
        )
    try:
        root = context_root.resolve()
        context_path = (root / context).resolve()
        dockerfile_path = (context_path / dockerfile).resolve()
    except (OSError, RuntimeError):
        raise ContainerBackendConfigError(
            f"{field}.build context is unavailable"
        ) from None
    if (
        Path(context).is_absolute()
        or "\\" in context
        or not context_path.is_relative_to(root)
    ):
        raise ContainerBackendConfigError(
            f"{field}.build context escapes the installed package"
        )
    if (
        Path(dockerfile).is_absolute()
        or "\\" in dockerfile
        or not dockerfile_path.is_relative_to(context_path)
    ):
        raise ContainerBackendConfigError(
            f"{field}.build Dockerfile escapes its context"
        )
    if not context_path.is_dir() or not dockerfile_path.is_file():
        raise ContainerBackendConfigError(
            f"{field}.build context or Dockerfile is unavailable"
        )
    target = build.get("target", "")
    arguments = build.get("args", {})
    validation = build.get("validationCommand")
    if (
        not isinstance(target, str)
        or (target and not re.fullmatch(r"[A-Za-z0-9_.-]+", target))
        or not isinstance(arguments, Mapping)
        or len(arguments) > 32
        or any(
            not isinstance(k, str)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)
            or SENSITIVE_ENVIRONMENT_KEY_PATTERN.search(k)
            or not isinstance(v, str)
            or len(v) > 4096
            or any(ord(c) < 32 for c in v)
            for k, v in arguments.items()
        )
        or not isinstance(validation, list)
        or not 1 <= len(validation) <= 64
        or any(
            not isinstance(v, str)
            or not v
            or len(v) > 4096
            or any(ord(c) < 32 for c in v)
            for v in validation
        )
    ):
        raise ContainerBackendConfigError(
            f"{field}.build requires safe args and a validationCommand"
        )
    return LocalImageRecipe(
        source_ref=str(item["sourceRef"]).strip(),
        image=str(item["image"]).strip(),
        context_root=context_path,
        dockerfile=dockerfile,
        target=target,
        build_args=tuple(sorted(arguments.items())),
        fingerprint_inputs=("**/*",),
        recipe_version="installed-v1",
        max_age_seconds=_coerce_optional_int(
            build.get("maxAgeSeconds"),
            minimum=1,
            field_name=f"{field}.build.maxAgeSeconds",
        ),
        validation_command=tuple(validation),
    )


def _resource_declarations(
    installed: tuple[Mapping[str, Any], ...], raw: object, *, field: str, reference: str
) -> str:
    """Existing explicit declarations override installed entries by opaque ref."""
    explicit = _declaration_objects(raw, field_name=field)
    overridden = [row.get(reference) for row in explicit]
    return json.dumps(
        [row for row in installed if row.get(reference) not in overridden]
        + list(explicit)
    )


def _declared_cache_sources(raw: object) -> tuple[CacheSource, ...]:
    """Resolve the deployment's own named-volume cache sources."""

    sources: list[CacheSource] = []
    seen: set[str] = set()
    for index, item in enumerate(
        _declaration_objects(raw, field_name=CACHE_SOURCES_ENV_KEY)
    ):
        field = f"{CACHE_SOURCES_ENV_KEY}[{index}]"
        _reject_unknown_keys(item, allowed=_CACHE_SOURCE_KEYS, field_name=field)
        cache_ref = str(item.get("cacheRef") or "").strip()
        if not cache_ref:
            raise ContainerBackendConfigError(f"{field} requires a non-empty cacheRef")
        if cache_ref in seen:
            raise ContainerBackendConfigError(f"{field} declares duplicate cacheRef")
        seen.add(cache_ref)
        compatibility = item.get("compatibilityVersion")
        if compatibility is not None and (
            not isinstance(compatibility, str)
            or not re.fullmatch(r"[A-Za-z0-9._+-]{1,128}", compatibility)
        ):
            raise ContainerBackendConfigError(f"{field}.compatibilityVersion is invalid")
        owner_uid = item.get("ownerUid", 0)
        owner_gid = item.get("ownerGid", 0)
        init_image = item.get("initImage")
        if any(type(value) is not int or not 0 <= value <= 2147483647
               for value in (owner_uid, owner_gid)):
            raise ContainerBackendConfigError(f"{field} cache ownership requires numeric IDs")
        if owner_uid or owner_gid or init_image is not None:
            if compatibility is None or not isinstance(init_image, str) or not re.fullmatch(
                r"(?:sha256:|[A-Za-z0-9./:_-]+@sha256:)[0-9a-f]{64}", init_image
            ):
                raise ContainerBackendConfigError(f"{field} cache ownership requires a version and immutable initImage")
        sources.append(
            CacheSource(
                cache_ref=cache_ref,
                volume_name=_named_volume(
                    item.get("volumeName"), field_name=f"{field}.volumeName"
                ),
                target=_mount_target(item.get("target"), field_name=f"{field}.target"),
                compatibility_version=compatibility,
                owner_uid=owner_uid, owner_gid=owner_gid, init_image=init_image,
                read_only=_coerce_bool(
                    item.get("readOnly"), default=False, field_name=f"{field}.readOnly"
                ),
            )
        )
    return tuple(sources)


def resolve_container_backend_settings(
    env: Mapping[str, str] | None = None,
) -> ContainerBackendSettings:
    """Resolve backend settings from deployment configuration only.

    The endpoint is sourced from ``SYSTEM_DOCKER_HOST`` first (the deployment
    authority handoff preserved by ``docker-compose.yaml``), then ``DOCKER_HOST``,
    then the ``docker-proxy`` default. A caller can never provide or override it.
    An unsupported ``kind`` fails fast. Validation errors identify fixed setting
    names and declaration indices without reflecting authored values; these
    diagnostics may be projected into workflow readiness blockers.
    """

    source = os.environ if env is None else env
    resources = load_runtime_resources(source)

    kind = (source.get("MOONMIND_CONTAINER_BACKEND_KIND") or "docker-engine").strip()
    if kind not in SUPPORTED_CONTAINER_BACKEND_KINDS:
        allowed = ", ".join(sorted(SUPPORTED_CONTAINER_BACKEND_KINDS))
        raise ContainerBackendConfigError(
            f"MOONMIND_CONTAINER_BACKEND_KIND is unsupported; supported kinds: {allowed}"
        )

    default_backend_ref = (
        source.get("MOONMIND_CONTAINER_BACKEND_DEFAULT_REF") or "system"
    ).strip()
    if not default_backend_ref:
        raise ContainerBackendConfigError(
            "MOONMIND_CONTAINER_BACKEND_DEFAULT_REF must not be empty"
        )

    endpoint = (
        (source.get("SYSTEM_DOCKER_HOST") or "").strip()
        or (source.get("DOCKER_HOST") or "").strip()
        or COMPOSE_DOCKER_ENDPOINT
    ) or None

    prebuilt_python_test_image = str(
        source.get("MOONMIND_PYTHON_TEST_IMAGE") or ""
    ).strip()
    if prebuilt_python_test_image:
        python_test_source: ImageSource = RegistryImageSource(
            source_ref=PYTHON_TEST_IMAGE_SOURCE_REF,
            image=prebuilt_python_test_image,
        )
    else:
        project_root = Path(
            str(
                source.get("MOONMIND_DEPLOYMENT_LOCAL_PROJECT_DIR")
                or Path(__file__).resolve().parents[2]
            )
        ).resolve()
        python_test_source = LocalImageRecipe(
            source_ref=PYTHON_TEST_IMAGE_SOURCE_REF,
            image=PYTHON_TEST_LOCAL_IMAGE,
            context_root=project_root,
            dockerfile="api_service/Dockerfile",
            target="test-runtime",
            build_args=(("INSTALL_TEST_DEPS", "true"),),
            fingerprint_inputs=PYTHON_TEST_FINGERPRINT_INPUTS,
            recipe_version=PYTHON_TEST_RECIPE_VERSION,
            max_age_seconds=_coerce_optional_int(
                source.get("MOONMIND_PYTHON_TEST_IMAGE_MAX_AGE_SECONDS"),
                field_name="MOONMIND_PYTHON_TEST_IMAGE_MAX_AGE_SECONDS",
                minimum=1,
            ),
            validation_command=("python", "-c", "import pytest"),
        )

    # The python-test image is MoonMind's own self-test surface and is the only
    # image source MoonMind itself owns. Every other image and cache source is
    # declared by the deployment, so no project's image, volume, or
    # in-container path is knowledge this module carries.
    image_sources: list[ImageSource] = [python_test_source]
    image_sources.extend(
        _declared_image_sources(
            _resource_declarations(
                resources.image_sources,
                source.get(IMAGE_SOURCES_ENV_KEY),
                field=IMAGE_SOURCES_ENV_KEY,
                reference="sourceRef",
            ),
            reserved_refs=frozenset({PYTHON_TEST_IMAGE_SOURCE_REF}),
            context_root=resources.path.parent if resources.path is not None else None,
        )
    )
    cache_sources = _declared_cache_sources(
        _resource_declarations(
            resources.cache_sources,
            source.get(CACHE_SOURCES_ENV_KEY),
            field=CACHE_SOURCES_ENV_KEY,
            reference="cacheRef",
        )
    )

    max_memory_mib = _coerce_int(
        source.get("MOONMIND_CONTAINER_BACKEND_MAX_MEMORY_MIB"),
        field_name="MOONMIND_CONTAINER_BACKEND_MAX_MEMORY_MIB",
        default=16384,
        minimum=16,
    )

    shm_size_mib = _coerce_int(
        source.get("MOONMIND_CONTAINER_BACKEND_SHM_SIZE_MIB"),
        field_name="MOONMIND_CONTAINER_BACKEND_SHM_SIZE_MIB",
        default=64,
        minimum=1,
    )
    # Defaults to the memory ceiling so an omitted value admits any
    # shared-memory request the job's own memory ceiling already permits,
    # and never publishes a shared-memory allowance larger than that.
    max_shm_size_mib = _coerce_int(
        source.get("MOONMIND_CONTAINER_BACKEND_MAX_SHM_SIZE_MIB"),
        field_name="MOONMIND_CONTAINER_BACKEND_MAX_SHM_SIZE_MIB",
        default=max_memory_mib,
        minimum=1,
    )
    if shm_size_mib > max_shm_size_mib:
        # The launch boundary only checks caller-supplied shared-memory values,
        # so a default above the ceiling would launch every omitted request
        # above the deployment's own declared maximum. Reject the pair here.
        raise ContainerBackendConfigError(
            f"container backend shmSize default {shm_size_mib}MiB exceeds the "
            f"deployment ceiling {max_shm_size_mib}MiB; lower "
            "MOONMIND_CONTAINER_BACKEND_SHM_SIZE_MIB or raise "
            "MOONMIND_CONTAINER_BACKEND_MAX_SHM_SIZE_MIB"
        )
    # Only an explicit selection is checked: a deployment that lowered the
    # ceiling without choosing a test size keeps today's per-job rejection.
    python_test_memory_mib = configured_python_test_memory_mib(source)
    if python_test_memory_mib is not None and python_test_memory_mib > max_memory_mib:
        # Every built-in test job would be rejected at admission; name the
        # disagreeing pair once instead of failing each job.
        raise ContainerBackendConfigError(
            f"built-in Python test memory {python_test_memory_mib}MiB exceeds "
            f"the deployment ceiling {max_memory_mib}MiB; lower "
            f"{PYTHON_TEST_MEMORY_ENV_KEY} or raise "
            "MOONMIND_CONTAINER_BACKEND_MAX_MEMORY_MIB"
        )

    return ContainerBackendSettings(
        enabled=_coerce_bool(
            source.get("MOONMIND_CONTAINER_BACKEND_ENABLED"),
            default=True,
            field_name="MOONMIND_CONTAINER_BACKEND_ENABLED",
        ),
        kind=kind,
        default_backend_ref=default_backend_ref,
        endpoint=endpoint,
        raw_cli_enabled=_coerce_bool(
            source.get("MOONMIND_CONTAINER_BACKEND_RAW_CLI_ENABLED"),
            default=False,
            field_name="MOONMIND_CONTAINER_BACKEND_RAW_CLI_ENABLED",
        ),
        max_cpu_millis=_coerce_int(
            source.get("MOONMIND_CONTAINER_BACKEND_MAX_CPU_MILLIS"),
            field_name="MOONMIND_CONTAINER_BACKEND_MAX_CPU_MILLIS",
            default=8000,
            minimum=1,
        ),
        max_memory_mib=max_memory_mib,
        max_active_jobs=_coerce_int(
            source.get("MOONMIND_CONTAINER_BACKEND_MAX_ACTIVE_JOBS"),
            field_name="MOONMIND_CONTAINER_BACKEND_MAX_ACTIVE_JOBS",
            default=1,
            minimum=1,
        ),
        max_pids=_coerce_int(
            source.get("MOONMIND_CONTAINER_BACKEND_MAX_PIDS"),
            field_name="MOONMIND_CONTAINER_BACKEND_MAX_PIDS",
            default=2048,
            minimum=16,
        ),
        max_gpu_count=_coerce_optional_int(
            source.get("MOONMIND_CONTAINER_BACKEND_MAX_GPU_COUNT"),
            field_name="MOONMIND_CONTAINER_BACKEND_MAX_GPU_COUNT",
            minimum=0,
        ),
        shm_size_mib=shm_size_mib,
        max_shm_size_mib=max_shm_size_mib,
        max_timeout_seconds=_coerce_int(
            source.get("MOONMIND_CONTAINER_BACKEND_MAX_TIMEOUT_SECONDS"),
            field_name="MOONMIND_CONTAINER_BACKEND_MAX_TIMEOUT_SECONDS",
            default=14400,
            minimum=1,
        ),
        max_output_bytes=_coerce_int(
            source.get("MOONMIND_CONTAINER_BACKEND_MAX_OUTPUT_BYTES"),
            field_name="MOONMIND_CONTAINER_BACKEND_MAX_OUTPUT_BYTES",
            default=64_000,
            minimum=1024,
        ),
        # Non-overridable ceilings on declared-output collection: reject a job
        # that would publish an excessive number of files or an excessive total
        # size rather than silently truncating collected evidence.
        max_output_files=_coerce_int(
            source.get("MOONMIND_CONTAINER_BACKEND_MAX_OUTPUT_FILES"),
            field_name="MOONMIND_CONTAINER_BACKEND_MAX_OUTPUT_FILES",
            default=1024,
            minimum=1,
        ),
        max_output_total_bytes=_coerce_int(
            source.get("MOONMIND_CONTAINER_BACKEND_MAX_OUTPUT_TOTAL_BYTES"),
            field_name="MOONMIND_CONTAINER_BACKEND_MAX_OUTPUT_TOTAL_BYTES",
            default=256 * 1024 * 1024,
            minimum=1024,
        ),
        image_sources=tuple(image_sources),
        cache_sources=cache_sources,
        deployment=str(source.get("MOONMIND_DEPLOYMENT_PROJECT_NAME") or "moonmind").strip() or "moonmind",
        service_connections=parse_service_connections(
            _resource_declarations(
                resources.service_connections,
                source.get(SERVICE_CONNECTIONS_ENV_KEY),
                field=SERVICE_CONNECTIONS_ENV_KEY,
                reference="serviceRef",
            )
        ),
        egress_policies=parse_egress_policies(source.get(EGRESS_POLICIES_ENV_KEY)),
        workload_profiles=_workload_profiles(
            source.get(WORKLOAD_PROFILES_ENV_KEY), image_sources, cache_sources
        ),
    )


def _workload_profiles(
    raw: object,
    image_sources: list[ImageSource],
    cache_sources: tuple[CacheSource, ...],
) -> tuple[WorkloadProfile, ...]:
    try:
        profiles = parse_workload_profiles(None if raw is None else str(raw))
    except ValueError as exc:
        raise ContainerBackendConfigError(str(exc)) from exc
    image_refs = {item.source_ref for item in image_sources}
    caches = {item.cache_ref: item for item in cache_sources}
    for index, profile in enumerate(profiles):
        # A profile names deployment-owned sources only; read-only rule and
        # data caches keep an untrusted scan from poisoning later assessments.
        if profile.image_source_ref not in image_refs or any(
            cache.cache_ref not in caches
            or not caches[cache.cache_ref].read_only
            or caches[cache.cache_ref].target != cache.target
            or (cache.compatibility_version is not None
                and cache.compatibility_version != caches[cache.cache_ref].compatibility_version)
            for cache in profile.caches
        ):
            raise ContainerBackendConfigError(
                f"{WORKLOAD_PROFILES_ENV_KEY}[{index}] names an undeclared "
                "image source or a writable/mismatched cache"
            )
    return tuple(profile.model_copy(update={"caches": tuple(
        cache.model_copy(update={"compatibility_version": caches[cache.cache_ref].compatibility_version})
        for cache in profile.caches
    )}) for profile in profiles)
