"""Persistent Omnigent agent-profile API (MoonLadderStudios/MoonMind#3517)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.api.instance_access import access_user_id, is_instance_operator
from api_service.api.routers.omnigent_bridge import (
    _get_bridge_proxy,
    _require_bridge_enabled,
)
from api_service.api.routers.temporal_artifacts import _get_temporal_artifact_service
from api_service.auth_providers import get_artifact_access, get_instance_access
from api_service.db.base import get_async_session
from api_service.db.models import (
    ManagedAgentProviderProfile,
    OmnigentAgentProfile,
    OmnigentAgentProfileAuditEvent,
    OmnigentAgentProfileUsage,
    OmnigentAgentProfileVersion,
    OmnigentHarnessCatalogSnapshotRecord,
    OmnigentUpstreamAgentProjection,
    RecurringWorkflowDefinition,
    TemporalExecutionCanonicalRecord,
    WorkflowCheckpointBranch,
)
from api_service.services.omnigent_agent_bundle_service import (
    BundleValidationError,
    publish_validated_agent_bundle,
)
from api_service.services.omnigent_agent_profile_selection import (
    without_retired_profile_sections,
    validated_capture_overrides,
    without_retired_retrieval_override,
)
from api_service.services.omnigent_agent_profile_service import (
    projection_identity,
    projection_readiness,
    readiness_actionable_detail,
    synchronize_upstream_inventory,
)
from api_service.services.omnigent_agent_smoke_service import (
    DEFAULT_SMOKE_TIMEOUT_SECONDS,
    run_profile_readiness_checks,
    run_smoke_validation,
)
from moonmind.omnigent.bridge_config import OmnigentBridgeConfig
from moonmind.omnigent.bridge_proxy import (
    OmnigentBridgeError,
    OmnigentBridgeSessionProxy,
)
from moonmind.omnigent.capture_settings import validate_capture_settings
from moonmind.omnigent.harness_platform import (
    HarnessCatalogSnapshot,
    HarnessPlatformError,
    assert_catalog_refresh_attests,
)
from moonmind.omnigent.harness_platform.harness_registry import harness_registration
from moonmind.security.acting_owner import current_owner_id
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.security.resource_owner import admitted_owner_id
from moonmind.security.run_access import owns_run
from moonmind.workflows.executions.execution_contract import (
    WorkflowContractError,
    reject_retired_vector_fields,
)
from moonmind.workflows.temporal.artifacts import (
    ArtifactAccessContext,
    TemporalArtifactService,
)

router = APIRouter(
    prefix="/api/omnigent/agent-profiles", tags=["Omnigent Agent Profiles"]
)
_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{1,127}$")
_FORBIDDEN_PARTS = {
    "credential",
    "credentials",
    "secret",
    "secrets",
    "password",
    "token",
    "dockerfile",
    "hostpath",
    "volumename",
    "privileged",
    "dockersocket",
}
_SAFE_REFERENCE_KEYS = {
    "credentialsource",
    "credentialsources",
    "maxtokens",
}
_CONSUMER_TYPES = Literal["workflow", "schedule", "checkpoint", "remediation", "smoke"]


def _catalog_refresh_preserves_builtin_binding(
    *,
    authority_payload: Any,
    observation: HarnessCatalogSnapshot,
    harness_id: str,
    implementation_ref: str,
) -> bool:
    """Return whether a new observation still attests profile authority.

    Host inventory is deliberately part of a catalog snapshot's source digest,
    but it is not part of the immutable harness/build identity selected by an
    Agent Profile. Requiring equal source digests would therefore mint a new
    built-in profile version whenever an ephemeral host starts or stops.
    """

    try:
        authority = HarnessCatalogSnapshot.model_validate(authority_payload)
        assert_catalog_refresh_attests(
            authority=authority,
            observation=observation,
            harness_id=harness_id,
            implementation_ref=implementation_ref,
        )
    except (HarnessPlatformError, ValueError, TypeError):
        return False
    return True


class AgentSource(BaseModel):
    upstream_id: str | None = Field(None, alias="upstreamId", max_length=255)
    upstream_version: str | None = Field(None, alias="upstreamVersion", max_length=255)
    bundle_artifact_ref: str | None = Field(
        None, alias="bundleArtifactRef", max_length=1024
    )
    bundle_digest: str | None = Field(
        None, alias="bundleDigest", pattern=r"^sha256:[0-9a-f]{64}$"
    )

    @model_validator(mode="after")
    def exactly_one_source(self) -> "AgentSource":
        if bool(self.upstream_id) == bool(self.bundle_artifact_ref):
            raise ValueError(
                "exactly one stable upstreamId or bundleArtifactRef is required"
            )
        if self.bundle_artifact_ref and not self.bundle_digest:
            raise ValueError("bundleDigest is required for an artifact-backed bundle")
        return self


class ExecutionDefaults(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    profile_ref: str = Field(
        alias="defaultExecutionProfileRef", min_length=1, max_length=255
    )
    allowed_launch_policy_refs: list[str] = Field(
        alias="allowedLaunchPolicyRefs", min_length=1, max_length=32
    )


class ProviderRequirements(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    runtime_id: str = Field(alias="runtimeId", min_length=1, max_length=128)
    provider_ids: list[str] = Field(
        default_factory=list, alias="providerIds", max_length=32
    )
    credential_source: str = Field(
        alias="credentialSource", min_length=1, max_length=64
    )
    materialization_mode: str = Field(
        alias="materializationMode", min_length=1, max_length=64
    )


class WorkspaceDefaults(BaseModel):
    # Unknown workspace defaults are retained for forward-compatible capability
    # declarations, then inspected by the document-wide authority validator.
    model_config = ConfigDict(populate_by_name=True, extra="allow")
    mutation: Literal["read_only", "allowed", "checkpoint_branch"] = "allowed"
    required_capabilities: list[str] = Field(
        default_factory=list, alias="requiredCapabilities", max_length=32
    )


class ContinuationDefaults(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    checkpoint: bool = True
    branch: bool = True
    remediation: bool = True


class ModelDefaults(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    model: str | None = Field(None, max_length=128)
    effort: Literal["minimal", "low", "medium", "high", "xhigh", "max"] | None = None
    settings: dict[str, str | int | float | bool] = Field(default_factory=dict)


class CaptureDefaults(BaseModel):
    """Capture settings a run starts from; ``capture_settings`` defines each.

    The optional ones are recorded only when set, so versions stored before
    they existed keep their digests.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    stream: bool = True
    retention_days: int | None = Field(None, alias="retentionDays", ge=1, le=3650)
    evidence: bool = True
    required: bool | None = None
    snapshots: bool | None = None
    child_sessions: bool | None = Field(None, alias="childSessions")
    changed_files: bool | None = Field(None, alias="changedFiles")
    workspace_files: bool | None = Field(None, alias="workspaceFiles")
    workspace_diffs: bool | Literal["capability_probe"] | None = Field(
        None, alias="workspaceDiffs"
    )
    session_files: bool | None = Field(None, alias="sessionFiles")
    require_full_evidence: bool | None = Field(None, alias="requireFullEvidence")
    delete_omnigent_session_after_harvest: bool | None = Field(
        None, alias="deleteOmnigentSessionAfterHarvest"
    )


