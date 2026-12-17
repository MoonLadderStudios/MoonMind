import json
from copy import deepcopy
from pathlib import Path

import pytest
from pydantic import ValidationError

from moonmind.omnigent.policies import (
    PolicyDocument,
    bind_approval_request,
    compile_policy_snapshot,
    document_digest,
    normalize_document,
    policy_authority_evidence,
    reject_retired_policy_sections,
    resolve_action,
    validate_approval_binding,
    validate_policy_authority_evidence,
    without_retired_policy_sections,
)
from api_service.services.omnigent_policies import bootstrap_document, validate_policy


def policy_document() -> dict:
    return {
        "schemaVersion": 1,
        "endpoint": {"ref": "default", "bridgeModes": ["embedded"]},
        "execution": {"profileRef": "omnigent-codex@1", "harness": "codex-native", "agentIdentities": ["codex-native-ui"]},
        "host": {"mode": "static_compose", "backendRef": "compose", "architectures": ["amd64"],
                 "serverImageRef": "images/omnigent@sha256:" + "1" * 64,
                 "hostImageRef": "images/host@sha256:" + "2" * 64},
        "resources": {"cpuMillis": 2000, "memoryMiB": 4096, "processes": 256,
                      "timeoutSeconds": 5400, "temporaryStorageMiB": 256, "concurrency": 1},
        "network": {
            "attachmentRef": "control-plane-network",
            "egressProfileRef": "egress-default",
        },
        "workspace": {"allowedClasses": ["workflow"], "repositoryMutation": True,
                      "mountClasses": ["workspace", "oauth_home"], "runtimeUid": 1000, "runtimeGid": 1000},
        "providerProfile": {"compatibleProviders": ["codex"], "queueWhenBusy": True},
        "session": {"create": True, "firstMessage": "required", "continuation": True,
                    "interruption": True, "cancellation": True, "cleanup": "drain"},
        "capture": {"required": True, "artifactClasses": ["events", "snapshot"], "maxLogBytes": 1000000, "redaction": "required"},
        "checkpoint": {"capture": True, "resume": True, "branch": True, "publication": "approval", "promotion": "verified"},
        "remediation": {"actions": ["retry"], "riskTiers": {"retry": "low"}, "locks": True, "maxActions": 3, "autonomous": False},
        "approvals": {"actions": {
            "read": {"decision": "allow", "reason": "read-only"},
            "publish": {"decision": "approval_required", "approvalClass": "release", "reviewerRule": "owner", "reason": "publication"},
        }},
        "retention": {"days": 30, "deletion": "after-expiry"},
        "rollout": {"cohort": "default", "gate": "ready", "diagnostics": True},
    }


def on_demand_policy_document() -> dict:
    """A recorded version that still launches; ``policy_document`` no longer does."""

    document = policy_document()
    document["host"] = {
        **document["host"],
        "mode": "on_demand_docker",
        "backendRef": "container-backend",
    }
    document["session"] = {**document["session"], "cleanup": "remove"}
    return document


def test_digest_and_compilation_are_reproducible_and_cover_every_boundary():
    document = policy_document()
    first = compile_policy_snapshot(policy_id="codex-static", version=2, document=document, validation={"valid": True})
    second = compile_policy_snapshot(policy_id="codex-static", version=2, document=deepcopy(document), validation={"valid": True})
    assert first == second
    assert first["policyDigest"] == document_digest(document)
    assert set(first["boundaries"]) == {
        "schemaVersion", "endpoint", "execution", "host", "resources", "network",
        "workspace", "providerProfile", "session", "capture", "checkpoint",
        "remediation", "approvals", "retention", "rollout",
    }


def historical_retrieval_policy_document() -> dict:
    """A version persisted before native retrieval was retired (#4103)."""

    document = policy_document()
    document["rag"] = {
        "initialScope": "workflow", "followupScope": "session",
        "collectionRefs": ["default"], "tokenBudget": 4000, "fallback": "deny",
        "credentialRef": "retrieval-default",
    }
    return document


