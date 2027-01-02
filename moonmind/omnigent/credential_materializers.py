"""Side-effecting credential materializer implementations.

Descriptor compatibility remains in ``harness_platform.materializers``.  This
module owns secret resolution-adjacent runtime mutations and returns only
secret-free handles.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from moonmind.omnigent.bridge_artifacts import OmnigentArtifactGateway
from moonmind.omnigent.harness_platform.failures import (
    HarnessPlatformError,
    HarnessPlatformFailure,
)
from moonmind.omnigent.harness_platform.materializers import (
    OPENCODE_AUTH_GID,
    OPENCODE_AUTH_UID,
    PROVIDER_CONFIG_MATERIALIZER_REF,
    ClaudeEnrollmentHome,
    ProviderConfigEndpoint,
    ProviderLaunchEnvironment,
    build_opencode_auth_json_bytes,
)
from moonmind.omnigent.provider_leases import AcquiredProviderLease
from moonmind.omnigent.secret_resolution import ScopedSecretBundle
from moonmind.provider_profiles.codex_configuration import OAUTH_CONFIGURATION_ENV
from moonmind.provider_profiles.ownership import load_own_profile
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from moonmind.security.operator_admission import login_mode_enabled
from moonmind.security.resource_owner import OPERATOR_OWNER_ID, recorded_owner_id
from moonmind.workflows.temporal.runtime.command_runner import run_runtime_command


class CredentialAttachment(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    sourceRef: str = Field(alias="sourceRef")
    targetPath: str = Field(alias="targetPath")
    accessMode: str = Field(alias="accessMode")
    subPath: str | None = Field(default=None, exclude_if=lambda value: value is None)
    contentDigest: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _validate_file_projection(self):
        if self.subPath is not None or self.contentDigest is not None:
            from pathlib import PurePosixPath

            if (
                self.kind != "volume"
                or self.accessMode != "read-only"
                or not self.subPath
                or self.subPath.startswith("/")
                or ".." in PurePosixPath(self.subPath).parts
                or "," in self.subPath
                or any(ord(c) < 32 or ord(c) == 127 for c in self.subPath)
                or not re.fullmatch(r"sha256:[a-f0-9]{64}", self.contentDigest or "")
            ):
                raise ValueError(
                    "invalid read-only credential preference file projection"
                )
        return self


class CredentialRuntimeHandle(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    credentialRuntimeRef: str = Field(alias="credentialRuntimeRef")
    providerProfileRef: str = Field(alias="providerProfileRef")
    providerLeaseRef: str = Field(alias="providerLeaseRef")
    credentialGeneration: int = Field(alias="credentialGeneration", ge=1)
    materializerRef: str = Field(alias="materializerRef")
    attachments: tuple[CredentialAttachment, ...] = ()
    runtimeEnvironment: dict[str, str] = Field(
        default_factory=dict, alias="runtimeEnvironment"
    )
    runtimeEnvironmentTemplates: dict[str, str] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    claudeProcessHomeConfiguration: dict[str, Any] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )

    claudeDeniedTools: list[str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def _validate_process_home(self):
        if self.claudeProcessHomeConfiguration is not None:
            from moonmind.provider_profiles.claude_configuration import (
                process_home_configuration,
            )
            if (self.materializerRef not in {"claude-oauth-home@1", "omnigent-provider-config@1"}
                or process_home_configuration(self.claudeProcessHomeConfiguration) != self.claudeProcessHomeConfiguration):
                raise ValueError("process HOME requires its selected Claude configuration")
        if self.claudeDeniedTools is not None:
            from moonmind.provider_profiles.claude_configuration import (
                validate_denied_tools,
            )

            if (
                self.materializerRef
                not in {"claude-oauth-home@1", "omnigent-provider-config@1"}
                or validate_denied_tools(self.claudeDeniedTools)
                != self.claudeDeniedTools
            ):
                raise ValueError(
                    "Claude deny rules require their selected configuration"
                )
        return self

    cleanupRef: str = Field(alias="cleanupRef")
    attestationRef: str | None = Field(None, alias="attestationRef")
    hostOwned: bool = Field(False, alias="hostOwned")


class CredentialCleanupResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    cleanupRef: str = Field(alias="cleanupRef")
    removed: bool
    deferred: bool = False
    evidence: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True)
class ProfileCredentialHome:
    """One enrollment-owned durable credential home (profile-owned state).

    ``volume_ref`` names the Docker volume the OAuth enrollment populates and
    owns; ``target_path`` is the exact in-image credential-home path the
    materializer is allowed to attach it at.
    """

    volume_ref: str
    target_path: str


@dataclass(frozen=True)
class CredentialMaterializationContext:
    request: AgentExecutionRequest
    acquired: AcquiredProviderLease
    secrets: ScopedSecretBundle
    writer_image_ref: str
    artifact_gateway: OmnigentArtifactGateway
    model_qualified_id: str = ""
    provider_route_ref: str = ""
    profile_credential_home: ProfileCredentialHome | None = None
    # Admitted Omnigent series the writer fallback must match (same
    # major.minor). Empty means provenance-only qualification.
    expected_omnigent_version: str = ""
    # The endpoint an API-key Provider Profile declares; ``None`` uses the
    # provider config's default route endpoints.
    provider_endpoint: ProviderConfigEndpoint | None = None
    provider_launch_environment: ProviderLaunchEnvironment | None = None
    codex_file_seed_receipt: Any | None = None


class DockerCommandBackend(Protocol):
    async def run(
        self,
        argv: list[str],
        *,
        input_bytes: bytes | None = None,
        timeout_seconds: float = 60.0,
        binary_stdout_limit_bytes: int | None = None,
    ) -> tuple[int, bytes, bytes]:
        raise NotImplementedError


class LocalDockerCommandBackend:
    async def run(
        self,
        argv: list[str],
        *,
        input_bytes: bytes | None = None,
        timeout_seconds: float = 60.0,
        binary_stdout_limit_bytes: int | None = None,
        output_limit_bytes: int | None = None,
    ) -> tuple[int, bytes, bytes]:
        limit = 16_384 if output_limit_bytes is None else output_limit_bytes + 1
        try:
            result = await run_runtime_command(
                argv,
                input_bytes=input_bytes,
                timeout_seconds=timeout_seconds,
                output_limit_bytes=limit,
                binary_stdout_limit_bytes=binary_stdout_limit_bytes,
            )
        except TimeoutError as exc:
            # The runner's TimeoutError has no text. Name the step (argv may
            # carry scripts later, so only its leading words) and the bound.
            raise TimeoutError(
                f"{' '.join(argv[:3])} did not finish within {timeout_seconds:g}s"
            ) from exc
        if output_limit_bytes is not None and any(
            len(payload) > output_limit_bytes for payload in result[1:]
        ):
            raise HarnessPlatformError(
                f"runtime command output exceeded {output_limit_bytes} bytes; "
                "complete output is required",
                code=HarnessPlatformFailure.OMNIGENT_PROVIDER_PROFILE_INCOMPATIBLE,
            )
        return result


class _DockerMaterializerBackendMixin:
    """Shared bounded Docker command helpers for credential materializers."""

    ref: str

    def __init__(self, backend: DockerCommandBackend | None = None) -> None:
        self._backend = backend or LocalDockerCommandBackend()

    async def _run(
        self,
        argv: list[str],
        *,
        input_bytes: bytes | None = None,
        failure: str,
    ) -> bytes:
        code, stdout, stderr = await self._backend.run(argv, input_bytes=input_bytes)
        if code != 0:
            detail = (stderr or stdout).decode("utf-8", errors="replace")[:512]
            raise HarnessPlatformError(
                f"{failure}: {detail}",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZATION_FAILED,
            )
        return stdout

    async def _resolve_writer_ref(
        self, ref: str, *, expected_omnigent_version: str = ""
    ) -> str:
        # Fail closed on digest-pinned writers: the selected Host Class image
        # is immutable launch authority, and a mutable-tag fallback would grant
        # a different image read-write access to persistent OAuth credentials.
        # A missing digest-pinned image is recovered by reusing a qualified
        # same-repository image when present locally (digest-pinned,
        # deployment-observed or operator-pinned, same major.minor series),
        # else by pulling that exact digest (immutable, so no substitution);
        # only a pull failure or a mutable ref falls through to the previous
        # fail-closed behavior.
        code, _, _ = await self._backend.run(
            ["docker", "image", "inspect", ref, "--format", "{{.Id}}"]
        )
        if code == 0:
            return ref
        if "@sha256:" in ref:
            # Prefer a qualified local image over a 7GB exact pull: rebuilt
            # images change SHA/patch while keeping major.minor. Qualification
            # happens before any secret reaches the fallback image.
            try:
                from moonmind.omnigent.host_image_drift import (
                    compatible_deployed_fallback,
                )

                fallback = compatible_deployed_fallback(
                    ref,
                    expected_omnigent_version=expected_omnigent_version,
                )
            except Exception:
                fallback = None
            if fallback is not None:
                fallback_code, _, _ = await self._backend.run(
                    ["docker", "image", "inspect", fallback, "--format", "{{.Id}}"]
                )
                if fallback_code == 0:
                    import logging

                    logging.getLogger(__name__).info(
                        "writer image drift: reusing compatible local image "
                        "for same repository instead of pulling stale digest "
                        "(requested=%s fallback=%s)",
                        ref[:80],
                        fallback[:80],
                    )
                    return fallback
            try:
                pull_code, pull_out, pull_err = await self._backend.run(
                    ["docker", "pull", ref],
                    timeout_seconds=120.0,
                )
            except TimeoutError as exc:
                raise HarnessPlatformError(
                    f"digest-pinned writer image pull timed out: {ref}; "
                    "pull the selected Host Class image instead of substituting "
                    "a mutable tag",
                    code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZATION_FAILED,
                ) from exc
            if pull_code != 0:
                detail = (pull_err or pull_out).decode("utf-8", errors="replace")[:512]
                raise HarnessPlatformError(
                    f"digest-pinned writer image pull failed for {ref}: {detail}; "
                    "pull the selected Host Class image instead of substituting "
                    "a mutable tag",
                    code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZATION_FAILED,
                )
            retry_code, _, _ = await self._backend.run(
                ["docker", "image", "inspect", ref, "--format", "{{.Id}}"]
            )
            if retry_code == 0:
                return ref
            raise HarnessPlatformError(
                f"digest-pinned writer image is not present locally after pull: "
                f"{ref}; pull the selected Host Class image instead of "
                "substituting a mutable tag",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZATION_FAILED,
            )
        return ref

    async def _volume_presence(self, volume: str, *, failure: str) -> bool:
        """Return whether a volume exists, without echoing its name.

        ``run_runtime_command`` redacts credential-shaped output, and a
        credential volume name caught by that redactor would corrupt
        comparisons. Ask Docker's trusted template evaluator for one bounded
        token instead.
        """

        code, stdout, _stderr = await self._backend.run(
            [
                "docker",
                "volume",
                "ls",
                "--filter",
                f"name=^{volume}$",
                "--format",
                f"{{{{if eq .Name {json.dumps(volume)}}}}}present{{{{end}}}}",
            ]
        )
        if code != 0:
            raise HarnessPlatformError(
                failure,
                code=HarnessPlatformFailure.OMNIGENT_CLEANUP_DEFERRED,
            )
        return bool(stdout.decode("utf-8", errors="replace").strip())


class CredentialMaterializerImplementation(Protocol):
    ref: str

    async def materialize(
        self, context: CredentialMaterializationContext
    ) -> CredentialRuntimeHandle:
        raise NotImplementedError

    async def attest(self, handle: CredentialRuntimeHandle) -> dict[str, Any]:
        raise NotImplementedError

    async def cleanup(
        self,
        handle: CredentialRuntimeHandle,
        expected_generation: int,
    ) -> CredentialCleanupResult:
        raise NotImplementedError


def credential_runtime_identity(
    acquired: AcquiredProviderLease, materializer_ref: str
) -> tuple[str, str]:
    canonical = "\0".join(
        (
            acquired.provider_profile_ref,
            acquired.provider_lease_ref,
            str(acquired.credential_generation),
            materializer_ref,
        )
    )
    # The capacity owner survives reset; the credential lifecycle cannot. The
    # admitted run is already durable input, so Activity redelivery is stable.
    # Retained tickets without it keep their historical identity.
    if getattr(acquired, "admission_run_id", None):
        canonical += f"\0run:{acquired.admission_run_id}"
    if acquired.admission_epoch > 1:
        canonical += f"\0admission:{acquired.admission_epoch}"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"credential-runtime:sha256:{digest}", digest


#: Exact in-image credential-home targets for profile-owned OAuth materializers.
#: Kept in one place so the descriptor, anticipated handle, and launched mount
#: cannot drift apart.
OAUTH_HOME_MATERIALIZER_TARGETS = {
    "codex-oauth-home@1": "/home/app/.codex",
    "claude-oauth-home@1": "/home/app/.claude",
}

_OAUTH_HOME_MATERIALIZER_TARGETS = OAUTH_HOME_MATERIALIZER_TARGETS


# Safe Docker volume name (enrollment-owned credential homes reuse the same
# contract as Compose named volumes).
_CREDENTIAL_VOLUME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _claude_denied_tools(launch_environment):
    from moonmind.provider_profiles.claude_configuration import (
        denied_tools,
    )

    return (
        denied_tools(
            launch_environment.claudeConfiguration
            if launch_environment is not None
            else None
        )
        or None
    )


def _claude_process_home(launch_environment):
    if launch_environment is None or launch_environment.claudeConfiguration is None:
        return None
    from moonmind.provider_profiles.claude_configuration import (
        process_home_configuration,
    )
    return process_home_configuration(launch_environment.claudeConfiguration)


def _claude_oauth_projection(acquired, launch_environment):
    if launch_environment is None or launch_environment.claudeConfiguration is None:
        return [], {}
    from moonmind.omnigent.host_services.runtime_scripts import _RUNTIME_CONTEXT_DIR
    from moonmind.provider_profiles.claude_configuration import (
        OAUTH_PROJECTION_PATH,
        render_oauth_files,
    )

    # All shared workspace projections use this host-side location. This is
    # rendering context, never a daemon path or the host's source workspace.
    files = render_oauth_files(
        launch_environment.claudeConfiguration,
        runtime_support_dir=_RUNTIME_CONTEXT_DIR,
        workspace_path="/workspaces/run",
    )
    _runtime, digest = credential_runtime_identity(acquired, "claude-oauth-home@1")
    volume = f"mm-omnigent-claude-preferences-{digest[:32]}"
    attachments = [
        {
            "kind": "volume",
            "sourceRef": volume,
            "targetPath": OAUTH_PROJECTION_PATH,
            "accessMode": "read-only",
        }
    ]
    selected = launch_environment.claudeEnrollmentHome
    target = selected.targetPath if selected else OAUTH_HOME_MATERIALIZER_TARGETS["claude-oauth-home@1"]
    attachments.extend(
        {
            "kind": "volume",
            "sourceRef": volume,
            "subPath": "files/" + name,
            "targetPath": target + "/" + name,
            "accessMode": "read-only",
            "contentDigest": "sha256:" + hashlib.sha256(content).hexdigest(),
        }
        for name, content in files.items()
    )
    return attachments, files


def _credential_home_target(materializer_ref, home, launch_environment, generation):
    expected = _OAUTH_HOME_MATERIALIZER_TARGETS[materializer_ref]
    field = "codexEnrollmentHome" if materializer_ref == "codex-oauth-home@1" else "claudeEnrollmentHome"
    selected = getattr(launch_environment, field, None)
    if selected is not None:
        if (materializer_ref not in {"claude-oauth-home@1", "codex-oauth-home@1"}
            or selected.credentialGeneration != generation
            or selected.volumeRef != home.volume_ref
            or selected.targetPath != home.target_path):
            raise HarnessPlatformError(
                "credential home differs from its admitted enrollment",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_GENERATION_FENCED,
            )
        return selected.targetPath
    if home.target_path.rstrip("/") != expected.rstrip("/"):
        raise HarnessPlatformError(
            "credential home target does not match the materializer layout",
            code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZER_UNAVAILABLE,
        )
    return expected


def anticipated_credential_handle(
    acquired: AcquiredProviderLease,
    materializer_ref: str,
    *,
    profile_credential_home: ProfileCredentialHome | None = None,
    provider_launch_environment: ProviderLaunchEnvironment | ProviderConfigEndpoint | None = None,
) -> CredentialRuntimeHandle:
    runtime_ref, digest = credential_runtime_identity(acquired, materializer_ref)
    attachments: list[dict[str, Any]] = []
    runtime_environment: dict[str, str] = {}
    host_owned = materializer_ref == "host-owned-auth@1"
    if materializer_ref in _OAUTH_HOME_MATERIALIZER_TARGETS:
        if profile_credential_home is None:
            raise HarnessPlatformError(
                f"materializer {materializer_ref} requires an enrollment-owned "
                "credential home on the Provider Profile",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZER_UNAVAILABLE,
            )
        target = _credential_home_target(
            materializer_ref, profile_credential_home, provider_launch_environment,
            acquired.credential_generation,
        )
        if not _CREDENTIAL_VOLUME_RE.fullmatch(profile_credential_home.volume_ref):
            raise HarnessPlatformError(
                "enrollment-owned credential home volume name is invalid",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZER_UNAVAILABLE,
            )
        # Profile-owned OAuth homes are attached read-write so vendor token
        # refresh persists in the enrollment-owned volume; the volume survives
        # run cleanup (detach-only cleanup).
        attachments.append(
            {
                "kind": "volume",
                "sourceRef": profile_credential_home.volume_ref,
                "targetPath": target,
                "accessMode": "read-write",
            }
        )
        if materializer_ref == "claude-oauth-home@1":
            projection, _files = _claude_oauth_projection(
                acquired, provider_launch_environment
            )
            attachments.extend(projection)
    elif materializer_ref == "opencode-auth-json@1":
        attachments.append(
            {
                "kind": "volume",
                "sourceRef": f"mm-omnigent-credential-{digest[:32]}",
                "targetPath": "/run/mm-credentials/opencode",
                "accessMode": "read-only",
            }
        )
    elif materializer_ref == "omnigent-provider-config@1":
        target = "/home/app/.moonmind-provider-config"
        attachments.append(
            {
                "kind": "volume",
                "sourceRef": f"mm-omnigent-credential-{digest[:32]}",
                "targetPath": target,
                "accessMode": "read-only",
            }
        )
        runtime_environment["OMNIGENT_CONFIG_HOME"] = target
    elif materializer_ref not in {"none@1", "host-owned-auth@1"}:
        raise HarnessPlatformError(
            f"credential materializer implementation {materializer_ref} is unavailable",
            code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZER_UNAVAILABLE,
        )
    return CredentialRuntimeHandle.model_validate(
        {
            "credentialRuntimeRef": runtime_ref,
            "providerProfileRef": acquired.provider_profile_ref,
            "providerLeaseRef": acquired.provider_lease_ref,
            "credentialGeneration": acquired.credential_generation,
            "materializerRef": materializer_ref,
            "attachments": attachments,
            "runtimeEnvironment": runtime_environment,
            "claudeProcessHomeConfiguration": _claude_process_home(
                provider_launch_environment
            ),
            "claudeDeniedTools": _claude_denied_tools(provider_launch_environment),
            "cleanupRef": f"credential-cleanup:sha256:{digest}",
            "attestationRef": None,
            "hostOwned": host_owned,
        }
    )


class DockerOpencodeAuthJsonMaterializer(_DockerMaterializerBackendMixin):
    ref = "opencode-auth-json@1"

    async def materialize(
        self, context: CredentialMaterializationContext
    ) -> CredentialRuntimeHandle:
        acquired = context.acquired
        anticipated = anticipated_credential_handle(acquired, self.ref)
        runtime_ref, digest = credential_runtime_identity(acquired, self.ref)
        volume_name = f"mm-omnigent-credential-{digest[:32]}"
        provider_route_ref = str(context.provider_route_ref or "").strip()
        payload = build_opencode_auth_json_bytes(
            api_key=context.secrets.require("opencode_api_key"),
            provider_key=provider_route_ref,
        )
        await self._run(
            [
                "docker",
                "volume",
                "create",
                "--label",
                "moonmind.owner=generic-omnigent-host",
                "--label",
                f"moonmind.credential_runtime_ref={runtime_ref}",
                "--label",
                f"moonmind.credential_generation={acquired.credential_generation}",
                volume_name,
            ],
            failure="credential volume creation failed",
        )
        writer_script = (
            "set -eu; "
            "install -d -m 0700 -o 1000 -g 1000 /credential; "
            'tmp=/credential/.auth.json.tmp; cat > "$tmp"; '
            'chown 1000:1000 "$tmp"; chmod 0600 "$tmp"; '
            'mv "$tmp" /credential/auth.json; '
            "printf '%s\\n' \"$1\" > /credential/.moonmind-generation; "
            "chown 1000:1000 /credential/.moonmind-generation; "
            "chmod 0600 /credential/.moonmind-generation"
        )
        writer_ref = await self._resolve_writer_ref(
            context.writer_image_ref,
            expected_omnigent_version=context.expected_omnigent_version,
        )
        try:
            await self._run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-i",
                    # Credential writers must own the mounted volume's initial
                    # permissions.  The selected host image intentionally runs
                    # workloads as UID 1000, so make this narrow setup process
                    # explicitly root instead of inheriting the host default.
                    "--user",
                    "0:0",
                    "--network",
                    "none",
                    "--read-only",
                    "--mount",
                    f"type=volume,src={volume_name},dst=/credential",
                    "--entrypoint",
                    "/bin/sh",
                    writer_ref,
                    "-ceu",
                    writer_script,
                    "--",
                    str(acquired.credential_generation),
                ],
                input_bytes=payload,
                failure="credential writer failed",
            )
            verify_script = "".join(
                (
                    "set -eu; ",
                    'test "$(stat -c %u:%g /credential)" = 1000:1000; ',
                    'test "$(stat -c %a /credential)" = 700; ',
                    'test "$(stat -c %u:%g /credential/auth.json)" = 1000:1000; ',
                    'test "$(stat -c %a /credential/auth.json)" = 600; ',
                    'test "$(cat /credential/.moonmind-generation)" = "$1"; ',
                    'python3 -c \'import json,sys; d=json.load(open("/credential/auth.json")); '
                    "assert list(d)==[sys.argv[1]]; v=d[sys.argv[1]]; "
                    'assert v.get("type")=="api" and isinstance(v.get("key"),str) and v.get("key")\' "$2"',
                )
            )
            await self._run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "none",
                    "--read-only",
                    "--mount",
                    f"type=volume,src={volume_name},dst=/credential,readonly",
                    "--entrypoint",
                    "/bin/sh",
                    writer_ref,
                    "-ceu",
                    verify_script,
                    "--",
                    str(acquired.credential_generation),
                    provider_route_ref,
                ],
                failure="credential volume attestation failed",
            )
        except BaseException:
            await self._backend.run(["docker", "volume", "rm", volume_name])
            raise
        finally:
            # Drop Python references immediately after the writer consumes stdin.
            del payload
            context.secrets.clear()
        evidence = {
            "schemaVersion": "moonmind.credential-materialization-attestation.v1",
            "credentialRuntimeRef": runtime_ref,
            "providerProfileRef": acquired.provider_profile_ref,
            "providerLeaseRef": acquired.provider_lease_ref,
            "credentialGeneration": acquired.credential_generation,
            "materializerRef": self.ref,
            "providerRouteRef": provider_route_ref,
            "attachment": {
                "kind": "volume",
                "sourceRef": volume_name,
                "targetPath": "/run/mm-credentials/opencode",
                "accessMode": "read-only",
            },
            "owner": f"{OPENCODE_AUTH_UID}:{OPENCODE_AUTH_GID}",
            "directoryMode": "0700",
            "fileMode": "0600",
            "secretPresent": True,
            "secretValueRecorded": False,
        }
        try:
            attestation_ref = await context.artifact_gateway.write_json(
                request=context.request,
                name=f"credential-{digest[:16]}-attestation.json",
                payload=evidence,
                link_type="evidence.credential_materialization",
            )
        except BaseException:
            await self.cleanup(anticipated, anticipated.credentialGeneration)
            raise
        return CredentialRuntimeHandle.model_validate(
            {
                "credentialRuntimeRef": runtime_ref,
                "providerProfileRef": acquired.provider_profile_ref,
                "providerLeaseRef": acquired.provider_lease_ref,
                "credentialGeneration": acquired.credential_generation,
                "materializerRef": self.ref,
                "attachments": [evidence["attachment"]],
                "cleanupRef": f"credential-cleanup:sha256:{digest}",
                "attestationRef": attestation_ref,
            }
        )

    async def attest(self, handle: CredentialRuntimeHandle) -> dict[str, Any]:
        if not handle.attachments:
            raise HarnessPlatformError(
                "OpenCode credential runtime has no volume attachment",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZATION_FAILED,
            )
        return {
            "credentialRuntimeRef": handle.credentialRuntimeRef,
            "credentialGeneration": handle.credentialGeneration,
            "attestationRef": handle.attestationRef,
        }

    async def cleanup(
        self,
        handle: CredentialRuntimeHandle,
        expected_generation: int,
        *,
        retain_static_projection: bool = False,
    ) -> CredentialCleanupResult:
        if handle.credentialGeneration != expected_generation:
            raise HarnessPlatformError(
                "credential cleanup generation is fenced",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_GENERATION_FENCED,
            )
        volume = handle.attachments[0].sourceRef
        # ``run_runtime_command`` redacts secret-shaped command output before
        # returning it to callers.  The credential runtime label and volume name
        # are non-secret authority refs, but both are intentionally caught by
        # that generic redactor.  Returning either raw value (including in an
        # inspect error) therefore creates false generation fences and prevents
        # an already-absent volume from being recognized as idempotent success.
        # Ask Docker's trusted template evaluator for one bounded attestation:
        # ``owned`` for the exact generation, ``mismatch`` for a conflicting
        # owner, and empty output when the exact volume is absent.
        ownership_attestation = (
            f"{{{{if eq .Name {json.dumps(volume)}}}}}"
            "{{if and "
            '(eq (.Label "moonmind.credential_runtime_ref") '
            f"{json.dumps(handle.credentialRuntimeRef)}) "
            '(eq (.Label "moonmind.credential_generation") '
            f"{json.dumps(str(expected_generation))})"
            "}}owned{{else}}mismatch{{end}}{{end}}"
        )
        code, stdout, _stderr = await self._backend.run(
            [
                "docker",
                "volume",
                "ls",
                "--filter",
                f"name=^{volume}$",
                "--format",
                ownership_attestation,
            ]
        )
        if code != 0:
            raise HarnessPlatformError(
                "credential volume cleanup attestation is deferred",
                code=HarnessPlatformFailure.OMNIGENT_CLEANUP_DEFERRED,
            )
        observed = stdout.decode("utf-8", errors="replace").strip()
        if not observed:
            return CredentialCleanupResult(
                cleanupRef=handle.cleanupRef,
                removed=True,
                evidence={"alreadyAbsent": True},
            )
        if observed != "owned":
            raise HarnessPlatformError(
                "credential volume ownership or generation fence mismatch",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_GENERATION_FENCED,
            )
        if retain_static_projection:
            code, stdout, _stderr = await self._backend.run(
                [
                    "docker",
                    "ps",
                    "--all",
                    "--filter",
                    f"volume={volume}",
                    "--format",
                    '{{.Label "moonmind.static_host"}}',
                ]
            )
            if code != 0:
                raise HarnessPlatformError(
                    "preference projection consumer inspection is deferred",
                    code=HarnessPlatformFailure.OMNIGENT_CLEANUP_DEFERRED,
                )
            consumers = stdout.decode("utf-8").splitlines()
            if consumers and all(value == "true" for value in consumers):
                # A drained static host keeps its mounts. The static launch
                # owner reclaims this nonsecret projection after replacement.
                return CredentialCleanupResult(
                    cleanupRef=handle.cleanupRef,
                    removed=False,
                    evidence={"staticProjectionRetained": True, "volumeRef": volume},
                )
        code, _stdout, _stderr = await self._backend.run(
            ["docker", "volume", "rm", volume]
        )
        if code != 0:
            raise HarnessPlatformError(
                "credential volume cleanup is deferred",
                code=HarnessPlatformFailure.OMNIGENT_CLEANUP_DEFERRED,
            )
        return CredentialCleanupResult(
            cleanupRef=handle.cleanupRef,
            removed=True,
            evidence={"volumeRef": volume},
        )


class DockerOmnigentProviderConfigMaterializer(DockerOpencodeAuthJsonMaterializer):
    """Write one run-scoped Omnigent provider config for ``pi-native``.

    The config is mounted separately from mutable Omnigent host state and the
    host receives only ``OMNIGENT_CONFIG_HOME=<mount path>``. JSON is emitted
    because it is a valid YAML document and avoids a writer-image dependency on
    a YAML library.
    """

    ref = "omnigent-provider-config@1"
    _TARGET = "/home/app/.moonmind-provider-config"
    _ROUTES = {
        "anthropic": ("anthropic", "https://api.anthropic.com"),
        "openai": ("openai", "https://api.openai.com/v1"),
    }

    async def materialize(
        self, context: CredentialMaterializationContext
    ) -> CredentialRuntimeHandle:
        acquired = context.acquired
        anticipated = anticipated_credential_handle(acquired, self.ref)
        runtime_ref, digest = credential_runtime_identity(acquired, self.ref)
        volume_name = f"mm-omnigent-credential-{digest[:32]}"
        route = context.provider_route_ref.strip()
        qualified_model = context.model_qualified_id.strip()
        endpoint = context.provider_endpoint
        if endpoint is not None:
            # An API-key Profile's own endpoint and pins. Its declared model
            # wins over the plan's, as it did on the Profile's direct launch.
            family, base_url = endpoint.family, endpoint.baseUrl
            route = family
            model_id = endpoint.defaultModel or qualified_model.rpartition("/")[2]
            models = {
                **endpoint.modelPins,
                **({"default": model_id} if model_id else {}),
            }
        else:
            route_config = self._ROUTES.get(route)
            if route_config is None or not qualified_model.startswith(f"{route}/"):
                context.secrets.clear()
                raise HarnessPlatformError(
                    f"Omnigent provider config route {route!r} is unsupported",
                    code=HarnessPlatformFailure.OMNIGENT_PROVIDER_PROFILE_INCOMPATIBLE,
                )
            family, base_url = route_config
            models = {"default": qualified_model.split("/", 1)[1]}
        payload = json.dumps(
            {
                **(
                    {"_moonmind_codex_configuration": endpoint.codexConfiguration}
                    if endpoint is not None and endpoint.codexConfiguration is not None
                    else {}
                ),
                **(
                    {"_moonmind_claude_configuration": endpoint.claudeConfiguration}
                    if endpoint is not None and endpoint.claudeConfiguration is not None else {}
                ),
                "providers": {
                    "moonmind": {
                        "kind": "key",
                        "default": [family, "pi"],
                        family: {
                            "base_url": base_url,
                            "api_key": context.secrets.require("api_key"),
                            "models": models,
                        },
                    }
                },
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        await self._run(
            [
                "docker",
                "volume",
                "create",
                "--label",
                "moonmind.owner=generic-omnigent-host",
                "--label",
                f"moonmind.credential_runtime_ref={runtime_ref}",
                "--label",
                f"moonmind.credential_generation={acquired.credential_generation}",
                volume_name,
            ],
            failure="credential volume creation failed",
        )
        writer_script = r"""import json, os, pathlib, sys, tempfile
