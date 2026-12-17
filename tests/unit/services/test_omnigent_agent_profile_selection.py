"""Authoring-boundary tests for immutable Omnigent profile snapshots."""

import copy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from api_service.db.models import (
    ManagedAgentProviderProfile,
    OmnigentAgentProfile,
    OmnigentAgentProfileUsage,
    OmnigentAgentProfileVersion,
    ProviderCredentialSource,
    ProviderProfileAuthState,
    RuntimeMaterializationMode,
)
from api_service.services import (
    omnigent_agent_profile_selection as selection_module,
)
from api_service.services.omnigent_agent_profile_selection import (
    authored_capture_settings,
    compile_agent_profile_snapshot_parameters,
    refresh_managed_bootstrap_snapshot,
    resolve_agent_profile_snapshot,
    resolve_default_agent_profile_snapshot,
)


class _Session:
    def __init__(self, *, state="active", ready=True):
        self.profile = SimpleNamespace(
            profile_id="team-codex",
            state=state,
            visibility="workspace",
            owner_id=uuid4(),
            active_version=2,
            default_for_runtime=True,
        )
        self.version = SimpleNamespace(
            version=2,
            digest="sha256:" + "a" * 64,
            document={
                "endpointRef": "default",
                "bridgeMode": "proxy",
                "source": {
                    "bundleArtifactRef": "artifact://bundle",
                    "bundleDigest": "sha256:" + "b" * 64,
                },
                "harness": "codex-native",
                "requiredCapabilities": ["session.start"],
                "execution": {
                    "defaultExecutionProfileRef": "omnigent-codex@1",
                    "allowedLaunchPolicyRefs": ["on-demand@1"],
                },
                "providerRequirements": {
                    "runtimeId": "codex_cli",
                    "credentialSource": "oauth_volume",
                    "materializationMode": "oauth_home",
                    "providerIds": ["openai"],
                },
                "model": {"model": "gpt-5.4"},
                "capture": {},
                "rag": {},
                "publish": {},
                "policyRef": "default@1",
            },
            validation_result={"ready": ready},
            upstream_snapshot={"id": "bundle"},
            rollout_metadata={
                "bundleImport": {
                    "status": "succeeded",
                    "upstreamAgent": {"id": "imported-agent"},
                }
            },
        )
        self.provider = SimpleNamespace(
            profile_id="oauth-team",
            account_label=None,
            provider_label=None,
            enabled=True,
            auth_state=ProviderProfileAuthState.CONNECTED,
            disabled_reason=None,
            max_parallel_runs=1,
            cooldown_after_429_seconds=900,
            runtime_id="codex_cli",
            credential_source=ProviderCredentialSource.OAUTH_VOLUME,
            runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
            provider_id="openai",
            volume_ref="codex-oauth",
            volume_mount_path="/home/app/.codex",
            secret_refs={},
            credential_bindings=[],
            command_behavior={"auth_readiness": {"launch_ready": True}},
            last_auth_method=None,
            # #3821: backend-derived isolation policy for
            # codex_cli/openai/oauth.
            clear_env_keys=[
                "OPENAI_API_KEY",
                "OPENAI_BASE_URL",
                "OPENAI_ORG_ID",
                "OPENAI_PROJECT",
                "MINIMAX_API_KEY",
            ],
        )
        self.usage = None
        self.added = []
        self.statements = []

    async def get(self, model, key):
        return self.profile if model is OmnigentAgentProfile else None

    async def execute(self, statement):
        columns = statement.column_descriptions
        if all(column.get("entity") is ManagedAgentProviderProfile for column in columns):
            # Admission reads a projection, not the configuration/version join.
            # Match the requested columns and IDs so a missing profile cannot
            # acquire a label from whichever profile this fixture holds.
            names = [column["name"] for column in columns]
            assert set(names) <= {"profile_id", "account_label", "provider_label"}
            profile_ids = statement.compile().params["profile_id_1"]
            assert isinstance(profile_ids, (list, tuple))
            rows = (
                [tuple(getattr(self.provider, name) for name in names)]
                if self.provider.profile_id in profile_ids
                else []
            )
            return SimpleNamespace(all=lambda: rows)
        return SimpleNamespace(all=lambda: [(self.profile, self.version)])

    async def scalars(self, statement):
        return SimpleNamespace(all=lambda: [self.provider])

    async def scalar(self, statement):
        self.statements.append(statement)
        entity = statement.column_descriptions[0].get("entity")
        if entity is OmnigentAgentProfile:
            return self.profile
        if entity is OmnigentAgentProfileVersion:
            return self.version
        if entity is ManagedAgentProviderProfile:
            return self.provider
        if entity is OmnigentAgentProfileUsage:
            return self.usage
        return None

    def add(self, value):
        self.added.append(value)

    async def flush(self):
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_ref", [None, "oauth-team"])
async def test_profile_model_authority_bypasses_legacy_configuration_constraints(provider_ref):
    from moonmind.workflows.executions.model_resolver import resolve_model_effort

    session = _Session()
    model = "vendor/" + "future-model-" * 16
    effort = "future-provider-effort"
    session.provider.default_model = model
    session.provider.default_effort = effort
    snapshot = await resolve_default_agent_profile_snapshot(
        session, provider_profile_ref=provider_ref, launch_policy_ref=None,
        consumer_type="workflow", consumer_id="pass-through", user=SimpleNamespace(id=uuid4()),
    )
    resolved = resolve_model_effort(
        runtime_id=session.provider.runtime_id, profile=session.provider,
        require_launch_ready=False,
    )
    compiled = compile_agent_profile_snapshot_parameters(
        {"model": resolved.model, "effort": resolved.effort}, snapshot=snapshot,
    )
    assert compiled["model"] == model
    assert compiled["effort"] == effort
    assert not snapshot["document"]["model"].get("model")
    assert not snapshot["document"]["model"].get("effort")