# Digest of historical_retrieval_policy_document() as computed by the
# implementation that still required ``rag`` (main c9f2b7c8d). Historical
# versions and launch evidence pin this value, so it must never move.
HISTORICAL_RETRIEVAL_POLICY_DIGEST = (
    "sha256:84ebae1cf5456950d678b63a04449363c273b3cb544178a33a5c8621c9e9e79a"
)


RETAINED_PLANS = (
    Path(__file__).parents[2] / "fixtures/omnigent/retained_profile_bound_plans"
)
RETIRED_CAPTURE_SETTINGS = {
    "artifactClasses": ["events", "snapshot"],
    "maxLogBytes": 1000000,
    "evidenceCompleteness": "required",
}


# Digest of policy_document() as computed by the release that still required
# these settings. Recorded versions and launch evidence pin it.
RECORDED_CAPTURE_POLICY_DIGEST = (
    "sha256:1fe5587e22e2637211a20288b490208dacd79419833ac7a2f87e35284d537f46"
)


def current_policy_document() -> dict:
    """The shape a new version must use."""

    document = on_demand_policy_document()
    document["capture"] = {"required": True, "redaction": "required"}
    return document


def test_recorded_capture_settings_keep_their_digest():
    """The digest was computed by the release that still required them."""

    document = policy_document()
    snapshot = compile_policy_snapshot(
        policy_id="p", version=1, document=document, validation={"valid": True}
    )

    assert document_digest(document) == RECORDED_CAPTURE_POLICY_DIGEST
    assert snapshot["boundaries"]["capture"] == {
        "required": True,
        "redaction": "required",
        **RETIRED_CAPTURE_SETTINGS,
    }


@pytest.mark.parametrize(
    "name", ["codex-on-demand-1", "codex-on-demand-16", "operator-codex-2"]
)
def test_policies_admitted_by_earlier_releases_keep_their_identity(name):
    """Admitted plans pin both references; an upgrade may not move either."""

    fixture = json.loads((RETAINED_PLANS / f"{name}.json").read_text())
    policy = json.loads(fixture["artifacts"]["art_plan_1"])
    assert set(RETIRED_CAPTURE_SETTINGS) <= set(policy["boundaries"]["capture"])

    assert policy == compile_policy_snapshot(
        policy_id=policy["policyId"],
        version=policy["policyVersion"],
        document=policy["boundaries"],
        validation=policy["validation"],
    )


def test_new_policy_documents_do_not_mention_retired_capture_settings():
    parsed = PolicyDocument.model_validate(current_policy_document())

    assert reject_retired_policy_sections(parsed) is parsed
    assert normalize_document(parsed)["capture"] == {
        "required": True,
        "redaction": "required",
    }
    bootstrap = normalize_document(
        bootstrap_document(
            host_mode="on_demand_docker", execution_profile_ref="omnigent-codex@1"
        )
    )
    assert not RETIRED_CAPTURE_SETTINGS.keys() & bootstrap["capture"].keys()


@pytest.mark.parametrize("setting", RETIRED_CAPTURE_SETTINGS)
def test_new_policy_versions_reject_each_retired_capture_setting(setting):
    document = current_policy_document()
    document["capture"][setting] = RETIRED_CAPTURE_SETTINGS[setting]

    with pytest.raises(ValueError, match=f"capture.{setting}.*retired"):
        reject_retired_policy_sections(PolicyDocument.model_validate(document))


def test_new_policy_versions_reject_optional_redaction():
    document = current_policy_document()
    document["capture"]["redaction"] = "best_effort"

    with pytest.raises(ValueError, match="capture.redaction must be required"):
        reject_retired_policy_sections(PolicyDocument.model_validate(document))


def test_new_policy_documents_need_no_native_retrieval_section():
    parsed = PolicyDocument.model_validate(current_policy_document())

    assert parsed.rag is None
    assert "rag" not in normalize_document(parsed)
    assert reject_retired_policy_sections(parsed) is parsed


def test_historical_retrieval_policy_reads_with_its_recorded_digest():
    document = historical_retrieval_policy_document()

    snapshot = compile_policy_snapshot(
        policy_id="p", version=1, document=document, validation={"valid": True}
    )

    assert document_digest(document) == HISTORICAL_RETRIEVAL_POLICY_DIGEST
    assert snapshot["policyDigest"] == HISTORICAL_RETRIEVAL_POLICY_DIGEST
    assert snapshot["boundaries"]["rag"]["collectionRefs"] == ["default"]


