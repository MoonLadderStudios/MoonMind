"""Typed failure taxonomy for Omnigent Harness Platform.

Section 30 of the design enumerates low-cardinality codes. Each code maps to
an actionable remediation. Diagnostics never parse vendor log text as authority.
"""

from __future__ import annotations

from enum import StrEnum


class HarnessPlatformFailure(StrEnum):
    OMNIGENT_HARNESS_CATALOG_UNAVAILABLE = "OMNIGENT_HARNESS_CATALOG_UNAVAILABLE"
    OMNIGENT_HARNESS_CATALOG_STALE = "OMNIGENT_HARNESS_CATALOG_STALE"
    OMNIGENT_HARNESS_UNKNOWN = "OMNIGENT_HARNESS_UNKNOWN"
    OMNIGENT_HARNESS_UNTRUSTED = "OMNIGENT_HARNESS_UNTRUSTED"
    OMNIGENT_HARNESS_BUILD_MISMATCH = "OMNIGENT_HARNESS_BUILD_MISMATCH"
    OMNIGENT_VENDOR_RUNTIME_MISMATCH = "OMNIGENT_VENDOR_RUNTIME_MISMATCH"
    OMNIGENT_RUNTIME_PACK_MISMATCH = "OMNIGENT_RUNTIME_PACK_MISMATCH"
    OMNIGENT_AGENT_PROFILE_INVALID = "OMNIGENT_AGENT_PROFILE_INVALID"
    OMNIGENT_AGENT_SOURCE_UNAVAILABLE = "OMNIGENT_AGENT_SOURCE_UNAVAILABLE"
    OMNIGENT_AGENT_IDENTITY_UNAVAILABLE = "OMNIGENT_AGENT_IDENTITY_UNAVAILABLE"
    OMNIGENT_AGENT_BUNDLE_IDENTITY_CONFLICT = "OMNIGENT_AGENT_BUNDLE_IDENTITY_CONFLICT"
    OMNIGENT_SKILL_SNAPSHOT_UNAVAILABLE = "OMNIGENT_SKILL_SNAPSHOT_UNAVAILABLE"
    OMNIGENT_SKILL_DELIVERY_MISMATCH = "OMNIGENT_SKILL_DELIVERY_MISMATCH"
    OMNIGENT_CAPABILITY_REQUIRED_UNSUPPORTED = (
        "OMNIGENT_CAPABILITY_REQUIRED_UNSUPPORTED"
    )
    OMNIGENT_CAPABILITY_REQUIRED_UNKNOWN = "OMNIGENT_CAPABILITY_REQUIRED_UNKNOWN"
    OMNIGENT_EXACT_HOST_CAPABILITY_MISMATCH = "OMNIGENT_EXACT_HOST_CAPABILITY_MISMATCH"
    # An external service a required capability depends on (for example the
    # GitHub API under a rate limit) stayed unavailable before any provider
    # session existed. Nothing ran, so a fresh Step Execution is safe.
    OMNIGENT_EXTERNAL_SERVICE_UNAVAILABLE = "OMNIGENT_EXTERNAL_SERVICE_UNAVAILABLE"
    OMNIGENT_CREDENTIAL_BINDING_SET_CONFLICT = (
        "OMNIGENT_CREDENTIAL_BINDING_SET_CONFLICT"
    )
    OMNIGENT_CREDENTIAL_SLOT_UNBOUND = "OMNIGENT_CREDENTIAL_SLOT_UNBOUND"
    OMNIGENT_PROVIDER_PROFILE_INCOMPATIBLE = "OMNIGENT_PROVIDER_PROFILE_INCOMPATIBLE"
    OMNIGENT_PROVIDER_LEASE_UNAVAILABLE = "OMNIGENT_PROVIDER_LEASE_UNAVAILABLE"
    OMNIGENT_SECRET_RESOLUTION_FAILED = "OMNIGENT_SECRET_RESOLUTION_FAILED"
    OMNIGENT_CREDENTIAL_GENERATION_FENCED = "OMNIGENT_CREDENTIAL_GENERATION_FENCED"
    OMNIGENT_CREDENTIAL_MATERIALIZER_UNAVAILABLE = (
        "OMNIGENT_CREDENTIAL_MATERIALIZER_UNAVAILABLE"
    )
    OMNIGENT_CREDENTIAL_MATERIALIZATION_FAILED = (
        "OMNIGENT_CREDENTIAL_MATERIALIZATION_FAILED"
    )
    OMNIGENT_HOST_CLASS_UNAVAILABLE = "OMNIGENT_HOST_CLASS_UNAVAILABLE"
    # MoonLadderStudios/MoonMind#3878 invariant 7: aggregate machine
    # capacity or the bounded cold-launch rate refused this allocation.
    OMNIGENT_HOST_CAPACITY_UNAVAILABLE = "OMNIGENT_HOST_CAPACITY_UNAVAILABLE"
    OMNIGENT_HOST_LAUNCH_FAILED = "OMNIGENT_HOST_LAUNCH_FAILED"
    OMNIGENT_HOST_REGISTRATION_TIMEOUT = "OMNIGENT_HOST_REGISTRATION_TIMEOUT"
    OMNIGENT_HOST_HARNESS_NOT_READY = "OMNIGENT_HOST_HARNESS_NOT_READY"
    # The launched host is online but reports the selected harness as
    # ``needs-auth``: the materialized provider login is absent or unusable.
    OMNIGENT_HOST_HARNESS_NEEDS_AUTH = "OMNIGENT_HOST_HARNESS_NEEDS_AUTH"
    OMNIGENT_MODEL_UNAVAILABLE = "OMNIGENT_MODEL_UNAVAILABLE"
    OMNIGENT_MODEL_CONFIG_UNSUPPORTED = "OMNIGENT_MODEL_CONFIG_UNSUPPORTED"
    OMNIGENT_LAUNCH_POLICY_INCOMPATIBLE = "OMNIGENT_LAUNCH_POLICY_INCOMPATIBLE"
    OMNIGENT_EXECUTION_PLAN_CONFLICT = "OMNIGENT_EXECUTION_PLAN_CONFLICT"
    OMNIGENT_EXECUTION_PLAN_DIGEST_MISMATCH = "OMNIGENT_EXECUTION_PLAN_DIGEST_MISMATCH"
    OMNIGENT_EXECUTION_REALIZER_UNAVAILABLE = "OMNIGENT_EXECUTION_REALIZER_UNAVAILABLE"
    OMNIGENT_RUNTIME_BINDING_CONFLICT = "OMNIGENT_RUNTIME_BINDING_CONFLICT"
    OMNIGENT_CLEANUP_DEFERRED = "OMNIGENT_CLEANUP_DEFERRED"
    # Canonical cleanup completed, but nothing proves this binding's own host
    # and credentials were part of it, so recovery releases nothing.
    OMNIGENT_CLEANUP_OWNERSHIP_UNVERIFIED = "OMNIGENT_CLEANUP_OWNERSHIP_UNVERIFIED"
    # Runtime resources are released; the only copy of unsaved work stays at
    # its recovery location until a save succeeds.
    OMNIGENT_WORKSPACE_SAVE_DEFERRED = "OMNIGENT_WORKSPACE_SAVE_DEFERRED"
    OMNIGENT_GENERIC_REALIZER_NOT_READY = "OMNIGENT_GENERIC_REALIZER_NOT_READY"
    OMNIGENT_GENERIC_DISPATCH_FAILED = "OMNIGENT_GENERIC_DISPATCH_FAILED"
    OMNIGENT_WORKSPACE_SAVE_FAILED = "OMNIGENT_WORKSPACE_SAVE_FAILED"
    # Artifact storage stayed full or unreachable past its outage window. The
    # attempt's workspace was saved or kept, so only the step restarts.
    OMNIGENT_ARTIFACT_STORAGE_UNAVAILABLE = "OMNIGENT_ARTIFACT_STORAGE_UNAVAILABLE"
    OMNIGENT_CURRENT_TURN_NOT_STARTED = "OMNIGENT_CURRENT_TURN_NOT_STARTED"
    OMNIGENT_SESSION_HOST_LOST = "OMNIGENT_SESSION_HOST_LOST"
    # A workflow step asked for an approval nobody answered within its stall
    # window. A retry launches the same way and reaches the same prompt.
    OMNIGENT_APPROVAL_UNANSWERED = "OMNIGENT_APPROVAL_UNANSWERED"