def test_snapshot_parameter_compiler_keeps_authority_out_of_authored_omnigent() -> None:
    snapshot = {
        "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
        "profileId": "team-codex",
        "version": 2,
        "digest": "sha256:" + "a" * 64,
        "providerProfileRef": "oauth-team",
        "executionProfileRef": "omnigent-codex@2",
        "launchPolicyRef": "on-demand@1",
        "agentId": "upstream-agent-2",
        "document": {
            "model": {"model": "gpt-5.4", "effort": "high"},
            # A version recorded before native retrieval was retired (#4103).
            "rag": {"maxTokens": 2000},
            "capture": {"retentionDays": 14},
            "workspace": {"mutation": "allowed"},
        },
    }

    compiled = compile_agent_profile_snapshot_parameters(
        {
            "model": "stale-model",
            "omnigent": {
                "agentProfileRef": "team-codex@1",
                "executionProfileRef": "omnigent-codex@1",
                "launchPolicyRef": "stale-policy",
                "agent": {
                    "agentId": "stale-agent-id",
                    "agentName": "portable-agent-name",
                },
            },
        },
        snapshot=snapshot,
    )

    assert compiled["agentProfileSnapshot"] == snapshot
    assert compiled["agentProfile"] == {
        "profileId": "team-codex",
        "version": 2,
        "digest": "sha256:" + "a" * 64,
    }
    assert compiled["profileId"] == "oauth-team"
    assert compiled["model"] == "gpt-5.4"
    assert compiled["effort"] == "high"
    assert compiled["omnigent"] == {
        "agent": {"agentName": "portable-agent-name"},
        "executionTargetRef": "omnigent-codex@2",
        "launchPolicyRef": "on-demand@1",
    }
    assert "rag" not in compiled
    assert compiled["capture"] == {"retentionDays": 14}
    assert compiled["workspace"] == {"mutation": "allowed"}


@pytest.mark.asyncio
async def test_resolver_persists_exact_version_digest_and_effective_overrides():
    session = _Session()
    user = SimpleNamespace(id=uuid4())

    snapshot = await resolve_agent_profile_snapshot(
        session,
        selection={
            "profileId": "team-codex",
            "version": 2,
            "providerProfileRef": "oauth-team",
            "overrides": {"model": {"effort": "high"}},
        },
        consumer_type="checkpoint",
        consumer_id="branch-1",
        user=user,
    )

    assert snapshot["profileId"] == "team-codex"
    assert snapshot["version"] == 2
    assert snapshot["digest"] == "sha256:" + "a" * 64
    assert snapshot["document"]["model"] == {
        "model": "gpt-5.4",
        "effort": "high",
        "settings": {},
    }
    assert snapshot["providerProfileRef"] == "oauth-team"
    assert snapshot["agentId"] == "imported-agent"
    assert snapshot["launchPolicyRef"] == "on-demand@1"
    usage = session.added[0]
    assert isinstance(usage, OmnigentAgentProfileUsage)
    assert usage.consumer_type == "checkpoint"
    assert usage.effective_snapshot == snapshot


@pytest.mark.asyncio
async def test_resolver_rejects_a_stale_authored_profile_digest():
    with pytest.raises(HTTPException, match="digest does not match") as caught:
        await resolve_agent_profile_snapshot(
            _Session(),
            selection={
                "profileId": "team-codex",
                "version": 2,
                "digest": "sha256:" + "f" * 64,
                "providerProfileRef": "oauth-team",
            },
            consumer_type="workflow",
            consumer_id="workflow-1",
            user=SimpleNamespace(id=uuid4()),
        )
    assert caught.value.status_code == 409


@pytest.mark.asyncio
async def test_default_resolver_freezes_default_and_explicit_provider_at_admission():
    session = _Session()

    snapshot = await resolve_default_agent_profile_snapshot(
        session,
        provider_profile_ref="oauth-team",
        launch_policy_ref="on-demand@1",
        consumer_type="workflow",
        consumer_id="workflow-default-1",
        user=SimpleNamespace(id=uuid4()),
    )

    assert snapshot["profileId"] == "team-codex"
    assert snapshot["providerProfileRef"] == "oauth-team"
    assert snapshot["launchPolicyRef"] == "on-demand@1"


@pytest.mark.asyncio
async def test_resolver_counts_active_managed_secrets_toward_launch_readiness(
    monkeypatch: pytest.MonkeyPatch,
):
    """DB-encrypted credentials must be checked against real secret status."""

    observed = {}

    async def fake_statuses(*, session, rows):
        observed["rows"] = [row.profile_id for row in rows]
        return {"team-codex-key": "active"}

    monkeypatch.setattr(
        selection_module,
        "_managed_secret_statuses_for_profiles",
        fake_statuses,
    )
    session = _Session()
    session.provider = SimpleNamespace(
        **{
            **vars(session.provider),
            "credential_source": ProviderCredentialSource.SECRET_REF,
            "runtime_materialization_mode": RuntimeMaterializationMode.API_KEY_ENV,
            "volume_ref": None,
            "volume_mount_path": None,
            "secret_refs": {"openai_api_key": "db://team-codex-key"},
            "env_template": {"OPENAI_API_KEY": {"from_secret_ref": "openai_api_key"}},
            "file_templates": None,
            "home_path_overrides": None,
        }
    )
    session.version.document["providerRequirements"].update(
        credentialSource="secret_ref", materializationMode="api_key_env"
    )

    snapshot = await resolve_agent_profile_snapshot(
        session,
        selection={
            "profileId": "team-codex",
            "version": 2,
            "providerProfileRef": "oauth-team",
        },
        consumer_type="workflow",
        consumer_id="workflow-secrets-1",
        user=SimpleNamespace(id=uuid4()),
    )

    assert observed["rows"] == ["oauth-team"]
    assert snapshot["providerProfileRef"] == "oauth-team"