def test_new_policy_versions_reject_the_retired_retrieval_section():
    with pytest.raises(ValueError, match="rag.*retired"):
        reject_retired_policy_sections(
            PolicyDocument.model_validate(historical_retrieval_policy_document())
        )


def test_successors_derived_from_history_drop_only_retired_settings():
    historical = historical_retrieval_policy_document()

    successor = without_retired_policy_sections(historical)

    assert "rag" not in successor
    assert successor == {
        **policy_document(),
        "capture": {"required": True, "redaction": "required"},
    }
    assert historical["rag"]["collectionRefs"] == ["default"]
    # The rag check passes; only the historical static host mode remains.
    with pytest.raises(ValueError, match="static_compose has been retired"):
        reject_retired_policy_sections(PolicyDocument.model_validate(successor))


def test_new_policy_versions_reject_the_retired_static_host_mode():
    historical = PolicyDocument.model_validate(policy_document())

    # Stored static versions still decode; only new authoring is refused.
    assert historical.host.mode == "static_compose"
    with pytest.raises(ValueError, match="static_compose has been retired"):
        reject_retired_policy_sections(historical)
    reject_retired_policy_sections(
        PolicyDocument.model_validate(current_policy_document())
    )


def test_policy_rejects_secret_bodies_raw_paths_and_docker_socket():
    for key, value in (
        ("secretBody", "not-safe"),
        ("credentialBody", "not-safe"),
        ("mount", "/host/private"),
        ("socket", "unix:///var/run/docker.sock"),
    ):
        document = policy_document()
        document["workspace"][key] = value
        with pytest.raises(ValidationError):
            PolicyDocument.model_validate(document)


def test_actions_resolve_deterministically_and_fail_closed():
    snapshot = compile_policy_snapshot(policy_id="p", version=1, document=policy_document(), validation={"valid": True})
    assert resolve_action(snapshot, "read")["decision"] == "allow"
    assert resolve_action(snapshot, "publish") == {
        "decision": "approval_required", "reason": "publication",
        "approvalClass": "release", "reviewerRule": "owner",
    }
    assert resolve_action(snapshot, "unknown")["decision"] == "deny"


def test_policy_authority_evidence_is_compact_and_rejects_stale_records():
    snapshot = compile_policy_snapshot(
        policy_id="p", version=1, document=policy_document(), validation={"valid": True}
    )
    evidence = policy_authority_evidence(snapshot)
    assert set(evidence) == {
        "policyId",
        "policyVersion",
        "policyRef",
        "policyDigest",
        "snapshotRef",
        "validation",
    }
    validate_policy_authority_evidence(evidence, snapshot)
    evidence["policyDigest"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="policy authority evidence mismatch"):
        validate_policy_authority_evidence(evidence, snapshot)


def test_snapshot_identity_is_stable_across_revalidation_timestamps():
    document = policy_document()
    first = compile_policy_snapshot(
        policy_id="p", version=1, document=document,
        validation={"valid": True, "diagnostics": [], "validatedAt": "2026-01-01T00:00:00Z"},
    )
    # A later re-validation of the unchanged document rewrites only mutable
    # validation metadata; the immutable snapshot identity must not move.
    second = compile_policy_snapshot(
        policy_id="p", version=1, document=document,
        validation={"valid": True, "diagnostics": [], "validatedAt": "2026-09-09T09:09:09Z"},
    )
    assert first["snapshotRef"] == second["snapshotRef"]
    assert first["policyDigest"] == second["policyDigest"]
    # Evidence pinned at the first launch still validates against the later
    # snapshot even though validatedAt changed.
    launched_evidence = policy_authority_evidence(first)
    validate_policy_authority_evidence(launched_evidence, second)
    # The full launch snapshot (carrying the original validation metadata) also
    # validates against the re-validated snapshot.
    validate_policy_authority_evidence(dict(first), second)