class RagDefaults(BaseModel):
    """Retired native retrieval defaults (MoonLadderStudios/MoonMind#4103).

    Decoded only so versions persisted before retirement stay readable with
    their recorded digests; new authoring must not carry it.
    """

    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    initial: dict[str, Any] = Field(default_factory=dict)
    follow_up: dict[str, Any] = Field(default_factory=dict, alias="followUp")
    max_tokens: int | None = Field(None, alias="maxTokens", ge=0, le=1_000_000)
    max_latency_ms: int | None = Field(None, alias="maxLatencyMs", ge=1, le=600_000)


class PublishDefaults(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    mode: Literal["none", "draft", "ready", "auto"] = "none"


class AgentProfileDocument(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    schema_version: Literal["moonmind.omnigent-agent-profile.v1"] = Field(
        "moonmind.omnigent-agent-profile.v1", alias="schemaVersion"
    )
    endpoint_ref: str = Field(alias="endpointRef", min_length=1, max_length=128)
    bridge_mode: str = Field(alias="bridgeMode", min_length=1, max_length=64)
    source: AgentSource
    harness: str = Field(min_length=1, max_length=64)
    required_capabilities: list[str] = Field(
        default_factory=list, alias="requiredCapabilities", max_length=64
    )
    execution: ExecutionDefaults
    provider_requirements: ProviderRequirements = Field(alias="providerRequirements")
    model: ModelDefaults = Field(default_factory=ModelDefaults)
    workspace: WorkspaceDefaults = Field(default_factory=WorkspaceDefaults)
    skills: list[str] = Field(default_factory=list, max_length=128)
    tools: list[str] = Field(default_factory=list, max_length=128)
    capture: CaptureDefaults = Field(default_factory=CaptureDefaults)
    rag: RagDefaults | None = None
    continuations: ContinuationDefaults = Field(default_factory=ContinuationDefaults)
    publish: PublishDefaults = Field(default_factory=PublishDefaults)
    policy_ref: str = Field(alias="policyRef", min_length=1, max_length=255)

    @model_validator(mode="after")
    def reject_authority(self) -> "AgentProfileDocument":
        def walk(value: Any) -> None:
            if isinstance(value, dict):
                for key, child in value.items():
                    normalized_key = re.sub(r"[^a-z]", "", key.lower())
                    if normalized_key not in _SAFE_REFERENCE_KEYS and any(
                        part in normalized_key for part in _FORBIDDEN_PARTS
                    ):
                        raise ValueError(
                            f"{key} is runtime authority and cannot be stored in a profile"
                        )
                    walk(child)
            elif isinstance(value, list):
                for child in value:
                    walk(child)

        walk(self.model_dump(by_alias=True, exclude_none=True))
        return self


def _without_retired_retrieval(document: AgentProfileDocument) -> AgentProfileDocument:
    """Keep new versions free of the retired ``rag`` section (#4103).

    An absent (empty) section is dropped; explicit retrieval defaults fail
    instead of being stored as an inert, silently ignored configuration.
    """

    if document.rag is None:
        return document
    try:
        reject_retired_vector_fields(
            {"rag": document.rag.model_dump(by_alias=True, exclude_none=True)},
            field_path="document",
        )
    except WorkflowContractError:
        raise ValueError(
            "rag has been retired (MoonLadderStudios/MoonMind#4103): MoonMind no "
            "longer provides native retrieval. Remove the rag section."
        ) from None
    return document.model_copy(update={"rag": None})


class AgentProfileAuthoringDocument(AgentProfileDocument):
    """Write contract; historical retrieval remains decodable by the base model."""

    rag: None = None

    @model_validator(mode="before")
    @classmethod
    def check_new_settings(cls, value: Any) -> dict[str, Any]:
        capture = value.get("capture") if isinstance(value, Mapping) else None
        if isinstance(capture, Mapping):
            validate_capture_settings(capture, path="capture")
        document = _without_retired_retrieval(
            AgentProfileDocument.model_validate(value)
        )
        return document.model_dump(mode="json", by_alias=True, exclude_none=True)


class ProfileCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    profile_id: str = Field(alias="profileId")
    display_name: str = Field(alias="displayName", min_length=1, max_length=255)
    description: str | None = None
    visibility: Literal["private", "workspace", "public"] = "private"
    document: AgentProfileAuthoringDocument


class GuidedProfileCreate(BaseModel):
    """Low-ceremony v2 authoring; the server fills immutable catalog refs."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    profile_id: str = Field(alias="profileId")
    display_name: str = Field(alias="displayName", min_length=1, max_length=255)
    description: str | None = None
    preset: Literal["opencode"] = "opencode"
    source_upstream_id: str | None = Field(None, alias="sourceUpstreamId")
    provider_id: str | None = Field(None, alias="providerId")
    default_model: str = Field(alias="defaultModel", min_length=1, max_length=255)
    launch_policy_ref: str = Field("omnigent-on-demand@1", alias="launchPolicyRef")
    workspace_mutation: Literal["read_only", "allowed", "checkpoint_branch"] = Field(
        "allowed", alias="workspaceMutation"
    )
    skills: list[str] = Field(default_factory=list, max_length=128)
    tools: list[str] = Field(default_factory=list, max_length=128)
    capture_stream: bool = Field(True, alias="captureStream")
    capture_evidence: bool = Field(True, alias="captureEvidence")
    continuation_checkpoint: bool = Field(True, alias="continuationCheckpoint")
    continuation_branch: bool = Field(True, alias="continuationBranch")
    publication_mode: Literal["none", "draft", "required"] = Field(
        "none", alias="publicationMode"
    )


class VersionCreate(BaseModel):
    document: AgentProfileAuthoringDocument


class CloneCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    profile_id: str = Field(alias="profileId")
    display_name: str = Field(alias="displayName", min_length=1, max_length=255)
    version: int | None = Field(None, ge=1)


class SnapshotCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    consumer_type: _CONSUMER_TYPES = Field(alias="consumerType")
    consumer_id: str = Field(alias="consumerId", min_length=1, max_length=255)
    version: int | None = Field(None, ge=1)
    overrides: dict[str, Any] = Field(default_factory=dict)


class ValidateCreate(BaseModel):
    version: int | None = Field(None, ge=1)


class SmokeCreate(BaseModel):
    version: int | None = Field(None, ge=1)


class BundleImportCreate(BaseModel):
    version: int | None = Field(None, ge=1)


def _builtin_opencode_agent(inventory: list[Any]) -> tuple[str, str] | None:
    """Resolve the registered OpenCode template by name to its live identity."""

    agent = next(
        (
            item
            for item in inventory
            if isinstance(item, dict)
            and str(item.get("name") or "").strip() == "opencode-native-ui"
        ),
        None,
    )
    upstream_id = str(
        (agent or {}).get("id") or (agent or {}).get("agent_id") or ""
    ).strip()
    upstream_version = str((agent or {}).get("version") or "").strip()
    if not upstream_id or not upstream_version:
        return None
    return upstream_id, upstream_version


def _preserve_builtin_opencode_model(
    document: dict[str, Any], active_document: dict[str, Any]
) -> dict[str, Any]:
    """Keep the bootstrap-qualified model across equivalent catalog refreshes.

    The one-action OpenCode bootstrap binds the deployment's qualified model
    into this built-in profile. Catalog synchronization owns the live harness
    and source bindings, but must not replace that model authority with the
    model-empty seed document and invalidate freshly published execution
    evidence.
    """

    active_model = active_document.get("model")
    if not isinstance(active_model, dict) or not active_model:
        return document
    preserved = dict(document)
    preserved["model"] = dict(active_model)
    return preserved


async def _default_builtin_opencode_launch_policy_refs(
    session: AsyncSession,
) -> list[str]:
    """Resolve the exact active defaults bound into a new profile version."""

    from api_service.services.omnigent_policies import OmnigentPolicyService

    service = OmnigentPolicyService(session)
    refs: list[str] = []
    for policy_id in ("omnigent-on-demand", "opencode-on-demand"):
        snapshot = await service.resolve_default_runtime_snapshot(policy_id)
        refs.append(str(snapshot["policyRef"]))
    return refs


async def ensure_builtin_opencode_agent_profile(
    *, session: AsyncSession, catalog: Any
) -> dict[str, Any] | None:
    """Seed or advance the default OpenCode profile from live authority."""

    from api_service.services.omnigent_agent_bootstrap_service import (
        OPENCODE_BUILTIN_PROFILE_ID,
        reconcile_managed_default_agent_profile,
    )
    from api_service.services.omnigent_policies import PolicyConflict, PolicyNotFound
    from moonmind.omnigent.harness_platform.agent_profile import OmnigentAgentProfileV2
    from moonmind.omnigent.harness_platform.catalog import TrustState
    from moonmind.omnigent.harness_platform.host_classes import (
        OmnigentHostClassSelector,
    )
    from moonmind.omnigent.settings import opencode_support_enabled

    harness = next(
        (item for item in catalog.snapshot.harnesses if item.id == "opencode-native"),
        None,
    )
    if harness is None:
        return None
    implementation_ref = harness.implementation.implementation_ref()
    trust = next(
        (
            item
            for item in catalog.trust_records
            if item.implementationRef == implementation_ref
        ),
        None,
    )
    if trust is None or trust.trustState not in {
        TrustState.core_trusted,
        TrustState.plugin_approved,
    }:
        return None
    inventory = list(catalog.diagnostics.get("agents", []))
    agent_identity = _builtin_opencode_agent(inventory)
    if agent_identity is None:
        return None
    upstream_id, upstream_version = agent_identity
    await synchronize_upstream_inventory(
        session,
        endpoint_ref="default",
        bridge_mode="proxy",
        inventory=[item for item in inventory if isinstance(item, dict)],
    )
    projection = await session.get(
        OmnigentUpstreamAgentProjection,
        projection_identity("default", upstream_id, upstream_version),
    )
    if projection is None:
        return None
    host_ready = True
    try:
        OmnigentHostClassSelector().select(
            harness=harness,
            omnigent_version=catalog.snapshot.omnigentVersion,
            integration_mode=harness.capabilities.integrationMode or "native-server",
            materializer_refs=["opencode-auth-json@1", "none@1"],
            requested_host_mode="on-demand",
            requested_host_class_ref=harness_registration(harness.id).hostClassRef,
        )
    except Exception:
        host_ready = False
    try:
        allowed_launch_policy_refs = (
            await _default_builtin_opencode_launch_policy_refs(session)
        )
    except (PolicyConflict, PolicyNotFound):
        # The built-in profile must never advertise stale or synthetic policy
        # authority while startup reconciliation is still materializing it.
        return None
    document = OmnigentAgentProfileV2.model_validate(
        {
            "endpointRef": "default",
            "source": {
                "kind": "upstream",
                "upstreamId": upstream_id,
                "upstreamVersion": upstream_version,
                "upstreamSnapshotDigest": _digest(dict(projection.metadata_snapshot)),
            },
            "harness": {
                "id": "opencode-native",
                "catalogRef": catalog.snapshot.catalogRef,
                "implementationRef": implementation_ref,
            },
            "credentialSlots": [
                {
                    "id": "primary-model",
                    "acceptedAuthModels": ["own-auth", "none"],
                    "acceptedProviderIds": [],
                }
            ],
            "model": {},
            "workspace": {"mutation": "allowed"},
            "skills": [],
            "tools": [],
            "capture": {"stream": True, "evidence": True},
            "continuations": {"checkpoint": True, "branch": True},
            "publish": {"mode": "none"},
            "allowedLaunchPolicyRefs": allowed_launch_policy_refs,
        }
    ).model_dump(by_alias=True, mode="json")
    profile_id = OPENCODE_BUILTIN_PROFILE_ID
    profile = await session.get(OmnigentAgentProfile, profile_id)
    existing_versions = (
        []
        if profile is None
        else list(
            (
                await session.execute(
                    select(OmnigentAgentProfileVersion).where(
                        OmnigentAgentProfileVersion.profile_id == profile_id
                    )
                )
            ).scalars()
        )
    )
    # Re-observations produce new catalogRefs because observation time and live
    # host inventory are part of the catalog identity. The active immutable
    # version can retain its binding when the canonical refresh contract proves
    # that endpoint, Omnigent build, and harness implementation are unchanged.
    if profile is not None and profile.active_version is not None:
        active = next(
            (
                item
                for item in existing_versions
                if item.version == profile.active_version
            ),
            None,
        )
        if active is not None:
            document = _preserve_builtin_opencode_model(
                document, dict(active.document or {})
            )
            harness_document = (active.document or {}).get("harness") or {}
            bound_ref = harness_document.get("catalogRef")
            if isinstance(bound_ref, str):
                bound_row = await session.get(
                    OmnigentHarnessCatalogSnapshotRecord, bound_ref
                )
                if bound_row is not None and _catalog_refresh_preserves_builtin_binding(
                    authority_payload=bound_row.snapshot_json,
                    observation=catalog.snapshot,
                    harness_id="opencode-native",
                    implementation_ref=implementation_ref,
                ):
                    # Pin only the volatile catalog binding to the active
                    # version's authority. Everything else keeps the freshly
                    # compiled content, so code-driven document changes can
                    # still advance the immutable version while identical
                    # inventory re-observations reuse it verbatim.
                    document = dict(document)
                    harness_block = dict(document.get("harness") or {})
                    harness_block["catalogRef"] = bound_ref
                    document["harness"] = harness_block
    digest = _digest(document)
    version = next((item for item in existing_versions if item.digest == digest), None)
    if profile is None:
        profile = OmnigentAgentProfile(
            profile_id=profile_id,
            display_name="OpenCode via Omnigent",
            description="Built-in OpenCode profile compiled from live Omnigent inventory.",
            owner_id=None,
            visibility="workspace",
            state="active",
            active_version=1,
        )
        session.add(profile)
    if version is None:
        next_version = max((item.version for item in existing_versions), default=0) + 1
        version = OmnigentAgentProfileVersion(
            profile_id=profile_id,
            version=next_version,
            digest=digest,
            document=document,
            upstream_snapshot=dict(projection.metadata_snapshot),
            created_by=None,
        )
        session.add(version)
        profile.active_version = next_version
    ready = bool(host_ready and opencode_support_enabled())
    version.validation_result = {
        "schemaVersion": "moonmind.omnigent-agent-profile-validation.v2",
        "ready": ready,
        "checks": [
            {"name": "catalog", "ready": True},
            {"name": "trust", "ready": True},
            {"name": "host-class", "ready": host_ready},
            {"name": "support-qualification", "ready": opencode_support_enabled()},
        ],
    }
    profile.state = "active"
    await session.commit()
    # MoonLadderStudios/MoonMind#3877: the built-in OpenCode profile is the
    # deployment's preferred managed default, so settle default authority from
    # the same live readiness evidence that just advanced this version.
    default_profile_id = await reconcile_managed_default_agent_profile(session)
    return {
        "profileId": profile_id,
        "version": version.version,
        "ready": ready,
        "defaultForRuntime": default_profile_id == profile_id,
    }


def _owns_profile(profile: Any, user: Any) -> bool:
    # Operator admission is the instance's only operator, so it owns every
    # profile, including private ones its retained account created.
    if isinstance(user, OperatorAdmission):
        return True
    return profile.owner_id == user.id


def _assert_owner(profile: OmnigentAgentProfile, user: Any) -> None:
    # Ownerless workspace profiles are bootstrap/operator-managed resources.
    # Callers have already enforced provider_profiles.write before reaching
    # lifecycle mutations.
    if profile.owner_id is None and profile.visibility == "workspace":
        return
    if not _owns_profile(profile, user) and not is_instance_operator(user):
        raise HTTPException(403, "profile owner permission required")


def _audit(
    profile_id: str,
    action: str,
    user: Any,
    *,
    version: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> OmnigentAgentProfileAuditEvent:
    return OmnigentAgentProfileAuditEvent(
        profile_id=profile_id,
        action=action,
        version=version,
        actor_id=access_user_id(user),
        metadata_json=metadata or {},
    )


def _normalized(document: AgentProfileDocument) -> dict[str, Any]:
    return document.model_dump(mode="json", by_alias=True, exclude_none=True)


def _digest(document: dict[str, Any]) -> str:
    encoded = json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _response(
    profile: OmnigentAgentProfile, versions: list[OmnigentAgentProfileVersion]
) -> dict[str, Any]:
    return {
        "profileId": profile.profile_id,
        "displayName": profile.display_name,
        "description": profile.description,
        "visibility": profile.visibility,
        "state": profile.state,
        "activeVersion": profile.active_version,
        "defaultForRuntime": profile.default_for_runtime,
        "versions": [
            {
                "version": v.version,
                "digest": v.digest,
                "document": v.document,
                "parentVersion": v.parent_version,
                "clonedFromProfileId": v.cloned_from_profile_id,
                "clonedFromVersion": v.cloned_from_version,
                "upstreamSnapshot": v.upstream_snapshot,
                "validationResult": v.validation_result,
                "rolloutMetadata": getattr(v, "rollout_metadata", None),
                "createdAt": v.created_at,
            }
            for v in versions
        ],
    }


async def _load(
    session: AsyncSession, profile_id: str
) -> tuple[OmnigentAgentProfile, list[OmnigentAgentProfileVersion]]:
    profile = await session.get(OmnigentAgentProfile, profile_id)
    if not profile:
        raise HTTPException(404, "agent profile not found")
    versions = list(
        (
            await session.execute(
                select(OmnigentAgentProfileVersion)
                .where(OmnigentAgentProfileVersion.profile_id == profile_id)
                .order_by(OmnigentAgentProfileVersion.version.desc())
            )
        ).scalars()
    )
    return profile, versions


async def _refresh_upstream_projection(
    session: AsyncSession,
    *,
    config: OmnigentBridgeConfig,
    proxy: OmnigentBridgeSessionProxy | None,
) -> None:
    facade = proxy
    if facade is None:
        raise HTTPException(503, "Omnigent inventory bridge is unavailable")
    try:
        inventory = await facade.list_agents()
    except OmnigentBridgeError as exc:
        raise HTTPException(
            409, f"could not refresh upstream inventory: {exc}"
        ) from exc
    await synchronize_upstream_inventory(
        session,
        endpoint_ref="default",
        bridge_mode=str(config.host_protocol_mode),
        inventory=inventory,
    )


def _bridge_refresh(
    session: AsyncSession,
    *,
    config: OmnigentBridgeConfig,
    proxy: OmnigentBridgeSessionProxy | None,
):
    """Bind the upstream-projection refresh to the readiness-check core."""

    async def _refresh() -> None:
        await _refresh_upstream_projection(
            session, config=config, proxy=proxy
        )

    return _refresh


def _artifact_bundle_reader(
    artifact_service: TemporalArtifactService, *, access: ArtifactAccessContext
):
    """Bind artifact-boundary bundle reads to the readiness-check core."""

    async def _read(artifact_id: str) -> bytes:
        _stored_artifact, bundle_bytes = await artifact_service.read(
            artifact_id=artifact_id, access=access
        )
        return bundle_bytes

    return _read


@router.get("")
async def list_profiles(
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
) -> list[dict[str, Any]]:
    profiles = list(
        (
            await session.execute(
                select(OmnigentAgentProfile).order_by(OmnigentAgentProfile.display_name)
            )
        ).scalars()
    )
    visible_profiles = [
        profile
        for profile in profiles
        if profile.visibility != "private" or _owns_profile(profile, current_user)
    ]
    visible_ids = [profile.profile_id for profile in visible_profiles]
    versions_by_profile: dict[str, list[OmnigentAgentProfileVersion]] = {
        profile_id: [] for profile_id in visible_ids
    }
    if visible_ids:
        versions = list(
            (
                await session.execute(
                    select(OmnigentAgentProfileVersion)
                    .where(OmnigentAgentProfileVersion.profile_id.in_(visible_ids))
                    .order_by(
                        OmnigentAgentProfileVersion.profile_id,
                        OmnigentAgentProfileVersion.version.desc(),
                    )
                )
            ).scalars()
        )
        for version in versions:
            versions_by_profile[version.profile_id].append(version)
    return [
        _response(profile, versions_by_profile[profile.profile_id])
        for profile in visible_profiles
    ]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_profile(
    body: ProfileCreate,
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
) -> dict[str, Any]:
    if not _ID.fullmatch(body.profile_id):
        raise HTTPException(422, "profileId must be a stable lowercase identifier")
    if await session.get(OmnigentAgentProfile, body.profile_id):
        raise HTTPException(409, "agent profile already exists")
    document = _normalized(body.document)
    profile = OmnigentAgentProfile(
        profile_id=body.profile_id,
        display_name=body.display_name,
        description=body.description,
        owner_id=access_user_id(current_user),
        visibility=body.visibility,
    )
    version = OmnigentAgentProfileVersion(
        profile_id=body.profile_id,
        version=1,
        digest=_digest(document),
        document=document,
        created_by=access_user_id(current_user),
    )
    session.add_all(
        [profile, version, _audit(body.profile_id, "created", current_user, version=1)]
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(409, "agent profile already exists") from exc
    await session.refresh(version)
    return _response(profile, [version])


@router.post("/guided", status_code=status.HTTP_201_CREATED)
async def create_guided_profile(
    body: GuidedProfileCreate,
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
) -> dict[str, Any]:
    """Create an activated v2 profile from live catalog authority."""

    from moonmind.omnigent.harness_platform.agent_profile import OmnigentAgentProfileV2
    from moonmind.omnigent.harness_platform.catalog import (
        TrustState,
        assert_catalog_fresh,
    )
    from moonmind.omnigent.harness_platform.catalog_service import (
        DbHarnessCatalogRepository,
    )
    from moonmind.omnigent.harness_platform.host_classes import (
        OmnigentHostClassSelector,
        get_launch_policy,
    )
    from moonmind.omnigent.settings import (
        generic_host_enabled,
        opencode_support_enabled,
    )

    if not _ID.fullmatch(body.profile_id):
        raise HTTPException(422, "profileId must be a stable lowercase identifier")
    if await session.get(OmnigentAgentProfile, body.profile_id):
        raise HTTPException(409, "agent profile already exists")
    if not generic_host_enabled():
        raise HTTPException(409, "generic_realizer_not_ready")

    preset = {
        "opencode": {
            "harnessId": "opencode-native",
            "upstreamId": "opencode-native-ui",
            "providerId": "opencode-go",
            "authModel": "own-auth",
            "materializerRef": "opencode-auth-json@1",
        },
    }[body.preset]
    if body.preset == "opencode" and not opencode_support_enabled():
        raise HTTPException(409, "opencode_support_not_qualified")
    from api_service.db.base import async_session_maker

    repository = DbHarnessCatalogRepository(async_session_maker)
    catalog = await repository.latest("default")
    if catalog is None:
        raise HTTPException(409, "harness_catalog_not_synchronized")
    try:
        assert_catalog_fresh(catalog.snapshot)
    except Exception as exc:
        raise HTTPException(409, "harness_catalog_stale") from exc
    harness = next(
        (item for item in catalog.snapshot.harnesses if item.id == preset["harnessId"]),
        None,
    )
    if harness is None:
        raise HTTPException(409, "selected_harness_not_discovered")
    implementation_ref = harness.implementation.implementation_ref()
    trust = next(
        (
            item
            for item in catalog.trust_records
            if item.implementationRef == implementation_ref
        ),
        None,
    )
    if trust is None or trust.trustState not in {
        TrustState.core_trusted,
        TrustState.plugin_approved,
    }:
        raise HTTPException(409, "selected_harness_not_trusted")
    policy = get_launch_policy(body.launch_policy_ref)
    try:
        OmnigentHostClassSelector().select(
            harness=harness,
            omnigent_version=catalog.snapshot.omnigentVersion,
            integration_mode=harness.capabilities.integrationMode or "native-server",
            materializer_refs=[str(preset["materializerRef"])],
            requested_host_mode=policy.hostMode,
            requested_host_class_ref=harness_registration(harness.id).hostClassRef,
        )
    except Exception as exc:
        raise HTTPException(409, "selected_harness_host_class_unavailable") from exc

    upstream_id = body.source_upstream_id or str(preset["upstreamId"])
    agents = catalog.diagnostics.get("agents", [])
    agent = next(
        (
            item
            for item in agents
            if isinstance(item, dict)
            and str(item.get("id") or item.get("agent_id") or "") == upstream_id
        ),
        None,
    )
    if agent is None:
        raise HTTPException(409, "selected_upstream_agent_not_discovered")
    upstream_version = str(agent.get("version") or "").strip()
    if not upstream_version:
        raise HTTPException(409, "selected_upstream_agent_version_missing")
    await synchronize_upstream_inventory(
        session,
        endpoint_ref="default",
        bridge_mode="proxy",
        inventory=[item for item in agents if isinstance(item, dict)],
    )
    projection = await session.get(
        OmnigentUpstreamAgentProjection,
        projection_identity("default", upstream_id, upstream_version),
    )
    if projection is None or not projection.available:
        raise HTTPException(409, "selected_upstream_agent_projection_unavailable")
    source_digest = _digest(dict(projection.metadata_snapshot))
    provider_id = body.provider_id or str(preset["providerId"])
    document = OmnigentAgentProfileV2.model_validate(
        {
            "endpointRef": "default",
            "source": {
                "kind": "upstream",
                "upstreamId": upstream_id,
                "upstreamVersion": upstream_version,
                "upstreamSnapshotDigest": source_digest,
            },
            "harness": {
                "id": harness.id,
                "catalogRef": catalog.snapshot.catalogRef,
                "implementationRef": implementation_ref,
            },
            "credentialSlots": [
                {
                    "id": "primary-model",
                    "acceptedAuthModels": [preset["authModel"]],
                    "acceptedProviderIds": [provider_id],
                }
            ],
            "model": {"qualifiedId": body.default_model},
            "workspace": {"mutation": body.workspace_mutation},
            "skills": body.skills,
            "tools": body.tools,
            "capture": {
                "stream": body.capture_stream,
                "evidence": body.capture_evidence,
            },
            "continuations": {
                "checkpoint": body.continuation_checkpoint,
                "branch": body.continuation_branch,
            },
            "publish": {"mode": body.publication_mode},
            "allowedLaunchPolicyRefs": [body.launch_policy_ref],
        }
    ).model_dump(by_alias=True, mode="json")
    profile = OmnigentAgentProfile(
        profile_id=body.profile_id,
        display_name=body.display_name,
        description=body.description,
        owner_id=access_user_id(current_user),
        visibility="private",
        state="active",
        active_version=1,
    )
    version = OmnigentAgentProfileVersion(
        profile_id=body.profile_id,
        version=1,
        digest=_digest(document),
        document=document,
        upstream_snapshot=dict(projection.metadata_snapshot),
        validation_result={
            "schemaVersion": "moonmind.omnigent-agent-profile-validation.v2",
            "ready": True,
            "checks": [
                {"name": "catalog", "ready": True},
                {"name": "trust", "ready": True},
                {"name": "host-class", "ready": True},
                {"name": "upstream-source", "ready": True},
            ],
        },
        created_by=access_user_id(current_user),
    )
    session.add_all(
        [
            profile,
            version,
            _audit(body.profile_id, "guided_v2_created", current_user, version=1),
        ]
    )
    await session.commit()
    await session.refresh(version)
    return _response(profile, [version])


@router.get("/{profile_id}")
async def get_profile(
    profile_id: str,
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
) -> dict[str, Any]:
    profile, versions = await _load(session, profile_id)
    if profile.visibility == "private" and not _owns_profile(profile, current_user):
        raise HTTPException(404, "agent profile not found")
    return _response(profile, versions)


@router.post("/{profile_id}/versions", status_code=status.HTTP_201_CREATED)
async def create_version(
    profile_id: str,
    body: VersionCreate,
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
) -> dict[str, Any]:
    profile, versions = await _load(session, profile_id)
    _assert_owner(profile, current_user)
    document = _normalized(body.document)
    digest = _digest(document)
    if any(v.digest == digest for v in versions):
        raise HTTPException(409, "identical immutable version already exists")
    await session.execute(
        select(OmnigentAgentProfile.profile_id)
        .where(OmnigentAgentProfile.profile_id == profile_id)
        .with_for_update()
    )
    latest_number = int(
        (
            await session.scalar(
                select(func.max(OmnigentAgentProfileVersion.version)).where(
                    OmnigentAgentProfileVersion.profile_id == profile_id
                )
            )
        )
        or 0
    )
    number = latest_number + 1
    version = OmnigentAgentProfileVersion(
        profile_id=profile_id,
        version=number,
        digest=digest,
        document=document,
        parent_version=latest_number or None,
        created_by=access_user_id(current_user),
    )
    session.add_all(
        [version, _audit(profile_id, "version_created", current_user, version=number)]
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(409, "concurrent or identical immutable version") from exc
    await session.refresh(version)
    return _response(profile, [version])


@router.post("/{profile_id}/clone", status_code=status.HTTP_201_CREATED)
async def clone_profile(
    profile_id: str,
    body: CloneCreate,
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
) -> dict[str, Any]:
    source, versions = await _load(session, profile_id)
    if source.visibility == "private" and not _owns_profile(source, current_user):
        raise HTTPException(404, "agent profile not found")
    if not _ID.fullmatch(body.profile_id):
        raise HTTPException(422, "profileId must be a stable lowercase identifier")
    target = next(
        (v for v in versions if v.version == (body.version or source.active_version)),
        None,
    )
    if target is None:
        raise HTTPException(409, "source profile has no selected version")
    if await session.get(OmnigentAgentProfile, body.profile_id):
        raise HTTPException(409, "agent profile already exists")
    profile = OmnigentAgentProfile(
        profile_id=body.profile_id,
        display_name=body.display_name,
        description=source.description,
        owner_id=access_user_id(current_user),
        visibility="private",
    )
    document = without_retired_profile_sections(target.document)
    version = OmnigentAgentProfileVersion(
        profile_id=body.profile_id,
        version=1,
        digest=_digest(document),
        document=document,
        cloned_from_profile_id=profile_id,
        cloned_from_version=target.version,
        created_by=access_user_id(current_user),
    )
    session.add_all(
        [
            profile,
            version,
            _audit(
                body.profile_id,
                "cloned",
                current_user,
                version=1,
                metadata={
                    "sourceProfileId": profile_id,
                    "sourceVersion": target.version,
                },
            ),
        ]
    )
    await session.commit()
    return _response(profile, [version])


@router.post("/{profile_id}/activate/{version}")
async def activate(
    profile_id: str,
    version: int,
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
) -> dict[str, Any]:
    profile, versions = await _load(session, profile_id)
    _assert_owner(profile, current_user)
    target = next((v for v in versions if v.version == version), None)
    if not target:
        raise HTTPException(404, "profile version not found")
    if (
        not target.validation_result
        or target.validation_result.get("ready") is not True
    ):
        raise HTTPException(
            409, "profile version must pass validation before activation"
        )
    profile.active_version = version
    profile.state = "active"
    session.add(_audit(profile_id, "activated", current_user, version=version))
    await session.commit()
    return _response(profile, versions)


@router.post("/{profile_id}/validate")
async def validate_profile(
    profile_id: str,
    body: ValidateCreate,
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
    artifact_service: TemporalArtifactService = Depends(_get_temporal_artifact_service),
    bridge_config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    bridge_proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    *,
    access: ArtifactAccessContext = Depends(get_artifact_access),
) -> dict[str, Any]:
    """Perform bounded, credential-free readiness validation before activation."""
    profile, versions = await _load(session, profile_id)
    _assert_owner(profile, current_user)
    target_number = (
        body.version
        or profile.active_version
        or (versions[0].version if versions else None)
    )
    target = next((v for v in versions if v.version == target_number), None)
    if target is None:
        raise HTTPException(404, "profile version not found")
    outcome = await run_profile_readiness_checks(
        session,
        document=target.document,
        refresh_upstream=_bridge_refresh(
            session,
            config=bridge_config,
            proxy=bridge_proxy,
        ),
        read_bundle_bytes=_artifact_bundle_reader(artifact_service, access=access),
    )
    target.upstream_snapshot = outcome.upstream_snapshot
    validation_schema = (
        "moonmind.omnigent-agent-profile-validation.v2"
        if target.document.get("schemaVersion") == "moonmind.omnigent-agent-profile.v2"
        else "moonmind.omnigent-agent-profile-validation.v1"
    )
    target.validation_result = {
        "schemaVersion": validation_schema,
        "ready": outcome.ready,
        "checks": outcome.checks,
    }
    session.add(
        _audit(
            profile_id,
            "validated",
            current_user,
            version=target.version,
            metadata={"ready": outcome.ready},
        )
    )
    await session.commit()
    return target.validation_result


@router.post("/{profile_id}/smoke")
async def smoke_validate_profile(
    profile_id: str,
    body: SmokeCreate,
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
    artifact_service: TemporalArtifactService = Depends(_get_temporal_artifact_service),
    bridge_config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    bridge_proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    *,
    access: ArtifactAccessContext = Depends(get_artifact_access),
) -> dict[str, Any]:
    """Run an operator-triggered bounded smoke preflight (Sec 7).

    Reuses the shared readiness checks, adds the strongest *safe* session-start
    capability probe (bridge reachability, never a real launch), bounds the
    whole preflight by a time budget, secret-scans diagnostics, and guarantees
    release of any validation-owned lease. A pass is readiness evidence, not a
    workflow-success guarantee, so it never mutates the version's activation
    validation result.
    """
    profile, versions = await _load(session, profile_id)
    _assert_owner(profile, current_user)
    target_number = (
        body.version
        or profile.active_version
        or (versions[0].version if versions else None)
    )
    target = next((v for v in versions if v.version == target_number), None)
    if target is None:
        raise HTTPException(404, "profile version not found")

    facade = bridge_proxy
    diagnostics: list[str] = []

    async def _preflight():
        return await run_profile_readiness_checks(
            session,
            document=target.document,
            refresh_upstream=_bridge_refresh(
                session,
                config=bridge_config,
                proxy=bridge_proxy,
            ),
            read_bundle_bytes=_artifact_bundle_reader(artifact_service, access=access),
        )

    async def _session_start_probe() -> dict[str, Any]:
        # Strongest safe session-start capability: prove the endpoint can be
        # reached to enumerate hosts without launching a real agent session.
        if facade is None:
            return {"ready": False, "reason": "Omnigent bridge is unavailable"}
        try:
            await facade.list_hosts()
            return {"ready": True, "reason": None}
        except OmnigentBridgeError as exc:
            diagnostics.append(f"session-start probe failed: {exc}")
            return {
                "ready": False,
                "reason": "bridge endpoint is not reachable for a session-start check",
            }

    result = await run_smoke_validation(
        preflight=_preflight,
        session_start_probe=_session_start_probe,
        cleanup=None,  # reachability probe creates no durable session or lease
        diagnostics=diagnostics,
        timeout_seconds=DEFAULT_SMOKE_TIMEOUT_SECONDS,
        profile_id=profile_id,
        version=target.version,
    )
    session.add(
        _audit(
            profile_id,
            "smoke_validated",
            current_user,
            version=target.version,
            metadata={
                "ready": result["ready"],
                "timedOut": result["timedOut"],
                "durationMs": result["durationMs"],
                "checks": [
                    {"name": check["name"], "ready": check["ready"]}
                    for check in result["checks"]
                ],
            },
        )
    )
    await session.commit()
    return result


@router.post("/{profile_id}/import-bundle")
async def import_profile_bundle(
    profile_id: str,
    body: BundleImportCreate,
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
    artifact_service: TemporalArtifactService = Depends(_get_temporal_artifact_service),
    bridge_config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    bridge_proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
    *,
    access: ArtifactAccessContext = Depends(get_artifact_access),
) -> dict[str, Any]:
    """Publish one validated immutable bundle through the authorized facade."""

    profile, versions = await _load(session, profile_id)
    _assert_owner(profile, current_user)
    target_number = (
        body.version
        or profile.active_version
        or (versions[0].version if versions else None)
    )
    target = next((v for v in versions if v.version == target_number), None)
    if target is None:
        raise HTTPException(404, "profile version not found")
    source = target.document.get("source", {})
    artifact_ref = str(source.get("bundleArtifactRef") or "")
    if not artifact_ref:
        raise HTTPException(409, "profile version is not artifact-backed")
    if target.document.get("endpointRef") != "default":
        raise HTTPException(
            409, "profile endpoint is outside the configured bridge scope"
        )
    if (
        bridge_config.host_protocol_mode != "proxy"
        or target.document.get("bridgeMode") != "proxy"
        or bridge_proxy is None
    ):
        raise HTTPException(
            409, "bundle import requires the authorized proxy bridge mode"
        )
    if (
        not target.validation_result
        or target.validation_result.get("ready") is not True
    ):
        raise HTTPException(
            409, "profile version must pass validation before bundle import"
        )

    existing_import = (target.rollout_metadata or {}).get("bundleImport") or {}
    if existing_import.get("status") == "succeeded":
        return existing_import
    if existing_import.get("status") == "publishing":
        raise HTTPException(
            409,
            "bundle import is already reserved; reconcile its audit evidence before retrying",
        )
    operation_key = f"{profile_id}@{target.version}:{source['bundleDigest']}"
    reservation = {
        "schemaVersion": "moonmind.omnigent-agent-bundle-import.v1",
        "status": "publishing",
        "idempotencyKey": operation_key,
    }
    target.rollout_metadata = {
        **(target.rollout_metadata or {}),
        "bundleImport": reservation,
    }
    session.add(
        _audit(
            profile_id,
            "bundle_import_reserved",
            current_user,
            version=target.version,
            metadata=reservation,
        )
    )
    await session.commit()

    artifact_id = artifact_ref.removeprefix("artifact:")
    stored_artifact, bundle_bytes = await artifact_service.read(
        artifact_id=artifact_id, access=access
    )
    filename = f"{profile_id}-v{target.version}.bundle"
    try:
        result = await publish_validated_agent_bundle(
            data=bundle_bytes,
            content_type=str(
                stored_artifact.content_type or "application/octet-stream"
            ),
            expected_digest=str(source["bundleDigest"]),
            filename=filename,
            publish=bridge_proxy.import_agent_bundle,
        )
    except (BundleValidationError, OmnigentBridgeError) as exc:
        failure = {
            "schemaVersion": "moonmind.omnigent-agent-bundle-import.v1",
            "status": "failed",
            "failureClass": (
                exc.failure_class
                if isinstance(exc, OmnigentBridgeError)
                else "validation_error"
            ),
        }
        target.rollout_metadata = {
            **(target.rollout_metadata or {}),
            "bundleImport": failure,
        }
        session.add(
            _audit(
                profile_id,
                "bundle_import_failed",
                current_user,
                version=target.version,
                metadata=failure,
            )
        )
        await session.commit()
        raise HTTPException(
            409 if isinstance(exc, BundleValidationError) else 502,
            "bundle import failed; see profile audit evidence",
        ) from exc

    result = {**result, "idempotencyKey": operation_key}
    target.rollout_metadata = {
        **(target.rollout_metadata or {}),
        "bundleImport": result,
    }
    session.add(
        _audit(
            profile_id,
            "bundle_imported",
            current_user,
            version=target.version,
            metadata=result,
        )
    )
    await session.commit()
    return result


@router.post("/{profile_id}/default")
async def make_default(
    profile_id: str,
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
) -> dict[str, Any]:
    profile, versions = await _load(session, profile_id)
    _assert_owner(profile, current_user)
    if profile.state != "active" or profile.active_version is None:
        raise HTTPException(409, "only an active validated profile can be default")
    await session.execute(
        update(OmnigentAgentProfile).values(default_for_runtime=False)
    )
    profile.default_for_runtime = True
    session.add(
        _audit(profile_id, "made_default", current_user, version=profile.active_version)
    )
    await session.commit()
    return _response(profile, versions)


@router.get("/{profile_id}/audit")
async def audit_history(
    profile_id: str,
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
) -> list[dict[str, Any]]:
    profile, _ = await _load(session, profile_id)
    if profile.visibility == "private" and not _owns_profile(profile, current_user):
        raise HTTPException(404, "agent profile not found")
    rows = list(
        (
            await session.execute(
                select(OmnigentAgentProfileAuditEvent)
                .where(OmnigentAgentProfileAuditEvent.profile_id == profile_id)
                .order_by(OmnigentAgentProfileAuditEvent.created_at.desc())
            )
        ).scalars()
    )
    return [
        {
            "action": row.action,
            "version": row.version,
            "actorId": row.actor_id,
            "metadata": row.metadata_json,
            "createdAt": row.created_at,
        }
        for row in rows
    ]


#: Consumers of a profile that are a run or a branch of one.
_RUN_CONSUMER_TYPES = frozenset({"workflow", "remediation", "checkpoint"})


async def _consumer_run(session: AsyncSession, consumer: Any) -> str | None:
    """The run a profile consumer belongs to."""

    if consumer.consumer_type != "checkpoint":
        return consumer.consumer_id
    branch = await session.get(WorkflowCheckpointBranch, consumer.consumer_id)
    return branch.workflow_id if branch is not None else None


@router.get("/{profile_id}/usage")
async def profile_usage(
    profile_id: str,
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
) -> list[dict[str, Any]]:
    profile, _ = await _load(session, profile_id)
    if profile.visibility == "private" and not _owns_profile(profile, current_user):
        raise HTTPException(404, "agent profile not found")
    rows = list(
        (
            await session.execute(
                select(OmnigentAgentProfileUsage).where(
                    OmnigentAgentProfileUsage.profile_id == profile_id
                )
            )
        ).scalars()
    )
    # Agent profiles are shared; the schedules and runs using one are their
    # owners' own.
    own_schedules = {
        str(schedule_id)
        for schedule_id in await session.scalars(
            select(RecurringWorkflowDefinition.id).where(
                RecurringWorkflowDefinition.owner_id == admitted_owner_id(current_user)
            )
        )
    }

    async def visible(row: OmnigentAgentProfileUsage) -> bool:
        if row.consumer_type == "schedule":
            return row.consumer_id in own_schedules
        return row.consumer_type not in _RUN_CONSUMER_TYPES or await owns_run(
            current_user, await _consumer_run(session, row)
        )

    return [
        {
            "consumerType": row.consumer_type,
            "consumerId": row.consumer_id,
            "version": row.version,
            "digest": row.digest,
            "createdAt": row.created_at,
        }
        for row in rows
        if await visible(row)
    ]


@router.post("/{profile_id}/snapshot", status_code=status.HTTP_201_CREATED)
async def resolve_snapshot(
    profile_id: str,
    body: SnapshotCreate,
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
    bridge_config: OmnigentBridgeConfig = Depends(_require_bridge_enabled),
    bridge_proxy: OmnigentBridgeSessionProxy | None = Depends(_get_bridge_proxy),
) -> dict[str, Any]:
    """Resolve and persist the exact immutable selection at an authoring boundary."""
    profile, versions = await _load(session, profile_id)
    if profile.visibility == "private" and not _owns_profile(profile, current_user):
        raise HTTPException(404, "agent profile not found")
    if body.consumer_type == "schedule":
        # A snapshot pins the schedule's provider profile, so only its owner
        # may read or write one. A missing schedule is refused the same way.
        try:
            schedule = await session.get(
                RecurringWorkflowDefinition, UUID(str(body.consumer_id))
            )
        except ValueError:
            schedule = None
        if schedule is None or schedule.owner_id != admitted_owner_id(current_user):
            raise HTTPException(403, "consumer ownership could not be verified")
    # A run's snapshot pins its owner's provider profile in the same way.
    if (
        body.consumer_type in _RUN_CONSUMER_TYPES
        and isinstance(current_user, OperatorAdmission)
        and not await owns_run(current_user, await _consumer_run(session, body))
    ):
        raise HTTPException(403, "consumer ownership could not be verified")
    if not is_instance_operator(current_user):
        authorized = body.consumer_type == "schedule"
        if body.consumer_type in {"workflow", "remediation"}:
            consumer = await session.get(
                TemporalExecutionCanonicalRecord, body.consumer_id
            )
            authorized = consumer is not None and consumer.owner_id == str(
                current_user.id
            )
        elif body.consumer_type == "checkpoint":
            consumer = await session.get(WorkflowCheckpointBranch, body.consumer_id)
            if consumer is not None:
                workflow = await session.get(
                    TemporalExecutionCanonicalRecord, consumer.workflow_id
                )
                authorized = workflow is not None and workflow.owner_id == str(
                    current_user.id
                )
        elif body.consumer_type == "smoke":
            authorized = (
                profile.owner_id == current_user.id and body.consumer_id == profile_id
            )
        if not authorized:
            raise HTTPException(403, "consumer ownership could not be verified")
    existing = await session.scalar(
        select(OmnigentAgentProfileUsage).where(
            OmnigentAgentProfileUsage.consumer_type == body.consumer_type,
            OmnigentAgentProfileUsage.consumer_id == body.consumer_id,
        )
    )
    if existing is not None:
        if existing.profile_id != profile_id:
            raise HTTPException(
                409, "consumer already has an immutable profile snapshot"
            )
        return existing.effective_snapshot
    if profile.state != "active":
        raise HTTPException(409, "agent profile is not active")
    target_number = body.version or profile.active_version
    target = next((v for v in versions if v.version == target_number), None)
    if (
        target is None
        or not target.validation_result
        or target.validation_result.get("ready") is not True
    ):
        raise HTTPException(409, "selected profile version is not launch ready")
    source = target.document["source"]
    projection = None
    if source.get("upstreamId"):
        await _refresh_upstream_projection(
            session,
            config=bridge_config,
            proxy=bridge_proxy,
        )
        projection_id = projection_identity(
            target.document["endpointRef"],
            source["upstreamId"],
            source.get("upstreamVersion"),
        )
        projection = await session.get(OmnigentUpstreamAgentProjection, projection_id)
        upstream_readiness = projection_readiness(
            projection,
            bridge_mode=target.document["bridgeMode"],
            harness=target.document["harness"],
            required_capabilities=target.document.get("requiredCapabilities", []),
        )
        if not upstream_readiness["ready"]:
            raise HTTPException(
                409,
                readiness_actionable_detail(
                    upstream_readiness,
                    profile_id=profile.profile_id,
                    version=target.version,
                    endpoint_ref=str(target.document.get("endpointRef") or ""),
                    upstream_id=str(source.get("upstreamId") or ""),
                    upstream_version=source.get("upstreamVersion"),
                ),
            )
    overrides = without_retired_retrieval_override(body.overrides)
    allowed_overrides = {"model", "capture", "publish"}
    rejected = set(overrides) - allowed_overrides
    if rejected:
        raise HTTPException(
            422, f"unsupported profile overrides: {', '.join(sorted(rejected))}"
        )
    effective = json.loads(json.dumps(target.document))
    if "capture" in overrides:
        overrides["capture"] = validated_capture_overrides(
            profile=effective.get("capture") or {}, overrides=overrides["capture"]
        )
    for key, value in overrides.items():
        if not isinstance(value, dict):
            raise HTTPException(422, f"{key} override must be an object")
        effective[key] = {**effective.get(key, {}), **value}
    try:
        effective = _normalized(AgentProfileDocument.model_validate(effective))
    except ValueError as exc:
        raise HTTPException(422, f"invalid profile overrides: {exc}") from exc
    requirements = effective["providerRequirements"]
    providers = list(
        (
            await session.execute(
                select(ManagedAgentProviderProfile).where(
                    ManagedAgentProviderProfile.owner_id == await current_owner_id()
                )
            )
        ).scalars()
    )
    compatible_provider = any(
        row.enabled
        and row.runtime_id == requirements["runtimeId"]
        and row.credential_source.value == requirements["credentialSource"]
        and row.runtime_materialization_mode.value
        == requirements["materializationMode"]
        and (
            not requirements.get("providerIds")
            or row.provider_id in requirements["providerIds"]
        )
        for row in providers
    )
    if not compatible_provider:
        raise HTTPException(409, "no enabled compatible Provider Profile")
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": profile_id,
        "version": target.version,
        "digest": target.digest,
        "document": effective,
        "upstreamSnapshot": (
            projection.metadata_snapshot if projection else target.upstream_snapshot
        ),
        "validationResult": target.validation_result,
    }
    usage = OmnigentAgentProfileUsage(
        consumer_type=body.consumer_type,
        consumer_id=body.consumer_id,
        profile_id=profile_id,
        version=target.version,
        digest=target.digest,
        effective_snapshot=snapshot,
    )
    session.add(usage)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        existing = await session.scalar(
            select(OmnigentAgentProfileUsage).where(
                OmnigentAgentProfileUsage.consumer_type == body.consumer_type,
                OmnigentAgentProfileUsage.consumer_id == body.consumer_id,
            )
        )
        if existing:
            return existing.effective_snapshot
        raise HTTPException(
            409, "consumer already has an immutable profile snapshot"
        ) from exc
    return snapshot


@router.delete("/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_profile(
    profile_id: str,
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
) -> None:
    profile, _ = await _load(session, profile_id)
    _assert_owner(profile, current_user)
    usage_count = int(
        await session.scalar(
            select(func.count())
            .select_from(OmnigentAgentProfileUsage)
            .where(OmnigentAgentProfileUsage.profile_id == profile_id)
        )
        or 0
    )
    if usage_count or profile.state != "draft":
        raise HTTPException(409, "only unused draft profiles can be deleted")
    await session.execute(
        delete(OmnigentAgentProfileAuditEvent).where(
            OmnigentAgentProfileAuditEvent.profile_id == profile_id
        )
    )
    await session.execute(
        delete(OmnigentAgentProfileVersion).where(
            OmnigentAgentProfileVersion.profile_id == profile_id
        )
    )
    await session.delete(profile)
    await session.commit()


@router.post("/{profile_id}/{action}")
async def lifecycle(
    profile_id: str,
    action: Literal["disable", "deprecate"],
    session: AsyncSession = Depends(get_async_session),
    current_user: Any = Depends(get_instance_access),
) -> dict[str, Any]:
    profile, versions = await _load(session, profile_id)
    _assert_owner(profile, current_user)
    profile.state = "disabled" if action == "disable" else "deprecated"
    profile.default_for_runtime = False
    session.add(
        _audit(profile_id, action + "d", current_user, version=profile.active_version)
    )
    await session.commit()
    return _response(profile, versions)