@pytest.mark.asyncio
async def test_resolver_rejects_secret_backed_profile_without_active_secret(
    monkeypatch: pytest.MonkeyPatch,
):
    async def fake_statuses(*, session, rows):
        return {}

    monkeypatch.setattr(
        selection_module,
        "_managed_secret_statuses_for_profiles",
        fake_statuses,
    )
    session = _Session()
    session.provider = SimpleNamespace(
        **{
            **vars(session.provider),
            "credential_source": ProviderCredentialSource.SECRET_REF,
            "runtime_materialization_mode": RuntimeMaterializationMode.API_KEY_ENV,
            "volume_ref": None,
            "volume_mount_path": None,
            "secret_refs": {"openai_api_key": "db://team-codex-key"},
            "env_template": {"OPENAI_API_KEY": {"from_secret_ref": "openai_api_key"}},
            "file_templates": None,
            "home_path_overrides": None,
        }
    )
    session.version.document["providerRequirements"].update(
        credentialSource="secret_ref", materializationMode="api_key_env"
    )

    with pytest.raises(
        HTTPException, match="not launch ready or has no capacity"
    ) as caught:
        await resolve_agent_profile_snapshot(
            session,
            selection={
                "profileId": "team-codex",
                "version": 2,
                "providerProfileRef": "oauth-team",
            },
            consumer_type="workflow",
            consumer_id="workflow-secrets-2",
            user=SimpleNamespace(id=uuid4()),
        )
    assert caught.value.status_code == 409


@pytest.mark.asyncio
async def test_provider_profile_selection_is_scoped_to_requesting_user():
    # Single-user (#4349): provider profiles are instance resources.
    # ``owner_user_id`` is legacy provenance, never a selection predicate.
    session = _Session()
    user = SimpleNamespace(id=uuid4(), is_superuser=False)

    await resolve_agent_profile_snapshot(
        session,
        selection={
            "profileId": "team-codex",
            "version": 2,
            "providerProfileRef": "oauth-team",
        },
        consumer_type="workflow",
        consumer_id="workflow-owner-scope",
        user=user,
    )

    provider_queries = [
        statement
        for statement in session.statements
        if statement.column_descriptions[0].get("entity")
        is ManagedAgentProviderProfile
    ]
    assert len(provider_queries) == 1
    sql = str(provider_queries[0])
    assert "owner_user_id IS NULL" not in sql
    assert "owner_user_id =" not in sql


@pytest.mark.asyncio
async def test_idempotent_default_resolution_reuses_exact_profile_usage():
    session = _Session()
    user = SimpleNamespace(id=uuid4(), is_superuser=False)
    first = await resolve_default_agent_profile_snapshot(
        session,
        provider_profile_ref="oauth-team",
        launch_policy_ref="on-demand@1",
        consumer_type="workflow",
        consumer_id="workflow-idempotent-default",
        user=user,
    )
    session.usage = session.added.pop()

    second = await resolve_default_agent_profile_snapshot(
        session,
        provider_profile_ref="oauth-team",
        launch_policy_ref="on-demand@1",
        consumer_type="workflow",
        consumer_id="workflow-idempotent-default",
        user=user,
    )

    assert second == first
    assert second is not session.usage.effective_snapshot
    assert session.added == []
    provider_queries = [
        str(statement)
        for statement in session.statements
        if statement.column_descriptions[0].get("entity")
        is ManagedAgentProviderProfile
    ]
    assert provider_queries
    # Single-user (#4349): no human-owner predicate in selection.
    assert all("owner_user_id IS NULL" not in statement for statement in provider_queries)
    assert all("owner_user_id =" not in statement for statement in provider_queries)


@pytest.mark.asyncio
async def test_resolver_replaces_managed_schedule_usage_in_place():
    session = _Session()
    session.usage = SimpleNamespace(
        profile_id="team-codex",
        version=1,
        digest="sha256:" + "1" * 64,
        effective_snapshot={"version": 1},
    )

    snapshot = await resolve_agent_profile_snapshot(
        session,
        selection={
            "profileId": "team-codex",
            "providerProfileRef": "oauth-team",
        },
        consumer_type="schedule",
        consumer_id="schedule-1",
        user=None,
        replace_existing_usage=True,
    )

    assert session.added == []
    assert session.usage.version == 2
    assert session.usage.digest == "sha256:" + "a" * 64
    assert session.usage.effective_snapshot == snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "ready", "message"),
    [
        ("disabled", True, "not active"),
        ("active", False, "not launch ready"),
    ],
)
async def test_resolver_rejects_disabled_or_unready_versions(state, ready, message):
    with pytest.raises(HTTPException, match=message):
        await resolve_agent_profile_snapshot(
            _Session(state=state, ready=ready),
            selection={"profileId": "team-codex", "providerProfileRef": "oauth-team"},
            consumer_type="workflow",
            consumer_id="workflow-1",
            user=SimpleNamespace(id=uuid4()),
        )