def test_production_checkpoint_evidence_is_cold_restore_eligible():
    # A checkpoint capture stamps the six compact fields from the compiled
    # launch snapshot. Reproduce that mapping and confirm the resulting evidence passes the exact policy check
    # that validate_restore_material performs, keeping the checkpoint cold-
    # restore eligible against its run snapshot.
    snapshot = compile_policy_snapshot(
        policy_id="omnigent-codex", version=1, document=policy_document(),
        validation={"valid": True, "diagnostics": [], "validatedAt": "2026-01-01T00:00:00Z"},
    )
    checkpoint_evidence = {
        "policyId": snapshot["policyId"],
        "policyVersion": snapshot["policyVersion"],
        "policyRef": snapshot["policyRef"],
        "policyDigest": snapshot["policyDigest"],
        "snapshotRef": snapshot["snapshotRef"],
        "validation": snapshot["validation"],
    }
    validate_policy_authority_evidence(checkpoint_evidence, snapshot)

    # A legacy checkpoint that carries no policy evidence fails closed rather
    # than silently cold-restoring on a less-constrained path.
    legacy_evidence = {key: None for key in checkpoint_evidence}
    with pytest.raises(ValueError):
        validate_policy_authority_evidence(legacy_evidence, snapshot)


def _bootstrap_snapshot():
    document = bootstrap_document(
        host_mode="static_compose", execution_profile_ref="omnigent-codex@1"
    )
    return compile_policy_snapshot(
        policy_id="omnigent-codex", version=1, document=document,
        validation={"valid": True},
    )


def test_bootstrap_policy_authorizes_every_remediation_action_identity():
    # Imported lazily so the module-level import graph stays free of the
    # temporal package cycle; every production remediation adapter must have a
    # non-deny rule under the default bootstrap policy.
    from moonmind.workflows.temporal.remediation_actions import (
        remediation_action_kinds,
    )

    snapshot = _bootstrap_snapshot()
    for kind in remediation_action_kinds():
        assert resolve_action(snapshot, kind)["decision"] != "deny", kind


def test_bootstrap_keeps_mutating_remediation_actions_approval_gated():
    from moonmind.workflows.temporal.remediation_actions import (
        remediation_action_kinds,
    )

    snapshot = _bootstrap_snapshot()
    evidence_only = {"cleanup.verify", "target.annotate", "target.verify"}
    for kind in remediation_action_kinds():
        decision = resolve_action(snapshot, kind)
        if kind in evidence_only:
            assert decision["decision"] == "allow", kind
        else:
            # State-mutating actions stay approval-gated (never silently allow)
            # and carry a complete, bindable approval rule.
            assert decision["decision"] == "approval_required", kind
            assert decision["approvalClass"] and decision["reviewerRule"]


def test_bootstrap_does_not_authorize_unready_action():
    snapshot = _bootstrap_snapshot()
    assert resolve_action(snapshot, "host.restart")["decision"] == "deny"


def test_policy_authority_evidence_rejects_unvalidated_snapshot():
    snapshot = compile_policy_snapshot(
        policy_id="p", version=1, document=policy_document(), validation={"valid": False}
    )
    with pytest.raises(ValueError, match="not validated"):
        policy_authority_evidence(snapshot)


def test_policy_sections_are_typed_and_cross_field_combinations_fail_closed():
    document = policy_document()
    document["session"]["cleanup"] = "remove"
    with pytest.raises(ValidationError, match="static_compose requires"):
        PolicyDocument.model_validate(document)

    document = policy_document()
    document["remediation"]["autonomous"] = True
    document["remediation"]["locks"] = False
    with pytest.raises(ValidationError, match="autonomous remediation requires locks"):
        PolicyDocument.model_validate(document)

    document = policy_document()
    document["workspace"]["unrecognizedAuthority"] = True
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        PolicyDocument.model_validate(document)