root = pathlib.Path('/credential')
root.mkdir(mode=0o700, exist_ok=True)
os.chown(root, 1000, 1000); root.chmod(0o700)
payload = json.load(sys.stdin)
claude_configuration = payload.pop('_moonmind_claude_configuration', None)
configuration = payload.pop('_moonmind_codex_configuration', None)
files = {'config.yaml': json.dumps(payload)}
if configuration is not None:
    files['codex-profile.json'] = json.dumps(configuration)
if claude_configuration is not None:
    files['claude-profile.json'] = json.dumps(claude_configuration)
files['.moonmind-generation'] = sys.argv[-1] + '\n'
for name, content in files.items():
    descriptor, staged = tempfile.mkstemp(prefix='.' + name + '.', dir=root)
    with os.fdopen(descriptor, 'w') as stream:
        stream.write(content); stream.flush(); os.fsync(stream.fileno())
        os.fchown(stream.fileno(), 1000, 1000); os.fchmod(stream.fileno(), 0o600)
    os.replace(staged, root / name)
descriptor = os.open(root, os.O_RDONLY)
try:
    os.fsync(descriptor)
finally:
    os.close(descriptor)
"""
        try:
            verify_config_script = "".join(
                (
                    'set -eu; test "$(stat -c %u:%g /credential)" = 1000:1000; ',
                    'test "$(stat -c %a /credential)" = 700; ',
                    'test "$(stat -c %a /credential/config.yaml)" = 600; ',
                    'test "$(cat /credential/.moonmind-generation)" = "$1"; ',
                    'python3 -c \'import json; d=json.load(open("/credential/config.yaml")); ',
                    'assert list(d)==["providers"]; assert list(d["providers"]); ',
                    'assert d["providers"]["moonmind"]["kind"]=="key"\'',
                )
            )
            for harness, configuration in (
                ("codex", endpoint.codexConfiguration if endpoint else None),
                ("claude", endpoint.claudeConfiguration if endpoint else None),
            ):
                if configuration is None:
                    continue
                config_path = f"/credential/{harness}-profile.json"
                verify_config_script += (
                    f'; test "$(stat -c %u:%g {config_path})" = 1000:1000; '
                    f'test "$(stat -c %a {config_path})" = 600; '
                    "python3 -c "
                    + shlex.quote(
                        f"import json; assert json.load(open({config_path!r})) == "
                        + repr(configuration)
                    )
                )
            writer_ref = await self._resolve_writer_ref(
                context.writer_image_ref,
                expected_omnigent_version=context.expected_omnigent_version,
            )
            await self._run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "-i",
                    # See the OpenCode materializer above: only the isolated,
                    # networkless credential writer runs as root.  The volume
                    # it produces remains owned by the workload's UID 1000.
                    "--user",
                    "0:0",
                    "--network",
                    "none",
                    "--read-only",
                    "--mount",
                    f"type=volume,src={volume_name},dst=/credential",
                    "--entrypoint",
                    "python3",
                    writer_ref,
                    "-c",
                    writer_script,
                    "--",
                    str(acquired.credential_generation),
                ],
                input_bytes=payload,
                failure="provider config writer failed",
            )
            await self._run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "none",
                    "--read-only",
                    "--mount",
                    f"type=volume,src={volume_name},dst=/credential,readonly",
                    "--entrypoint",
                    "/bin/sh",
                    writer_ref,
                    "-ceu",
                    verify_config_script,
                    "--",
                    str(acquired.credential_generation),
                ],
                failure="provider config volume attestation failed",
            )
        except BaseException:
            await self._backend.run(["docker", "volume", "rm", volume_name])
            raise
        finally:
            del payload
            context.secrets.clear()
        attachment = {
            "kind": "volume",
            "sourceRef": volume_name,
            "targetPath": self._TARGET,
            "accessMode": "read-only",
        }
        evidence = {
            "schemaVersion": "moonmind.credential-materialization-attestation.v1",
            "credentialRuntimeRef": runtime_ref,
            "providerProfileRef": acquired.provider_profile_ref,
            "providerLeaseRef": acquired.provider_lease_ref,
            "credentialGeneration": acquired.credential_generation,
            "materializerRef": self.ref,
            "providerRouteRef": route,
            "modelQualifiedId": qualified_model,
            "providerBaseUrl": base_url,
            "attachment": attachment,
            "owner": "1000:1000",
            "directoryMode": "0700",
            "fileMode": "0600",
            "secretPresent": True,
            "secretValueRecorded": False,
        }
        try:
            attestation_ref = await context.artifact_gateway.write_json(
                request=context.request,
                name=f"credential-{digest[:16]}-attestation.json",
                payload=evidence,
                link_type="evidence.credential_materialization",
            )
        except BaseException:
            await self.cleanup(anticipated, anticipated.credentialGeneration)
            raise
        return CredentialRuntimeHandle.model_validate(
            {
                "credentialRuntimeRef": runtime_ref,
                "providerProfileRef": acquired.provider_profile_ref,
                "providerLeaseRef": acquired.provider_lease_ref,
                "credentialGeneration": acquired.credential_generation,
                "materializerRef": self.ref,
                "attachments": [attachment],
                "runtimeEnvironment": {
                    "OMNIGENT_CONFIG_HOME": self._TARGET,
                    **(
                        {
                            "MOONMIND_CODEX_PROFILE_CONFIG_FILE": self._TARGET
                            + "/codex-profile.json"
                        }
                        if endpoint is not None
                        and endpoint.codexConfiguration is not None
                        else {}
                    ),
                    **(
                        {
                            "MOONMIND_CLAUDE_PROFILE_CONFIG_FILE": self._TARGET
                            + "/claude-profile.json"
                        }
                        if endpoint is not None
                        and endpoint.claudeConfiguration is not None
                        else {}
                    ),
                    **(endpoint.launchEnvironment if endpoint is not None else {}),
                },
                "claudeProcessHomeConfiguration": _claude_process_home(endpoint),
                "claudeDeniedTools": _claude_denied_tools(endpoint),
                "runtimeEnvironmentTemplates": endpoint.environmentTemplates
                if endpoint is not None
                else None,
                "cleanupRef": f"credential-cleanup:sha256:{digest}",
                "attestationRef": attestation_ref,
            }
        )


class DockerOauthHomeMaterializer(_DockerMaterializerBackendMixin):
    """Attach one enrollment-owned OAuth credential home (profile-owned).

    The OAuth enrollment (MoonMind Settings) populates and owns a durable
    Docker volume; the materializer never copies or reads credential contents.
    It attaches that volume read-write at the runtime pack's credential-home
    target so vendor token refresh persists, fences the home with a generation
    marker, and detaches without deleting on cleanup (#3829 profile-owned
    semantics). Stale or newer generations are rejected; a wrong-layout target
    is rejected before any mount.
    """

    target_path: str = ""

    async def _materialize_preferences(self, context, attachments, files):
        """Stage only nonsecret files in the already anticipated attempt volume."""
        if not attachments:
            return
        volume = attachments[0]["sourceRef"]
        runtime_ref, _digest = credential_runtime_identity(context.acquired, self.ref)
        generation = context.acquired.credential_generation
        await self._run(
            [
                "docker",
                "volume",
                "create",
                "--label",
                "moonmind.owner=generic-omnigent-claude-preferences",
                "--label",
                f"moonmind.credential_runtime_ref={runtime_ref}",
                "--label",
                f"moonmind.credential_generation={generation}",
                volume,
            ],
            failure="Claude preference volume creation failed",
        )
        # Re-delivery compares the exact bytes instead of appending again.
        writer = r"""import hashlib, json, os, pathlib, stat, sys, tempfile, uuid