@pytest.mark.asyncio
async def test_resolver_requires_authored_provider_profile_identity():
    with pytest.raises(HTTPException, match="providerProfileRef is required"):
        await resolve_agent_profile_snapshot(
            _Session(),
            selection={"profileId": "team-codex"},
            consumer_type="workflow",
            consumer_id="workflow-1",
            user=SimpleNamespace(id=uuid4()),
        )


@pytest.mark.asyncio
async def test_resolver_rejects_malformed_version_as_validation_error():
    with pytest.raises(HTTPException) as caught:
        await resolve_agent_profile_snapshot(
            _Session(),
            selection={
                "profileId": "team-codex",
                "version": "latest",
                "providerProfileRef": "oauth-team",
            },
            consumer_type="workflow",
            consumer_id="workflow-1",
            user=SimpleNamespace(id=uuid4()),
        )
    assert caught.value.status_code == 422


@pytest.mark.asyncio
async def test_resolver_revalidates_effective_override_document():
    with pytest.raises(HTTPException) as caught:
        await resolve_agent_profile_snapshot(
            _Session(),
            selection={
                "profileId": "team-codex",
                "providerProfileRef": "oauth-team",
                "overrides": {"model": {"apiToken": "forbidden"}},
            },
            consumer_type="workflow",
            consumer_id="workflow-1",
            user=SimpleNamespace(id=uuid4()),
        )
    assert caught.value.status_code == 422


@pytest.mark.asyncio
async def test_resolver_rejects_explicit_retired_retrieval_override():
    with pytest.raises(HTTPException) as caught:
        await resolve_agent_profile_snapshot(
            _Session(),
            selection={
                "profileId": "team-codex",
                "providerProfileRef": "oauth-team",
                "overrides": {"rag": {"maxTokens": 100}},
            },
            consumer_type="workflow",
            consumer_id="workflow-1",
            user=SimpleNamespace(id=uuid4()),
        )
    assert caught.value.status_code == 422
    assert "rag has been retired" in caught.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [{}, {"maxTokens": None}])
async def test_resolver_ignores_absent_retired_retrieval_override(empty):
    snapshot = await resolve_agent_profile_snapshot(
        _Session(),
        selection={
            "profileId": "team-codex",
            "providerProfileRef": "oauth-team",
            "overrides": {"rag": empty, "model": {"effort": "high"}},
        },
        consumer_type="workflow",
        consumer_id="workflow-1",
        user=SimpleNamespace(id=uuid4()),
    )
    assert snapshot["document"]["model"]["effort"] == "high"


def _launch_policy_days(monkeypatch, days: int) -> None:
    from api_service.services.omnigent_policies import OmnigentPolicyService
    from moonmind.omnigent.policies import document_digest
    from tests.unit.services.test_omnigent_execution_plan_service import (
        _policy_snapshot,
    )

    async def version(_self, policy_id, number):
        document = copy.deepcopy(
            _policy_snapshot(harness="codex-native", policy=f"{policy_id}@{number}")[
                "boundaries"
            ]
        )
        document["retention"]["days"] = days
        return SimpleNamespace(
            state="active",
            document_json=document,
            validation_json={"valid": True},
            digest=document_digest(document),
        )

    monkeypatch.setattr(OmnigentPolicyService, "get_version", version)


async def _resolved_capture(*, profile=None, overrides=None, authored=None, **kwargs):
    """Admit one run and return the capture settings its plan compiles from."""

    session = _Session()
    session.version.document["capture"] = profile or {}
    selection = {"profileId": "team-codex", "providerProfileRef": "oauth-team"}
    if overrides is not None:
        selection["overrides"] = {"capture": overrides}
    snapshot = await resolve_agent_profile_snapshot(
        session,
        selection=selection,
        authored_capture=authored,
        consumer_type="workflow",
        consumer_id="workflow-1",
        user=SimpleNamespace(id=uuid4()),
        **kwargs,
    )
    assert session.added[0].effective_snapshot == snapshot
    return snapshot["document"]["capture"]


@pytest.mark.asyncio
async def test_authored_capture_outranks_overrides_and_profile_defaults(monkeypatch):
    _launch_policy_days(monkeypatch, 30)

    capture = await _resolved_capture(
        profile={"stream": False, "evidence": True, "retentionDays": 20},
        overrides={"stream": True, "snapshots": False, "retentionDays": 15},
        authored={
            "retentionDays": 5,
            "workspaceDiffs": "capability_probe",
            "childSessions": False,
            "requireFullEvidence": True,
            "required": True,
            "sessionFiles": None,
        },
    )

    assert capture == {
        "stream": True,
        "evidence": True,
        "snapshots": False,
        "retentionDays": 5,
        "workspaceDiffs": "capability_probe",
        "childSessions": False,
        "requireFullEvidence": True,
        "required": True,
    }


@pytest.mark.asyncio
async def test_omitted_capture_compiles_the_profile_exactly_as_before():
    assert await _resolved_capture() == {"stream": True, "evidence": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["authored", "overrides"])