class HarnessPlatformError(RuntimeError):
    """Typed platform error carrying a failure code and safe remediation."""

    def __init__(
        self,
        message: str,
        *,
        code: HarnessPlatformFailure | str,
        transient: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = str(code)
        # Set by the boundary that observed a remote outage rather than a
        # rejection; callers that own a bounded retry may wait longer for it.
        self.transient = transient


_FAILURE_REMEDIATION: dict[str, str] = {
    HarnessPlatformFailure.OMNIGENT_HARNESS_CATALOG_UNAVAILABLE: "retry_catalog_sync",
    HarnessPlatformFailure.OMNIGENT_HARNESS_CATALOG_STALE: "refresh_catalog_snapshot",
    HarnessPlatformFailure.OMNIGENT_HARNESS_UNKNOWN: "select_known_harness",
    HarnessPlatformFailure.OMNIGENT_HARNESS_UNTRUSTED: "approve_harness_implementation",
    HarnessPlatformFailure.OMNIGENT_HARNESS_BUILD_MISMATCH: "align_host_build",
    HarnessPlatformFailure.OMNIGENT_VENDOR_RUNTIME_MISMATCH: "align_vendor_runtime",
    HarnessPlatformFailure.OMNIGENT_RUNTIME_PACK_MISMATCH: "align_runtime_pack",
    HarnessPlatformFailure.OMNIGENT_AGENT_PROFILE_INVALID: "select_valid_agent_profile",
    HarnessPlatformFailure.OMNIGENT_AGENT_SOURCE_UNAVAILABLE: "refresh_agent_source",
    HarnessPlatformFailure.OMNIGENT_AGENT_IDENTITY_UNAVAILABLE: "select_valid_agent_source",
    HarnessPlatformFailure.OMNIGENT_AGENT_BUNDLE_IDENTITY_CONFLICT: "resolve_bundle_conflict",
    HarnessPlatformFailure.OMNIGENT_SKILL_SNAPSHOT_UNAVAILABLE: "resolve_skill_snapshot",
    HarnessPlatformFailure.OMNIGENT_SKILL_DELIVERY_MISMATCH: "repair_skill_delivery",
    HarnessPlatformFailure.OMNIGENT_CAPABILITY_REQUIRED_UNSUPPORTED: "select_compatible_capability",
    HarnessPlatformFailure.OMNIGENT_CAPABILITY_REQUIRED_UNKNOWN: "declare_capability",
    HarnessPlatformFailure.OMNIGENT_EXACT_HOST_CAPABILITY_MISMATCH: "remediate_host_capability",
    HarnessPlatformFailure.OMNIGENT_EXTERNAL_SERVICE_UNAVAILABLE: "retry_step_execution",
    HarnessPlatformFailure.OMNIGENT_CREDENTIAL_BINDING_SET_CONFLICT: "resolve_binding_set_version",
    HarnessPlatformFailure.OMNIGENT_CREDENTIAL_SLOT_UNBOUND: "bind_required_slot",
    HarnessPlatformFailure.OMNIGENT_PROVIDER_PROFILE_INCOMPATIBLE: "select_compatible_provider",
    HarnessPlatformFailure.OMNIGENT_PROVIDER_LEASE_UNAVAILABLE: "wait_for_provider_capacity",
    HarnessPlatformFailure.OMNIGENT_SECRET_RESOLUTION_FAILED: "repair_provider_secret_reference",
    HarnessPlatformFailure.OMNIGENT_CREDENTIAL_GENERATION_FENCED: "reconcile_generation_fence",
    HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZER_UNAVAILABLE: "register_materializer",
    HarnessPlatformFailure.OMNIGENT_CREDENTIAL_MATERIALIZATION_FAILED: "retry_materialization",
    HarnessPlatformFailure.OMNIGENT_HOST_CLASS_UNAVAILABLE: "select_available_host_class",
    HarnessPlatformFailure.OMNIGENT_HOST_CAPACITY_UNAVAILABLE: "wait_for_host_capacity",
    HarnessPlatformFailure.OMNIGENT_HOST_LAUNCH_FAILED: "repair_host_launcher",
    HarnessPlatformFailure.OMNIGENT_HOST_REGISTRATION_TIMEOUT: "repair_host_registration",
    HarnessPlatformFailure.OMNIGENT_HOST_HARNESS_NOT_READY: "provision_host_harness",
    HarnessPlatformFailure.OMNIGENT_HOST_HARNESS_NEEDS_AUTH: "reauthenticate",
    HarnessPlatformFailure.OMNIGENT_MODEL_UNAVAILABLE: "select_available_model",
    HarnessPlatformFailure.OMNIGENT_MODEL_CONFIG_UNSUPPORTED: "normalize_model_config",
    HarnessPlatformFailure.OMNIGENT_LAUNCH_POLICY_INCOMPATIBLE: "select_compatible_policy",
    HarnessPlatformFailure.OMNIGENT_EXECUTION_PLAN_CONFLICT: "resolve_plan_conflict",
    HarnessPlatformFailure.OMNIGENT_EXECUTION_PLAN_DIGEST_MISMATCH: "recompute_plan_digest",
    HarnessPlatformFailure.OMNIGENT_EXECUTION_REALIZER_UNAVAILABLE: "select_available_realizer",
    HarnessPlatformFailure.OMNIGENT_RUNTIME_BINDING_CONFLICT: "reconcile_runtime_binding",
    HarnessPlatformFailure.OMNIGENT_CLEANUP_DEFERRED: "delegate_to_janitor",
    HarnessPlatformFailure.OMNIGENT_CLEANUP_OWNERSHIP_UNVERIFIED: "inspect_cleanup_ownership",
    HarnessPlatformFailure.OMNIGENT_WORKSPACE_SAVE_DEFERRED: "recover_retained_workspace",
    HarnessPlatformFailure.OMNIGENT_GENERIC_REALIZER_NOT_READY: "enable_generic_omnigent_after_setup",
    HarnessPlatformFailure.OMNIGENT_CURRENT_TURN_NOT_STARTED: "retry_step_execution",
    HarnessPlatformFailure.OMNIGENT_SESSION_HOST_LOST: "retry_step_execution",
    HarnessPlatformFailure.OMNIGENT_APPROVAL_UNANSWERED: "do_not_retry",
    HarnessPlatformFailure.OMNIGENT_WORKSPACE_SAVE_FAILED: "do_not_retry",
    HarnessPlatformFailure.OMNIGENT_ARTIFACT_STORAGE_UNAVAILABLE: "retry_step_execution",
}


def remediation_for(code: HarnessPlatformFailure | str) -> str:
    return _FAILURE_REMEDIATION.get(str(code), "contact_administrator")


def artifact_storage_outage(exc: BaseException | None) -> BaseException | None:
    """Return the artifact storage outage in ``exc``'s cause chain, if any.

    Recognized by the artifact service's error contract (a retryable failure of
    its ``storage`` dependency, such as a full disk) so domain code can classify
    it without importing the storage infrastructure.
    """

    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if (
            getattr(exc, "dependency", None) == "storage"
            and getattr(exc, "retryable", False) is True
        ):
            return exc
        seen.add(id(exc))
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return None