def test_activation_validation_checks_deployment_capabilities_and_digest_images():
    document = policy_document()
    document["host"]["serverImageRef"] = "image-ref:mutable"
    validation, compatibility = validate_policy(
        PolicyDocument.model_validate(document),
        capabilities={
            "hostModes": {"on_demand_docker"},
            "backends": {"container-backend"},
            "architectures": {"amd64"},
            "providers": {"other"},
            "workspaceClasses": {"scratch"},
        },
    )
    assert validation["valid"] is False
    assert compatibility["compatible"] is False
    assert set(compatibility["diagnosticCodes"]) >= {
        "OMNIGENT_INVALID_IMAGE_REF",
        "OMNIGENT_HOST_MODE_UNAVAILABLE",
        "OMNIGENT_BACKEND_UNAVAILABLE",
        "OMNIGENT_PROVIDER_PROFILE_INCOMPATIBLE",
        "OMNIGENT_WORKSPACE_CLASS_UNSUPPORTED",
    }

    placeholder = policy_document()
    placeholder["host"]["serverImageRef"] = "images/omnigent@sha256:" + "0" * 64
    validation, _ = validate_policy(
        PolicyDocument.model_validate(placeholder),
        capabilities={
            "hostModes": {"static_compose"},
            "backends": {"compose"},
            "architectures": {"amd64"},
            "providers": {"codex"},
            "workspaceClasses": {"workflow"},
        },
    )
    assert validation["valid"] is False


def test_deployment_validation_no_longer_offers_static_hosts(monkeypatch):
    monkeypatch.setenv("MOONMIND_CONTAINER_JOBS_ENABLED", "true")
    monkeypatch.setattr(
        "api_service.services.omnigent_policies.platform.machine", lambda: "x86_64"
    )

    static_validation, compatibility = validate_policy(
        PolicyDocument.model_validate(policy_document())
    )
    on_demand_validation, _ = validate_policy(
        PolicyDocument.model_validate(on_demand_policy_document())
    )

    assert static_validation["valid"] is False
    assert {"OMNIGENT_HOST_MODE_UNAVAILABLE", "OMNIGENT_BACKEND_UNAVAILABLE"} <= set(
        compatibility["diagnosticCodes"]
    )
    assert on_demand_validation["valid"] is True


def test_approval_required_rule_must_be_complete_at_document_validation():
    document = policy_document()
    del document["approvals"]["actions"]["publish"]["reviewerRule"]
    with pytest.raises(ValidationError, match="approval_required needs"):
        PolicyDocument.model_validate(document)


def test_approval_binding_carries_exact_policy_authority_and_expected_state():
    snapshot = compile_policy_snapshot(
        policy_id="p", version=3, document=policy_document(), validation={"valid": True}
    )
    binding = bind_approval_request(
        snapshot, "publish", target_expected_state="ready"
    )
    assert binding == {
        "policyRef": "p@3",
        "policyDigest": snapshot["policyDigest"],
        "snapshotRef": snapshot["snapshotRef"],
        "targetExpectedState": "ready",
        "approvalClass": "release",
        "reviewerRule": "owner",
    }
    validate_approval_binding(binding, snapshot, target_current_state="ready")


@pytest.mark.parametrize(
    ("field", "replacement"),
    (
        ("policyRef", "p@4"),
        ("policyDigest", "sha256:stale"),
        ("snapshotRef", "omnigent-policy:sha256:stale"),
        ("targetExpectedState", "changed"),
    ),
)
def test_approval_binding_rejects_stale_policy_or_target_state(field, replacement):
    snapshot = compile_policy_snapshot(
        policy_id="p", version=3, document=policy_document(), validation={"valid": True}
    )
    binding = bind_approval_request(
        snapshot, "publish", target_expected_state="ready"
    )
    binding[field] = replacement
    with pytest.raises(ValueError, match="stale approval binding"):
        validate_approval_binding(binding, snapshot, target_current_state="ready")


@pytest.mark.parametrize("request_model_name", ["CreatePolicy", "NewVersion"])
def test_policy_write_schema_cannot_request_retired_retrieval(request_model_name):
    from api_service.api.routers import omnigent_policies

    model = getattr(omnigent_policies, request_model_name)
    schema = model.model_json_schema()
    reference = schema["properties"]["document"]["$ref"].rsplit("/", 1)[-1]
    assert schema["$defs"][reference]["properties"]["rag"].get("type") == "null"


def test_policy_authoring_accepts_a_parsed_vector_free_document():
    from api_service.api.routers.omnigent_policies import NewVersion

    parsed = PolicyDocument.model_validate(current_policy_document())
    request = NewVersion(expectedParentRef="p@1", document=parsed)
    assert normalize_document(request.document) == normalize_document(parsed)