@pytest.mark.parametrize(
    ("capture", "message"),
    [
        ({"artifactClasses": ["events"]}, "artifactClasses"),
        ({"retentionDays": "14"}, "retentionDays must be a whole number"),
        ({"retentionDays": True}, "retentionDays must be a whole number"),
        ({"retentionDays": 0}, "retentionDays must be a whole number"),
        ({"retentionCeilingDays": 90}, "retentionCeilingDays"),
        ({"snapshots": "no"}, "snapshots must be true or false"),
        ({"required": False}, "required cannot be false"),
        (["stream"], "must be an object"),
    ],
)
async def test_unsupported_capture_is_rejected_by_name(surface, capture, message):
    with pytest.raises(HTTPException) as rejected:
        await _resolved_capture(**{surface: capture})

    assert rejected.value.status_code == 422
    assert message in rejected.value.detail


@pytest.mark.parametrize("capture", [[], "", False, "all"])
def test_authored_capture_must_be_an_object(capture):
    """An empty value of the wrong type is refused too, not read as omitted."""

    with pytest.raises(HTTPException, match="omnigent.capture must be an object"):
        authored_capture_settings({"omnigent": {"capture": capture}})


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["authored", "overrides"])
async def test_requested_retention_cannot_exceed_the_launch_policy(
    surface, monkeypatch
):
    _launch_policy_days(monkeypatch, 30)

    with pytest.raises(HTTPException, match="launch policy ceiling of 30 days"):
        await _resolved_capture(**{surface: {"retentionDays": 31}})
    assert (await _resolved_capture(**{surface: {"retentionDays": 30}}))[
        "retentionDays"
    ] == 30


@pytest.mark.asyncio
async def test_a_recorded_profile_period_is_limited_at_run_time_not_rejected(
    monkeypatch,
):
    """The stored profile asked for more than its policy allows before it ran."""

    _launch_policy_days(monkeypatch, 30)

    capture = await _resolved_capture(
        profile={"retentionDays": 90}, authored={"retentionDays": 90}
    )
    assert capture["retentionDays"] == 90


@pytest.mark.asyncio
async def test_recorded_overrides_are_kept_without_new_checks(monkeypatch):
    """Refreshing a saved schedule or rerun never refuses what was admitted."""

    _launch_policy_days(monkeypatch, 30)

    capture = await _resolved_capture(
        profile={"retentionDays": 20},
        overrides={"retentionDays": None, "stream": False},
        recorded_overrides=True,
    )
    # Clearing the override restores the profile's own limit.
    assert capture == {"stream": False, "evidence": True, "retentionDays": 20}
    capture = await _resolved_capture(
        overrides={"retentionDays": 90}, recorded_overrides=True
    )
    assert capture["retentionDays"] == 90


@pytest.mark.asyncio
async def test_default_profile_selection_carries_authored_capture():
    session = _Session()

    snapshot = await resolve_default_agent_profile_snapshot(
        session,
        provider_profile_ref="oauth-team",
        launch_policy_ref=None,
        authored_capture={"snapshots": False},
        consumer_type="workflow",
        consumer_id="workflow-1",
        user=SimpleNamespace(id=uuid4()),
    )

    assert snapshot["document"]["capture"]["snapshots"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"capture": {"retentionDays": 31}},
        {"publish": {"mode": "auto"}},
    ],
)
async def test_resolver_rejects_overrides_above_versioned_ceilings(overrides):
    session = _Session()
    session.version.document["capture"] = {"retentionDays": 30}
    session.version.document["publish"] = {"mode": "draft"}
    with pytest.raises(HTTPException, match="policy ceiling"):
        await resolve_agent_profile_snapshot(
            session,
            selection={
                "profileId": "team-codex",
                "providerProfileRef": "oauth-team",
                "overrides": overrides,
            },
            consumer_type="workflow",
            consumer_id="workflow-1",
            user=SimpleNamespace(id=uuid4()),
        )


@pytest.mark.asyncio
async def test_exact_rerun_refreshes_managed_bootstrap_authority(monkeypatch):
    old_digest = "sha256:" + "1" * 64
    previous_version = SimpleNamespace(
        digest=old_digest,
        document={
            "model": {"model": "gpt-5.6-sol"},
            "capture": {},
            "rag": {},
            "publish": {},
        },
    )

    class _RerunSession:
        async def scalar(self, statement):
            return previous_version

    captured = {}

    async def _resolve(
        session,
        *,
        selection,
        consumer_type,
        consumer_id,
        user,
        replace_existing_usage=False,
        persist_usage=True,
        recorded_overrides=False,
    ):
        assert recorded_overrides is True
        captured.update(
            selection=selection,
            consumer_type=consumer_type,
            consumer_id=consumer_id,
        )
        return {
            "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
            "profileId": "omnigent-bootstrap-default",
            "version": 2,
            "digest": "sha256:" + "2" * 64,
            "providerProfileRef": "codex_openai_oauth",
            "executionProfileRef": "omnigent-codex@1",
            "launchPolicyRef": "codex-on-demand@2",
            "agentId": "codex-native-ui",
            "document": {
                "model": {"model": "gpt-5.6-sol", "effort": "xhigh"},
                "capture": {},
                "rag": {},
                "publish": {},
                "workspace": {},
            },
        }

    monkeypatch.setattr(
        "api_service.services.omnigent_agent_profile_selection."
        "resolve_agent_profile_snapshot",
        _resolve,
    )
    refreshed = await refresh_managed_bootstrap_snapshot(
        _RerunSession(),
        parameters={
            "instructions": "keep the same task",
            "agentProfileSnapshot": {
                "profileId": "omnigent-bootstrap-default",
                "version": 1,
                "digest": old_digest,
                "providerProfileRef": "codex_openai_oauth",
                "document": {
                    "model": {"model": "gpt-5.6-sol", "effort": "xhigh"},
                    "capture": {},
                    "rag": {},
                    "publish": {},
                },
            },
            "omnigent": {
                "agentProfileRef": "omnigent-bootstrap-default@1",
                "executionProfileRef": "omnigent-codex@1",
                "launchPolicyRef": "codex-on-demand@1",
                "agent": {"agentId": "stale-agent-id"},
            },
        },
        consumer_type="workflow",
        consumer_id="mm:rerun",
        user=SimpleNamespace(id=uuid4()),
    )

    assert refreshed["instructions"] == "keep the same task"
    assert refreshed["agentProfile"]["version"] == 2
    assert refreshed["omnigent"] == {
        "executionTargetRef": "omnigent-codex@1",
        "launchPolicyRef": "codex-on-demand@2",
    }
    assert captured == {
        "selection": {
            "profileId": "omnigent-bootstrap-default",
            "providerProfileRef": "codex_openai_oauth",
            "overrides": {"model": {"effort": "xhigh"}},
        },
        "consumer_type": "workflow",
        "consumer_id": "mm:rerun",
    }