root = pathlib.Path('/preferences')
if root.is_symlink():
    raise ValueError('Claude preference root contains a symlink')
payload = json.load(sys.stdin)
expected = payload['files']
# runc creates absent bind targets in the enrolled volume. Publish harmless
# mountpoints atomically first, so untuned siblings never see invalid empty
# settings JSON or this attempt's authored content. Never follow home symlinks.
for name in expected:
    parent = os.open('/credential', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parts = pathlib.PurePosixPath(name).parts
        for part in parts[:-1]:
            created = False
            try:
                os.mkdir(part, mode=0o700, dir_fd=parent)
                created = True
            except FileExistsError:
                pass
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            os.close(parent)
            parent = child
            if created:
                os.fchown(parent, 1000, 1000)
        leaf = parts[-1]
        try:
            observed = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            staged = '.moonmind-mountpoint-' + uuid.uuid4().hex
            fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(b'{}\n' if name == 'settings.json' else b'')
                    stream.flush()
                    os.fchown(stream.fileno(), 1000, 1000)
                    os.fsync(stream.fileno())
                try:
                    os.link(staged, leaf, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
                except FileExistsError:
                    pass
            finally:
                os.unlink(staged, dir_fd=parent)
            observed = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(observed.st_mode):
            raise ValueError('Claude preference mount target must be a regular file')
    finally:
        os.close(parent)
generation = str(payload['generation']) + '\n'
marker = root / '.moonmind-generation'
if marker.is_symlink() or (root / 'profile.json').is_symlink():
    raise ValueError('Claude preference metadata contains a symlink')
if marker.exists() and marker.read_text() != generation:
    raise ValueError('Claude preference generation mismatch')
for name, content in expected.items():
    path = root / 'files' / name
    if any(parent.is_symlink() for parent in path.parents if parent != root.parent):
        raise ValueError('Claude preference source contains a symlink')
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.is_symlink() or path.read_text() != content:
            raise ValueError('Claude preference files are already owned')
    else:
        fd, staged = tempfile.mkstemp(dir=path.parent)
        with os.fdopen(fd, 'w') as stream:
            stream.write(content); stream.flush(); os.fsync(stream.fileno())
        os.replace(staged, path)
marker.write_text(generation)
(root / 'profile.json').write_text(json.dumps(expected, sort_keys=True))
for path in [root, *root.rglob('*')]:
    if path.is_symlink():
        raise ValueError('Claude preference volume contains a symlink')
    os.chown(path, 1000, 1000)
    path.chmod(0o700 if path.is_dir() else 0o600)
"""
        await self._run(
            [
                "docker",
                "run",
                "--rm",
                "-i",
                "--user",
                "0:0",
                "--network",
                "none",
                "--read-only",
                "--mount",
                f"type=volume,src={volume},dst=/preferences",
                "--mount",
                f"type=volume,src={context.profile_credential_home.volume_ref},dst=/credential",
                "--entrypoint",
                "python3",
                await self._resolve_writer_ref(
                    context.writer_image_ref,
                    expected_omnigent_version=context.expected_omnigent_version,
                ),
                "-c",
                writer,
            ],
            input_bytes=json.dumps(
                {
                    "generation": generation,
                    "files": {
                        name: content.decode("utf-8") for name, content in files.items()
                    },
                }
            ).encode(),
            failure="Claude preference volume staging failed",
        )

    async def materialize(
        self, context: CredentialMaterializationContext
    ) -> CredentialRuntimeHandle:
        acquired = context.acquired
        home = context.profile_credential_home
        launch_environment = context.provider_launch_environment
        if launch_environment is not None and self.ref not in {
            "claude-oauth-home@1", "codex-oauth-home@1",
        }:
            context.secrets.clear()
            raise HarnessPlatformError(
                "launch tuning does not belong to this OAuth materializer",
                code=HarnessPlatformFailure.OMNIGENT_PROVIDER_PROFILE_INCOMPATIBLE,
            )
        if (
            launch_environment is not None
            and launch_environment.codexConfiguration is not None
            and self.ref != "codex-oauth-home@1"
        ):
            context.secrets.clear()
            raise HarnessPlatformError(
                "Codex preferences require their enrolled Codex credential home",
                code=HarnessPlatformFailure.OMNIGENT_PROVIDER_PROFILE_INCOMPATIBLE,
            )
        if (
            launch_environment is not None
            and launch_environment.claudeConfiguration is not None
            and self.ref != "claude-oauth-home@1"
        ):
            context.secrets.clear()
            raise HarnessPlatformError(
                "Claude preferences require their enrolled Claude credential home",
                code=HarnessPlatformFailure.OMNIGENT_PROVIDER_PROFILE_INCOMPATIBLE,
            )
        if home is None or home.volume_ref == "" or home.target_path == "":
            context.secrets.clear()
            raise HarnessPlatformError(
                f"materializer {self.ref} requires an enrollment-owned credential home",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZER_UNAVAILABLE,
            )
        try:
            expected_target = _credential_home_target(
                self.ref, home, launch_environment, acquired.credential_generation,
            )
        except HarnessPlatformError:
            context.secrets.clear()
            raise
        if not _CREDENTIAL_VOLUME_RE.fullmatch(home.volume_ref):
            context.secrets.clear()
            raise HarnessPlatformError(
                "enrollment-owned credential home volume name is invalid",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZER_UNAVAILABLE,
            )
        volume = home.volume_ref
        runtime_ref, digest = credential_runtime_identity(acquired, self.ref)
        if not await self._volume_presence(
            volume, failure="enrollment-owned credential home is unavailable"
        ):
            context.secrets.clear()
            raise HarnessPlatformError(
                "enrollment-owned credential home volume is missing",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZATION_FAILED,
            )
        context.secrets.clear()
        # Stage the generation marker inside the profile-owned home. Re-staging
        # is idempotent for the same generation and rejects a newer (rotated)
        # generation so a stale lease can never fence a replacement home.
        # Normalize the enrollment-owned layout to the exact-host contract
        # (root 0700, top-level files 0600, owned 1000:1000) so helper-synced
        # or imported volumes pass attestation without manual repair. Hidden
        # files are included: Claude's login lives in .credentials.json.
        stage_script = (
            "set -eu; "
            "chown 1000:1000 /credential; "
            "chmod 0700 /credential; "
            "if [ -f /credential/.moonmind-generation ]; then "
            "current=$(cat /credential/.moonmind-generation); "
            'if [ "$current" -gt "$1" ]; then '
            "echo 'credential home generation is newer than the acquired lease' >&2; "
            "exit 79; fi; fi; "
            "for f in /credential/* /credential/.[!.]* /credential/..?*; do "
            '[ -f "$f" ] || continue; '
            'chown 1000:1000 "$f"; chmod 0600 "$f"; done; '
            "printf '%s\\n' \"$1\" > /credential/.moonmind-generation.tmp; "
            "chown 1000:1000 /credential/.moonmind-generation.tmp; "
            "chmod 0600 /credential/.moonmind-generation.tmp; "
            "mv /credential/.moonmind-generation.tmp /credential/.moonmind-generation"
        )
        await self._run(
            [
                "docker",
                "run",
                "--rm",
                "-i",
                "--user",
                "0:0",
                "--network",
                "none",
                "--read-only",
                "--mount",
                f"type=volume,src={volume},dst=/credential",
                "--entrypoint",
                "/bin/sh",
                await self._resolve_writer_ref(
                    context.writer_image_ref,
                    expected_omnigent_version=context.expected_omnigent_version,
                ),
                "-ceu",
                stage_script,
                "--",
                str(acquired.credential_generation),
            ],
            failure="credential home generation staging failed",
        )
        runtime_codex_configuration = (
            launch_environment.codexConfiguration if launch_environment else None
        )
        if self.ref == "codex-oauth-home@1" and expected_target != "/home/app/.codex" and runtime_codex_configuration:
            from moonmind.omnigent.codex_file_seeds import (
                capture_codex_file_seeds, required_seed_paths, validate_seed_capture,
            )

            paths = required_seed_paths(runtime_codex_configuration)
            if paths:
                if context.codex_file_seed_receipt is None:
                    raise HarnessPlatformError(
                        "Codex enrollment file seeds require durable receipt authority",
                        code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
                    )

                async def capture():
                    return await capture_codex_file_seeds(
                        self._backend, volume_ref=volume,
                        writer_image_ref=await self._resolve_writer_ref(
                            context.writer_image_ref,
                            expected_omnigent_version=context.expected_omnigent_version,
                        ), paths=paths,
                    )

                seeds = await context.codex_file_seed_receipt(
                    acquired=acquired, selected_home=home,
                    configuration=runtime_codex_configuration, capture=capture,
                )
                runtime_codex_configuration = {
                    **runtime_codex_configuration,
                    "fileSeeds": validate_seed_capture(seeds, paths),
                }
        attachment = {
            "kind": "volume",
            "sourceRef": volume,
            "targetPath": expected_target,
            "accessMode": "read-write",
        }
        projection, files = _claude_oauth_projection(acquired, launch_environment)
        await self._materialize_preferences(context, projection, files)
        evidence = {
            "schemaVersion": "moonmind.credential-materialization-attestation.v1",
            "credentialRuntimeRef": runtime_ref,
            "providerProfileRef": acquired.provider_profile_ref,
            "providerLeaseRef": acquired.provider_lease_ref,
            "credentialGeneration": acquired.credential_generation,
            "materializerRef": self.ref,
            "ownership": "profile",
            "attachment": attachment,
            "owner": "1000:1000",
            "directoryMode": "0700",
            "fileMode": "0600",
            "secretCopied": False,
            "secretValueRecorded": False,
        }
        try:
            attestation_ref = await context.artifact_gateway.write_json(
                request=context.request,
                name=f"credential-{digest[:16]}-attestation.json",
                payload=evidence,
                link_type="evidence.credential_materialization",
            )
        except BaseException:
            raise
        return CredentialRuntimeHandle.model_validate(
            {
                "credentialRuntimeRef": runtime_ref,
                "providerProfileRef": acquired.provider_profile_ref,
                "providerLeaseRef": acquired.provider_lease_ref,
                "credentialGeneration": acquired.credential_generation,
                "materializerRef": self.ref,
                "attachments": [attachment, *projection],
                "runtimeEnvironment": (
                    {
                        **launch_environment.launchEnvironment,
                        **(
                            {
                                OAUTH_CONFIGURATION_ENV: json.dumps(
                                    runtime_codex_configuration
                                )
                            }
                            if launch_environment.codexConfiguration is not None
                            else {}
                        ),
                    }
                    if launch_environment is not None
                    else {}
                ),
                "claudeProcessHomeConfiguration": _claude_process_home(
                    launch_environment
                ),
                "claudeDeniedTools": _claude_denied_tools(launch_environment),
                "runtimeEnvironmentTemplates": (
                    launch_environment.environmentTemplates
                    if launch_environment is not None
                    else None
                ),
                "cleanupRef": f"credential-cleanup:sha256:{digest}",
                "attestationRef": attestation_ref,
            }
        )

    async def attest(self, handle: CredentialRuntimeHandle) -> dict[str, Any]:
        if not handle.attachments:
            raise HarnessPlatformError(
                f"{self.ref} runtime has no credential home attachment",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZATION_FAILED,
            )
        return {
            "credentialRuntimeRef": handle.credentialRuntimeRef,
            "credentialGeneration": handle.credentialGeneration,
            "ownership": "profile",
            "attestationRef": handle.attestationRef,
        }

    async def cleanup(
        self,
        handle: CredentialRuntimeHandle,
        expected_generation: int,
    ) -> CredentialCleanupResult:
        if handle.credentialGeneration != expected_generation:
            raise HarnessPlatformError(
                "credential cleanup generation is fenced",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_GENERATION_FENCED,
            )
        from moonmind.provider_profiles.claude_configuration import (
            OAUTH_PROJECTION_PATH,
        )

        projection = next(
            (
                item
                for item in handle.attachments
                if item.targetPath == OAUTH_PROJECTION_PATH
            ),
            None,
        )
        projection_evidence = {}
        if projection is not None:
            result = await DockerOpencodeAuthJsonMaterializer.cleanup(
                self,
                handle.model_copy(update={"attachments": (projection,)}),
                expected_generation,
                retain_static_projection=True,
            )
            projection_evidence = {"preferences": result.model_dump(mode="json")}
        volume = handle.attachments[0].sourceRef
        present = await self._volume_presence(
            volume, failure="credential home cleanup attestation is deferred"
        )
        if not present:
            # Detach-only cleanup is idempotent: an already-detached home
            # (for example after the enrollment was disconnected) is success.
            return CredentialCleanupResult(
                cleanupRef=handle.cleanupRef,
                removed=False,
                evidence={
                    "profileOwned": True,
                    "alreadyAbsent": True,
                    **projection_evidence,
                },
            )
        # Profile-owned state is preserved: never delete the enrollment volume,
        # never wipe credential contents. The mount dies with the run's host.
        return CredentialCleanupResult(
            cleanupRef=handle.cleanupRef,
            removed=False,
            evidence={
                "profileOwned": True,
                "preserved": True,
                "state": "detached",
                **projection_evidence,
            },
        )


class DockerCodexOauthHomeMaterializer(DockerOauthHomeMaterializer):
    ref = "codex-oauth-home@1"
    target_path = OAUTH_HOME_MATERIALIZER_TARGETS["codex-oauth-home@1"]


class DockerClaudeOauthHomeMaterializer(DockerOauthHomeMaterializer):
    ref = "claude-oauth-home@1"
    target_path = OAUTH_HOME_MATERIALIZER_TARGETS["claude-oauth-home@1"]


class NoopCredentialMaterializer:
    def __init__(self, ref: str, *, host_owned: bool = False) -> None:
        self.ref = ref
        self._host_owned = host_owned

    async def materialize(
        self, context: CredentialMaterializationContext
    ) -> CredentialRuntimeHandle:
        runtime_ref, digest = credential_runtime_identity(context.acquired, self.ref)
        context.secrets.clear()
        attestation_ref = await context.artifact_gateway.write_json(
            request=context.request,
            name=f"credential-{digest[:16]}-attestation.json",
            payload={
                "credentialRuntimeRef": runtime_ref,
                "materializerRef": self.ref,
                "hostOwned": self._host_owned,
                "secretCopied": False,
            },
            link_type="evidence.credential_materialization",
        )
        return CredentialRuntimeHandle.model_validate(
            {
                "credentialRuntimeRef": runtime_ref,
                "providerProfileRef": context.acquired.provider_profile_ref,
                "providerLeaseRef": context.acquired.provider_lease_ref,
                "credentialGeneration": context.acquired.credential_generation,
                "materializerRef": self.ref,
                "attachments": [],
                "cleanupRef": f"credential-cleanup:sha256:{digest}",
                "attestationRef": attestation_ref,
                "hostOwned": self._host_owned,
            }
        )

    async def attest(self, handle: CredentialRuntimeHandle) -> dict[str, Any]:
        return {"attestationRef": handle.attestationRef, "hostOwned": handle.hostOwned}

    async def cleanup(
        self,
        handle: CredentialRuntimeHandle,
        expected_generation: int,
    ) -> CredentialCleanupResult:
        if handle.credentialGeneration != expected_generation:
            raise HarnessPlatformError(
                "credential cleanup generation is fenced",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_GENERATION_FENCED,
            )
        return CredentialCleanupResult(
            cleanupRef=handle.cleanupRef,
            removed=False,
            evidence={"hostOwned": handle.hostOwned, "noRuntimeState": True},
        )


class CredentialMaterializerImplementationRegistry:
    def __init__(
        self, implementations: list[CredentialMaterializerImplementation]
    ) -> None:
        self._implementations = {item.ref: item for item in implementations}
        if len(self._implementations) != len(implementations):
            raise ValueError(
                "credential materializer implementation refs must be unique"
            )

    def require(self, ref: str) -> CredentialMaterializerImplementation:
        implementation = self._implementations.get(ref)
        if implementation is None:
            raise HarnessPlatformError(
                f"credential materializer implementation {ref} is unavailable",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZER_UNAVAILABLE,
            )
        return implementation


def build_default_credential_materializer_registry(
    *, backend: DockerCommandBackend | None = None
) -> CredentialMaterializerImplementationRegistry:
    return CredentialMaterializerImplementationRegistry(
        [
            DockerOpencodeAuthJsonMaterializer(backend),
            DockerOmnigentProviderConfigMaterializer(backend),
            DockerCodexOauthHomeMaterializer(backend),
            DockerClaudeOauthHomeMaterializer(backend),
            NoopCredentialMaterializer("none@1"),
            NoopCredentialMaterializer("host-owned-auth@1", host_owned=True),
        ]
    )


async def load_profile_credential_home(
    session_factory: Any, *, profile_id: str, credential_generation: int,
    selected_home: ClaudeEnrollmentHome | None = None,
) -> ProfileCredentialHome:
    """Resolve a Provider Profile's enrollment-owned credential home.

    A profile-owned materializer never resolves a secret: the durable
    enrollment volume *is* the credential state. The caller's generation is
    re-fenced against the profile row so a rotated enrollment cannot be
    attached under stale authority. New custom layouts use the admitted Profile
    snapshot; historical canonical plans resolve their original row-backed layout.
    Neither route takes a caller-supplied path or ambient credentials.
    """

    async with session_factory() as session:
        profile = await load_own_profile(session, profile_id)
        if profile is not None and (
            login_mode_enabled() or recorded_owner_id(getattr(profile, "owner_id", None)) != OPERATOR_OWNER_ID
        ):
            from api_service.services.provider_profile_service import owned_credential_volume

            volume = str(profile.volume_ref or "").strip()
            target = str(profile.volume_mount_path or "").strip()
            if (
                (login_mode_enabled() and recorded_owner_id(profile.owner_id) == OPERATOR_OWNER_ID)
                or not volume
                or not target
                or await owned_credential_volume(
                    session,
                    owner_id=recorded_owner_id(profile.owner_id),
                    runtime_id=profile.runtime_id,
                    profile_id=profile_id,
                    requested=volume,
                ) != volume
                or (selected_home is not None and (
                    selected_home.volumeRef != volume or selected_home.targetPath != target
                ))
            ):
                raise HarnessPlatformError(
                    "selected enrollment does not match the owner's credential home",
                    code=HarnessPlatformFailure.OMNIGENT_PROVIDER_PROFILE_INCOMPATIBLE,
                )
    if profile is None:
        raise HarnessPlatformError(
            "Provider Profile disappeared after lease acquisition",
            code=HarnessPlatformFailure.OMNIGENT_PROVIDER_PROFILE_INCOMPATIBLE,
        )
    if int(profile.credential_generation or 0) != credential_generation:
        raise HarnessPlatformError(
            "Provider Profile credential generation changed after lease acquisition",
            code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_GENERATION_FENCED,
        )
    if selected_home is not None:
        if selected_home.credentialGeneration != credential_generation:
            raise HarnessPlatformError(
                "selected enrollment generation changed after admission",
                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_GENERATION_FENCED,
            )
        return ProfileCredentialHome(
            volume_ref=selected_home.volumeRef, target_path=selected_home.targetPath,
        )
    volume_ref = str(profile.volume_ref or "").strip()
    if not volume_ref:
        raise HarnessPlatformError(
            "profile-owned OAuth materializer requires an enrolled "
            "credential home volume on the Provider Profile",
            code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZER_UNAVAILABLE,
        )
    target_path = str(profile.volume_mount_path or "").strip()
    if not target_path:
        raise HarnessPlatformError(
            "profile-owned OAuth materializer requires the enrolled "
            "credential home mount path on the Provider Profile",
            code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZER_UNAVAILABLE,
        )
    return ProfileCredentialHome(volume_ref=volume_ref, target_path=target_path)


class OmnigentCredentialProvisioningService:
    """Resolve allowed roles, materialize, and durably record each handle."""

    def __init__(
        self,
        *,
        session_factory: Any,
        secret_resolution_service: Any,
        registry: CredentialMaterializerImplementationRegistry,
        artifact_gateway: OmnigentArtifactGateway,
    ) -> None:
        self._session_factory = session_factory
        self._secrets = secret_resolution_service
        self._registry = registry
        self._artifacts = artifact_gateway

    async def _persist_handle(
        self,
        handle: CredentialRuntimeHandle,
        *,
        cleanup_state: str,
    ) -> None:
        from api_service.db.models import OmnigentCredentialRuntimeRecord

        attachment = handle.attachments[0] if handle.attachments else None
        immutable_values = {
            "provider_profile_ref": handle.providerProfileRef,
            "provider_lease_ref": handle.providerLeaseRef,
            "credential_generation": handle.credentialGeneration,
            "materializer_ref": handle.materializerRef,
            "target_path": attachment.targetPath if attachment else "",
            "access_mode": attachment.accessMode if attachment else "none",
            "cleanup_ref": handle.cleanupRef,
            "attachments_json": [
                item.model_dump(by_alias=True, mode="json")
                for item in handle.attachments
            ],
        }
        async with self._session_factory() as session:
            existing = await session.get(
                OmnigentCredentialRuntimeRecord, handle.credentialRuntimeRef
            )
            if existing is None:
                session.add(
                    OmnigentCredentialRuntimeRecord(
                        credential_runtime_ref=handle.credentialRuntimeRef,
                        attestation_ref=handle.attestationRef,
                        cleanup_state=cleanup_state,
                        **immutable_values,
                    )
                )
            else:
                if any(
                    getattr(existing, key) != value
                    for key, value in immutable_values.items()
                ):
                    raise HarnessPlatformError(
                        "credential runtime idempotency conflict",
                        code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
                    )
                if existing.cleanup_state == "cleaned" and cleanup_state != "cleaned":
                    raise HarnessPlatformError(
                        "cleaned credential runtime authority cannot be reused",
                        code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
                    )
                if handle.attestationRef:
                    existing.attestation_ref = handle.attestationRef
                if existing.cleanup_state != "cleaned":
                    existing.cleanup_state = cleanup_state
            await session.commit()

    async def _load_profile_credential_home(
        self, acquired: AcquiredProviderLease, *, selected_home=None,
    ) -> ProfileCredentialHome:
        """Resolve the enrollment-owned credential home for one lease."""

        return await load_profile_credential_home(
            self._session_factory,
            profile_id=acquired.provider_profile_ref,
            credential_generation=acquired.credential_generation,
            selected_home=selected_home,
        )

    async def validate_file_seed_authority(self, *, request, binding):
        from moonmind.omnigent.provider_leases import validate_bound_provider_leases
        from moonmind.omnigent.runtime_bindings import RuntimeBindingState

        if binding is None or binding.state not in {
            RuntimeBindingState.credentials_acquired,
            RuntimeBindingState.credentials_materialized,
        }:
            raise HarnessPlatformError(
                "Codex file seed capture no longer owns pre-host materialization",
                code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
            )
        if not await validate_bound_provider_leases(
            session_factory=self._session_factory,
            provider_leases=binding.providerLeases,
            execution_plan_ref=binding.executionPlanRef,
            step_execution_id=request.step_execution.step_execution_id,
            idempotency_key=request.idempotency_key,
        ):
            raise HarnessPlatformError(
                "Codex file seed capture lost its selected provider authority",
                code=HarnessPlatformFailure.OMNIGENT_PROVIDER_LEASE_UNAVAILABLE,
            )

    async def materialize_all(
        self,
        *,
        request: AgentExecutionRequest,
        plan: Any,
        acquired_leases: tuple[AcquiredProviderLease, ...],
        writer_image_ref: str,
        codex_file_seed_receipt: Any | None = None,
    ) -> tuple[CredentialRuntimeHandle, ...]:
        from moonmind.omnigent.harness_platform.credential_bindings import (
            model_bindings_of,
        )
        from moonmind.omnigent.harness_platform.materializers import (
            get_materializer,
            load_provider_configuration_snapshot,
        )

        # Repository delivery is owned by host workspace preparation. Those
        # bindings have no model-capacity lease or Provider Profile secret.
        model_bindings = model_bindings_of(plan.payload.credentialBindings)
        snapshot = getattr(plan.payload, "providerConfigurationSnapshot", None)
        configurations = None
        if snapshot is not None:
            configurations = load_provider_configuration_snapshot(
                await self._artifacts.read_admitted_input(snapshot.artifactRef, request=request),
                snapshot,
                model_bindings,
            )
        by_slot = {item.slot: item for item in acquired_leases}
        handles: list[CredentialRuntimeHandle] = []
        materialized: dict[tuple[str, str], CredentialRuntimeHandle] = {}
        try:
            for slot in sorted(model_bindings):
                binding = model_bindings[slot]
                acquired = by_slot.get(slot)
                if acquired is None:
                    raise HarnessPlatformError(
                        f"Provider Profile lease for credential slot {slot} is missing",
                        code=HarnessPlatformFailure.OMNIGENT_PROVIDER_LEASE_UNAVAILABLE,
                    )
                cache_key = (acquired.provider_lease_ref, binding.materializerRef)
                handle = materialized.get(cache_key)
                if handle is None:
                    descriptor = get_materializer(binding.materializerRef)
                    profile_credential_home = None
                    if descriptor.state.get("scope") == "profile":
                        selected_home = getattr(
                            (configurations or {}).get(slot),
                            "codexEnrollmentHome" if binding.materializerRef == "codex-oauth-home@1" else "claudeEnrollmentHome", None
                        )
                        profile_credential_home = await self._load_profile_credential_home(
                            acquired, **({"selected_home": selected_home} if selected_home is not None else {})
                        )
                    secrets = None
                    try:
                        provider_endpoint = None
                        if binding.materializerRef == PROVIDER_CONFIG_MATERIALIZER_REF:
                            admitted = (
                                {"admitted_endpoint": configurations[slot]}
                                if configurations is not None else {}
                            )
                            (
                                secrets,
                                provider_endpoint,
                            ) = await self._secrets.resolve_provider_config(
                                acquired=acquired,
                                allowed_secret_roles=descriptor.requiredSecretRoles,
                                **admitted,
                            )
                        anticipated = anticipated_credential_handle(
                            acquired,
                            binding.materializerRef,
                            profile_credential_home=profile_credential_home,
                            provider_launch_environment=provider_endpoint or (
                                configurations.get(slot)
                                if configurations is not None
                                and isinstance(
                                    configurations.get(slot), ProviderLaunchEnvironment
                                )
                                else None
                            ),
                        )
                        await self._persist_handle(
                            anticipated, cleanup_state="materializing"
                        )
                        handle_index = len(handles)
                        handles.append(anticipated)
                        if binding.materializerRef != PROVIDER_CONFIG_MATERIALIZER_REF:
                            secrets = await self._secrets.resolve(
                                acquired=acquired,
                                allowed_secret_roles=descriptor.requiredSecretRoles,
                            )
                        implementation = self._registry.require(binding.materializerRef)
                        try:
                            handle = await implementation.materialize(
                                CredentialMaterializationContext(
                                    request=request,
                                    acquired=acquired,
                                    codex_file_seed_receipt=codex_file_seed_receipt,
                                    secrets=secrets,
                                    writer_image_ref=writer_image_ref,
                                    artifact_gateway=self._artifacts,
                                    model_qualified_id=plan.payload.modelConfig.qualifiedId,
                                    provider_route_ref=plan.payload.modelConfig.routeRef,
                                    profile_credential_home=profile_credential_home,
                                    expected_omnigent_version=str(
                                        getattr(plan.payload, "omnigentVersion", "") or ""
                                    ),
                                    provider_endpoint=provider_endpoint,
                                    provider_launch_environment=(
                                        configurations.get(slot)
                                        if configurations is not None
                                        and isinstance(configurations.get(slot), ProviderLaunchEnvironment)
                                        else None
                                    ),
                                )
                            )
                        except TimeoutError as exc:
                            # Its Docker steps take under a second on a healthy
                            # host; a timeout is host contention, and no agent
                            # session exists yet. Type it so the step's bounded
                            # retry (retry_materialization) owns recovery.
                            detail = str(exc) or "a Docker step timed out"
                            raise HarnessPlatformError(
                                f"{binding.materializerRef} credential "
                                f"materialization timed out: {detail}",
                                code=HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZATION_FAILED,
                                transient=True,
                            ) from exc
                    finally:
                        if secrets is not None:
                            secrets.clear()
                    if (
                        handle.credentialRuntimeRef != anticipated.credentialRuntimeRef
                        or handle.cleanupRef != anticipated.cleanupRef
                        or handle.attachments != anticipated.attachments
                        or handle.claudeProcessHomeConfiguration
                        != anticipated.claudeProcessHomeConfiguration
                        or handle.claudeDeniedTools != anticipated.claudeDeniedTools
                    ):
                        raise HarnessPlatformError(
                            "credential materializer changed its anticipated cleanup authority",
                            code=HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT,
                        )
                    handles[handle_index] = handle
                    await self._persist_handle(handle, cleanup_state="active")
                    materialized[cache_key] = handle
        except BaseException:
            if handles:
                await self.cleanup_all(handles)
            raise
        return tuple(handles)

    async def load_cleanup_handles(
        self,
        provider_leases: dict[str, dict[str, Any]],
        committed_handles: dict[str, dict[str, Any]],
    ) -> tuple[CredentialRuntimeHandle, ...]:
        """Rehydrate cleanup authority without resolving a SecretRef."""

        from api_service.db.models import OmnigentCredentialRuntimeRecord

        handles: dict[str, CredentialRuntimeHandle] = {}
        for value in committed_handles.values():
            handle = CredentialRuntimeHandle.model_validate(value)
            handles[handle.credentialRuntimeRef] = handle
        runtime_refs = (
            {
                str(value.get("credentialRuntimeRef") or "").strip()
                for value in provider_leases.values()
            }
            - {"", "pending"}
            - set(handles)
        )
        if runtime_refs:
            async with self._session_factory() as session:
                from sqlalchemy import select

                rows = (
                    (
                        await session.execute(
                            select(OmnigentCredentialRuntimeRecord).where(
                                OmnigentCredentialRuntimeRecord.credential_runtime_ref.in_(
                                    tuple(runtime_refs)
                                )
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
            for row in rows:
                runtime_environment = (
                    {"OMNIGENT_CONFIG_HOME": "/home/app/.moonmind-provider-config"}
                    if row.materializer_ref == "omnigent-provider-config@1"
                    else {}
                )
                handle = CredentialRuntimeHandle.model_validate(
                    {
                        "credentialRuntimeRef": row.credential_runtime_ref,
                        "providerProfileRef": row.provider_profile_ref,
                        "providerLeaseRef": row.provider_lease_ref,
                        "credentialGeneration": row.credential_generation,
                        "materializerRef": row.materializer_ref,
                        "attachments": list(row.attachments_json or []),
                        "runtimeEnvironment": runtime_environment,
                        "cleanupRef": row.cleanup_ref,
                        "attestationRef": row.attestation_ref,
                        "hostOwned": row.materializer_ref == "host-owned-auth@1",
                    }
                )
                handles[handle.credentialRuntimeRef] = handle
        return tuple(handles[key] for key in sorted(handles))

    async def cleanup_all(
        self,
        handles: tuple[CredentialRuntimeHandle, ...] | list[CredentialRuntimeHandle],
    ) -> tuple[CredentialCleanupResult, ...]:
        results: list[CredentialCleanupResult] = []
        for handle in reversed(tuple(handles)):
            result = await self._registry.require(handle.materializerRef).cleanup(
                handle, handle.credentialGeneration
            )
            async with self._session_factory() as session:
                from api_service.db.models import OmnigentCredentialRuntimeRecord

                row = await session.get(
                    OmnigentCredentialRuntimeRecord, handle.credentialRuntimeRef
                )
                if row is not None:
                    row.cleanup_state = "cleaned" if not result.deferred else "deferred"
                    row.cleanup_evidence_json = result.model_dump(
                        by_alias=True, mode="json"
                    )
                    await session.commit()
            results.append(result)
        return tuple(results)


__all__ = [
    "OAUTH_HOME_MATERIALIZER_TARGETS",
    "load_profile_credential_home",
    "CredentialCleanupResult",
    "CredentialMaterializationContext",
    "CredentialMaterializerImplementation",
    "CredentialMaterializerImplementationRegistry",
    "CredentialRuntimeHandle",
    "DockerClaudeOauthHomeMaterializer",
    "DockerCodexOauthHomeMaterializer",
    "DockerOauthHomeMaterializer",
    "DockerOmnigentProviderConfigMaterializer",
    "DockerOpencodeAuthJsonMaterializer",
    "LocalDockerCommandBackend",
    "NoopCredentialMaterializer",
    "OmnigentCredentialProvisioningService",
    "ProfileCredentialHome",
    "anticipated_credential_handle",
    "build_default_credential_materializer_registry",
    "credential_runtime_identity",
]