@pytest.mark.asyncio
async def test_managed_schedule_refresh_requires_and_replaces_exact_usage(
    monkeypatch,
):
    old_digest = "sha256:" + "1" * 64
    previous = {
        "profileId": "omnigent-bootstrap-default",
        "version": 1,
        "digest": old_digest,
        "providerProfileRef": "codex_openai_oauth",
        "document": {"model": {}, "capture": {}, "rag": {}, "publish": {}},
    }
    previous_version = SimpleNamespace(
        digest=old_digest,
        document=previous["document"],
    )
    usage = SimpleNamespace(
        profile_id="omnigent-bootstrap-default",
        version=1,
        digest=old_digest,
        effective_snapshot=previous,
    )

    class _ScheduleSession:
        async def scalar(self, statement):
            entity = statement.column_descriptions[0].get("entity")
            if entity is OmnigentAgentProfileVersion:
                return previous_version
            if entity is OmnigentAgentProfileUsage:
                return usage
            return None

    async def _resolve(
        session,
        *,
        selection,
        consumer_type,
        consumer_id,
        user,
        replace_existing_usage,
        persist_usage=True,
        recorded_overrides=False,
    ):
        assert recorded_overrides is True
        assert consumer_type == "schedule"
        assert consumer_id == "schedule-1"
        assert replace_existing_usage is True
        assert persist_usage is True
        return {
            **previous,
            "version": 2,
            "digest": "sha256:" + "2" * 64,
            "executionProfileRef": "omnigent-codex@1",
            "launchPolicyRef": "codex-on-demand@2",
            "agentId": "codex-native-ui",
            "document": {
                **previous["document"],
                "workspace": {},
            },
        }

    monkeypatch.setattr(
        "api_service.services.omnigent_agent_profile_selection."
        "resolve_agent_profile_snapshot",
        _resolve,
    )

    refreshed = await refresh_managed_bootstrap_snapshot(
        _ScheduleSession(),
        parameters={"agentProfileSnapshot": previous},
        consumer_type="schedule",
        consumer_id="schedule-1",
        user=None,
        replace_existing_usage=True,
    )

    assert refreshed["agentProfile"]["version"] == 2
    assert refreshed["omnigent"]["launchPolicyRef"] == "codex-on-demand@2"


@pytest.mark.asyncio
async def test_exact_rerun_reconstructs_explicit_null_overrides(monkeypatch):
    old_digest = "sha256:" + "3" * 64
    previous_version = SimpleNamespace(
        digest=old_digest,
        document={
            "model": {"model": "gpt-5.6-sol", "effort": "xhigh"},
            "capture": {"retentionDays": 30},
            "rag": {},
            "publish": {},
        },
    )

    class _RerunSession:
        async def scalar(self, statement):
            return previous_version

    captured = {}

    async def _resolve(
        session,
        *,
        selection,
        consumer_type,
        consumer_id,
        user,
        replace_existing_usage=False,
        persist_usage=True,
        recorded_overrides=False,
    ):
        assert recorded_overrides is True
        captured["selection"] = selection
        return {
            "schemaVersion": "moonmind.omnigent-agent-profile-snapshot.v1",
            "profileId": "omnigent-bootstrap-default",
            "version": 2,
            "digest": "sha256:" + "4" * 64,
            "providerProfileRef": "codex_openai_oauth",
            "executionProfileRef": "omnigent-codex@1",
            "launchPolicyRef": "codex-on-demand@2",
            "agentId": "codex-native-ui",
            "document": {
                "model": {},
                "capture": {},
                "rag": {},
                "publish": {},
                "workspace": {},
            },
        }

    monkeypatch.setattr(
        "api_service.services.omnigent_agent_profile_selection."
        "resolve_agent_profile_snapshot",
        _resolve,
    )

    await refresh_managed_bootstrap_snapshot(
        _RerunSession(),
        parameters={
            "agentProfileSnapshot": {
                "profileId": "omnigent-bootstrap-default",
                "version": 1,
                "digest": old_digest,
                "providerProfileRef": "codex_openai_oauth",
                # The effective snapshot was serialized with exclude_none=True,
                # so these omitted baseline keys are authored null overrides.
                "document": {
                    "model": {},
                    "capture": {},
                    "rag": {},
                    "publish": {},
                },
            }
        },
        consumer_type="workflow",
        consumer_id="mm:rerun-null-overrides",
        user=SimpleNamespace(id=uuid4()),
    )

    assert captured["selection"]["overrides"] == {
        "model": {"effort": None, "model": None},
        "capture": {"retentionDays": None},
    }


@pytest.mark.asyncio
async def test_exact_rerun_preserves_operator_owned_profile_snapshot():
    parameters = {
        "agentProfileSnapshot": {"profileId": "operator-profile"},
        "omnigent": {"launchPolicyRef": "operator-policy@7"},
    }
    assert (
        await refresh_managed_bootstrap_snapshot(
            SimpleNamespace(),
            parameters=parameters,
            consumer_type="workflow",
            consumer_id="mm:rerun",
            user=SimpleNamespace(id=uuid4()),
        )
        == parameters
    )


# ---------------------------------------------------------------------------
# MoonLadderStudios/MoonMind#3788 — a Provider Profile launched through Omnigent
# stays owned by its managed runtime. The generic v2 selection path must reject
# a profile whose runtime the harness cannot materialize instead of trusting
# `enabled` and `acceptedProviderIds` alone.
# ---------------------------------------------------------------------------

_MM3788_V2_DOCUMENT = {
    "schemaVersion": "moonmind.omnigent-agent-profile.v2",
    "endpointRef": "default",
    # A bundle source keeps this fixture focused on runtime compatibility
    # instead of upstream projection freshness.
    "source": {
        "kind": "bundle",
        "bundleArtifactRef": "artifact://mm3788-bundle",
        "bundleDigest": "sha256:" + "c" * 64,
        "importReceiptRef": "omnigent-agent-import:sha256:" + "a" * 64,
        "importedAgentId": "mm3788-generic-agent",
        "importedAgentVersion": "1",
        "importedContentDigest": "sha256:" + "f" * 64,
    },
    "harness": {
        "id": "codex-native",
        "catalogRef": "omnigent-harness-catalog:sha256:" + "d" * 64,
        "implementationRef": "omnigent-harness-implementation:sha256:" + "e" * 64,
    },
    "credentialSlots": [
        {"id": "primary-model", "acceptedProviderIds": ["openai"]},
    ],
    "allowedLaunchPolicyRefs": ["omnigent-on-demand@1"],
}


class _GenericV2Session(_Session):
    """Session exposing a generic (v2) Agent Profile version."""

    def __init__(
        self, *, provider_runtime_id: str, harness_id: str = "codex-native"
    ) -> None:
        super().__init__()
        self.version.document = copy.deepcopy(_MM3788_V2_DOCUMENT)
        self.version.document["harness"]["id"] = harness_id
        self.provider = SimpleNamespace(
            profile_id="mm3788-openai-profile",
            account_label=None,
            provider_label=None,
            enabled=True,
            auth_state=ProviderProfileAuthState.CONNECTED,
            disabled_reason=None,
            max_parallel_runs=1,
            cooldown_after_429_seconds=900,
            # The runtime under test: it decides credential materialization even
            # when the launch happens through Omnigent.
            runtime_id=provider_runtime_id,
            credential_source=ProviderCredentialSource.OAUTH_VOLUME,
            runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
            provider_id="openai",
            volume_ref="codex-oauth",
            volume_mount_path="/home/app/.codex",
            secret_refs={},
            credential_bindings=[],
            command_behavior={"auth_readiness": {"launch_ready": True}},
            last_auth_method=None,
            # #3821: backend-derived isolation policy for
            # codex_cli/openai/oauth (unknown strategies stay blocked).
            clear_env_keys=[
                "OPENAI_API_KEY",
                "OPENAI_BASE_URL",
                "OPENAI_ORG_ID",
                "OPENAI_PROJECT",
                "MINIMAX_API_KEY",
            ],
        )


def _mm3788_v2_selection() -> dict:
    return {
        "profileId": "team-codex",
        "version": 2,
        "providerProfileRef": "mm3788-openai-profile",
    }


@pytest.mark.asyncio
async def test_mm3788_generic_v2_selection_rejects_profile_from_an_incompatible_runtime() -> None:
    session = _GenericV2Session(provider_runtime_id="claude_code")

    with pytest.raises(HTTPException) as caught:
        await resolve_agent_profile_snapshot(
            session,
            selection=_mm3788_v2_selection(),
            consumer_type="workflow",
            consumer_id="mm3788-workflow-reject",
            user=SimpleNamespace(id=uuid4(), is_superuser=True),
        )

    assert caught.value.status_code == 409
    assert "mm3788-openai-profile" in caught.value.detail
    assert "claude_code" in caught.value.detail
    # Nothing is persisted when the pair is rejected.
    assert session.added == []


@pytest.mark.asyncio
async def test_mm3788_generic_v2_selection_accepts_a_compatible_runtime_profile() -> None:
    session = _GenericV2Session(provider_runtime_id="codex_cli")

    snapshot = await resolve_agent_profile_snapshot(
        session,
        selection=_mm3788_v2_selection(),
        consumer_type="workflow",
        consumer_id="mm3788-workflow-accept",
        user=SimpleNamespace(id=uuid4(), is_superuser=True),
    )

    assert snapshot["providerProfileRef"] == "mm3788-openai-profile"
    assert isinstance(session.added[0], OmnigentAgentProfileUsage)


@pytest.mark.asyncio
async def test_mm3788_generic_v2_selection_rejects_a_harness_the_materializer_refuses() -> None:
    """A registered materializer is not proof of harness compatibility.

    ``codex-oauth-home@1`` exists for ``codex_cli/openai``, so a lookup that only
    proves registration accepts this pair. The readiness projection excludes it:
    the materializer does not accept the ``pi-native`` harness, so the UI never
    offers the profile for this execution target.
    """

    session = _GenericV2Session(
        provider_runtime_id="codex_cli", harness_id="pi-native"
    )

    with pytest.raises(HTTPException) as caught:
        await resolve_agent_profile_snapshot(
            session,
            selection=_mm3788_v2_selection(),
            consumer_type="workflow",
            consumer_id="mm3788-workflow-harness-reject",
            user=SimpleNamespace(id=uuid4(), is_superuser=True),
        )

    assert caught.value.status_code == 409
    assert "mm3788-openai-profile" in caught.value.detail
    assert session.added == []


@pytest.mark.asyncio
async def test_default_drift_recovery_retries_once_after_catalog_sync(
    monkeypatch: pytest.MonkeyPatch,
):
    """Default float recovers from one version-drift 409, then stops."""

    import contextlib

    session = _Session()
    session.expire_all = lambda: None
    calls = {"resolve": 0, "sync": 0}

    async def _flaky_resolve(session, *, selection, consumer_type, consumer_id, user):
        calls["resolve"] += 1
        if calls["resolve"] == 1:
            raise HTTPException(
                409,
                "stable upstream identity is unavailable (profile team-codex@2)",
            )
        return {"profileId": "team-codex", "version": 2}

    async def _fake_sync(sync_session):
        calls["sync"] += 1
        return {}

    @contextlib.asynccontextmanager
    async def _fake_maker():
        yield object()

    monkeypatch.setattr(
        selection_module, "resolve_agent_profile_snapshot", _flaky_resolve
    )
    monkeypatch.setattr(
        selection_module, "synchronize_omnigent_harness_catalog", _fake_sync
    )
    monkeypatch.setattr(
        "api_service.db.base.async_session_maker", _fake_maker
    )

    snapshot = await resolve_default_agent_profile_snapshot(
        session,
        provider_profile_ref="oauth-team",
        launch_policy_ref=None,
        consumer_type="workflow",
        consumer_id="drift-recovery-1",
        user=SimpleNamespace(id=uuid4()),
    )

    assert snapshot["version"] == 2
    assert calls == {"resolve": 2, "sync": 1}


@pytest.mark.asyncio
async def test_default_drift_recovery_stops_after_second_409(
    monkeypatch: pytest.MonkeyPatch,
):
    import contextlib

    session = _Session()
    session.expire_all = lambda: None

    async def _always_409(session, *, selection, consumer_type, consumer_id, user):
        raise HTTPException(409, "stable upstream identity is unavailable")

    sync_calls = {"count": 0}

    async def _fake_sync(sync_session):
        sync_calls["count"] += 1
        return {}

    @contextlib.asynccontextmanager
    async def _fake_maker():
        yield object()

    monkeypatch.setattr(
        selection_module, "resolve_agent_profile_snapshot", _always_409
    )
    monkeypatch.setattr(
        selection_module, "synchronize_omnigent_harness_catalog", _fake_sync
    )
    monkeypatch.setattr(
        "api_service.db.base.async_session_maker", _fake_maker
    )

    with pytest.raises(HTTPException, match="stable upstream identity is unavailable"):
        await resolve_default_agent_profile_snapshot(
            session,
            provider_profile_ref="oauth-team",
            launch_policy_ref=None,
            consumer_type="workflow",
            consumer_id="drift-recovery-2",
            user=SimpleNamespace(id=uuid4()),
        )

    assert sync_calls["count"] == 1


@pytest.mark.asyncio
async def test_default_drift_recovery_skips_non_drift_409(
    monkeypatch: pytest.MonkeyPatch,
):
    """Incompatible/capacity/usage 409s fail fast without catalog load."""

    session = _Session()
    session.expire_all = lambda: None

    async def _incompatible(session, *, selection, consumer_type, consumer_id, user):
        raise HTTPException(409, "stable upstream identity is incompatible")

    sync_calls = {"count": 0}

    async def _fake_sync(sync_session):
        sync_calls["count"] += 1
        return {}

    monkeypatch.setattr(
        selection_module, "resolve_agent_profile_snapshot", _incompatible
    )
    monkeypatch.setattr(
        selection_module, "synchronize_omnigent_harness_catalog", _fake_sync
    )

    with pytest.raises(HTTPException, match="incompatible"):
        await resolve_default_agent_profile_snapshot(
            session,
            provider_profile_ref="oauth-team",
            launch_policy_ref=None,
            consumer_type="workflow",
            consumer_id="drift-recovery-3",
            user=SimpleNamespace(id=uuid4()),
        )

    assert sync_calls["count"] == 0


@pytest.mark.asyncio
async def test_cloud_profile_snapshot_cannot_become_codex_native_selection():
    """#4644: an immutable saved Cloud configuration cannot resolve through Codex."""
    session = _Session()
    session.provider.runtime_id = "codex_cloud"
    session.version.document["providerRequirements"]["runtimeId"] = "codex_cloud"
    with pytest.raises(HTTPException) as error:
        await resolve_agent_profile_snapshot(
            session,
            selection={
                "profileId": "team-codex",
                "version": 2,
                "providerProfileRef": "oauth-team",
            },
            consumer_type="workflow",
            consumer_id="old-cloud-workflow",
            user=SimpleNamespace(id=uuid4()),
        )
    assert error.value.status_code == 409
    assert session.added == []
