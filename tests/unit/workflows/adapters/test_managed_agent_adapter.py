"""Unit tests for ManagedAgentAdapter and provider_profile_list activity.

Tests cover:
- Profile resolution (auto, by ID, missing)
- Environment shaping (OAuth clears sensitive vars, API-key sets ref)
- Slot request / release signalling
- 429 cooldown reporting
- provider_profile_list activity method (happy path + empty DB)

Marked with pytest.mark.asyncio to align with the existing test suite
convention (see test_activity_runtime.py).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from api_service.db.models import (
    Base,
    ManagedAgentRateLimitPolicy,
    ManagedAgentProviderProfile,
    ProviderCredentialSource,
    ProviderProfileAuthMethod,
    ProviderProfileAuthState,
    ProviderProfileSlotLease,
    RuntimeMaterializationMode,
)
from moonmind.auth.env_shaping import (
    OAUTH_CLEARED_VARS,
    shape_environment_for_api_key,
    shape_environment_for_oauth,
)
from moonmind.workflows.adapters.managed_agent_adapter import (
    ManagedAgentAdapter,
    ManagedProfileLaunchContext,
    ProfileResolutionError,
    _derive_pr_resolver_failure,
    _derive_pr_resolver_metadata,
    _load_pr_resolver_diagnostics,
    _load_pr_resolver_terminal_result,
    _pr_resolver_status,
    build_managed_profile_launch_context,
)
from moonmind.workflows.executions.runtime_capabilities import RuntimeCapabilityError
from moonmind.workflows.temporal.artifacts import (
    LocalTemporalArtifactStore,
    TemporalArtifactActivities,
    TemporalArtifactRepository,
    TemporalArtifactService,
)
from moonmind.workflows.temporal.activity_runtime import TemporalAgentRuntimeActivities

pytestmark = [pytest.mark.asyncio]


def test_pr_resolver_attempts_are_diagnostic_only(tmp_path: Path) -> None:
    attempts = tmp_path / "var" / "pr_resolver" / "attempts"
    attempts.mkdir(parents=True)
    (attempts / "attempt-1.json").write_text(
        '{"status":"blocked","reason":"ci_running","next_step":"retry"}',
        encoding="utf-8",
    )

    terminal = _load_pr_resolver_terminal_result(str(tmp_path))
    diagnostics = _load_pr_resolver_diagnostics(str(tmp_path))

    assert terminal.payload is None
    assert diagnostics.attempt_count == 1
    assert diagnostics.latest is not None
    assert diagnostics.latest["reason"] == "ci_running"


def test_pr_resolver_failure_reads_actionable_reason_from_nested_final(
    tmp_path: Path,
) -> None:
    resolver = tmp_path / "var" / "pr_resolver"
    resolver.mkdir(parents=True)
    (resolver / "result.json").write_text(
        '{"status":"blocked","mergeAutomationDisposition":"manual_review",'
        '"final":{"reason":"actionable_comments"}}',
        encoding="utf-8",
    )

    failure_class, summary = _derive_pr_resolver_failure(str(tmp_path))

    assert failure_class == "user_error"
    assert summary is not None
    assert "actionable_comments" in summary


def test_pr_resolver_terminal_result_wins_over_newer_attempt(tmp_path: Path) -> None:
    resolver = tmp_path / "var" / "pr_resolver"
    attempts = resolver / "attempts"
    attempts.mkdir(parents=True)
    (resolver / "result.json").write_text(
        '{"status":"merged","runId":"run-current"}', encoding="utf-8"
    )
    (attempts / "attempt-2.json").write_text(
        '{"status":"blocked","reason":"newer diagnostic"}', encoding="utf-8"
    )

    terminal = _load_pr_resolver_terminal_result(
        str(tmp_path), run_id="run-current"
    )

    assert terminal.payload is not None
    assert terminal.payload["status"] == "merged"
    assert terminal.provenance == "var/pr_resolver/result.json"


def test_pr_resolver_rejects_malformed_and_stale_terminal_evidence(
    tmp_path: Path,
) -> None:
    from datetime import datetime, timedelta, timezone

    resolver = tmp_path / "var" / "pr_resolver"
    artifacts = tmp_path / "artifacts"
    resolver.mkdir(parents=True)
    artifacts.mkdir()
    (resolver / "result.json").write_text("not json", encoding="utf-8")
    (artifacts / "pr_resolver_result.json").write_text(
        '{"status":"merged","runId":"current","finished_at":"2020-01-01T00:00:00Z"}',
        encoding="utf-8",
    )

    terminal = _load_pr_resolver_terminal_result(
        str(tmp_path),
        run_id="current",
        not_before=datetime.now(tz=timezone.utc) - timedelta(minutes=1),
    )

    assert terminal.payload is None
    assert terminal.validation_failures == (
        "var/pr_resolver/result.json: malformed JSON object",
        "artifacts/pr_resolver_result.json: stale terminal artifact",
    )


def test_pr_resolver_metadata_distinguishes_invalid_stale_and_missing(
    tmp_path: Path,
) -> None:
    from datetime import datetime, timedelta, timezone

    resolver = tmp_path / "var" / "pr_resolver"
    resolver.mkdir(parents=True)
    result_path = resolver / "result.json"
    result_path.write_text("not json", encoding="utf-8")
    invalid = _derive_pr_resolver_metadata(str(tmp_path))
    assert invalid["failureCode"] == "TERMINAL_ARTIFACT_INVALID"

    result_path.write_text(
        '{"status":"failed","timestamp":"2020-01-01T00:00:00Z"}',
        encoding="utf-8",
    )
    stale = _derive_pr_resolver_metadata(
        str(tmp_path),
        not_before=datetime.now(tz=timezone.utc) - timedelta(minutes=1),
    )
    assert stale["failureCode"] == "TERMINAL_ARTIFACT_STALE"

    result_path.unlink()
    missing = _derive_pr_resolver_metadata(
        str(tmp_path),
        merge_gate_owned=True,
        supports_same_session_continuation=True,
    )
    assert missing["failureCode"] == "INCOMPLETE_TERMINAL_CONTRACT"
    assert missing["retryRecommendation"] == "continue_same_session"


def test_pr_resolver_treats_naive_terminal_cutoff_as_utc(tmp_path: Path) -> None:
    from datetime import datetime

    resolver = tmp_path / "var" / "pr_resolver"
    resolver.mkdir(parents=True)
    (resolver / "result.json").write_text(
        '{"status":"merged","finished_at":"2026-07-10T12:00:00Z"}',
        encoding="utf-8",
    )

    terminal = _load_pr_resolver_terminal_result(
        str(tmp_path), not_before=datetime(2026, 7, 10, 11, 59, 59)
    )

    assert terminal.payload is not None
    assert terminal.payload["status"] == "merged"


def test_pr_resolver_rejects_unrecognized_terminal_evidence(tmp_path: Path) -> None:
    resolver = tmp_path / "var" / "pr_resolver"
    resolver.mkdir(parents=True)
    (resolver / "result.json").write_text(
        '{"message":"resolver still running"}', encoding="utf-8"
    )

    terminal = _load_pr_resolver_terminal_result(str(tmp_path))

    assert terminal.payload is None
    assert terminal.validation_failures == (
        "var/pr_resolver/result.json: unrecognized terminal status/disposition",
    )


def test_pr_resolver_accepts_compatibility_path_with_matching_identity(
    tmp_path: Path,
) -> None:
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    (artifacts / "pr_resolver_result.json").write_text(
        '{"mergeAutomationDisposition":"already_merged","workflowId":"wf-current"}',
        encoding="utf-8",
    )

    terminal = _load_pr_resolver_terminal_result(
        str(tmp_path), workflow_id="wf-current"
    )

    assert terminal.payload is not None
    assert terminal.provenance == "artifacts/pr_resolver_result.json"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"state": "MERGED"}, "merged"),
        ({"final": {"final_state": "MERGED"}}, "merged"),
        ({"final": {"finalState": "MERGED"}}, "merged"),
        ({"final_state": {"state": "MERGED"}}, "merged"),
        ({"finalState": {"state": "MERGED"}}, "merged"),
        ({"finalOutcome": "merged"}, "merged"),
        ({"final_outcome": "merged"}, "merged"),
        ({"mergeOutcome": {"state": "MERGED"}}, "merged"),
        ({"mergeOutcome": {"finalOutcome": "MERGED"}}, "merged"),
        ({"merge": {"state": "MERGED"}}, "merged"),
    ],
)
async def test_pr_resolver_status_accepts_final_state_aliases(
    payload: dict[str, Any], expected: str
) -> None:
    assert _pr_resolver_status(payload) == expected

# ---------------------------------------------------------------------------
# DB fixture
# ---------------------------------------------------------------------------

@asynccontextmanager
async def _in_memory_db(tmp_path: Path):
    db_url = f"sqlite+aiosqlite:///{tmp_path}/managed_adapter.db"
    engine = create_async_engine(db_url, future=True)
    factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    try:
        yield factory
    finally:
        await engine.dispose()

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _complete_fake_profile(
    profile: dict[str, Any], *, runtime_id: str
) -> dict[str, Any]:
    """Expand adapter-test shorthand into a launch-ready profile payload."""

    completed = dict(profile)
    completed.setdefault("runtime_id", runtime_id)
    default_provider = {
        "claude_code": "anthropic",
        "codex_cli": "openai",
        "opencode": "opencode-go",
    }.get(runtime_id)
    if default_provider is not None:
        completed.setdefault("provider_id", default_provider)

    credential_source = getattr(
        completed.get("credential_source"),
        "value",
        completed.get("credential_source"),
    )
    if credential_source is None and default_provider is not None:
        credential_source = "secret_ref"
        completed["credential_source"] = credential_source

    if credential_source == "oauth_volume":
        completed.setdefault("runtime_materialization_mode", "oauth_home")
        completed.setdefault("max_parallel_runs", 1)
    elif credential_source == "secret_ref":
        provider_id = completed.get("provider_id")
        standard_contracts = {
            ("claude_code", "anthropic"): (
                "api_key_env",
                "anthropic_api_key",
                "ANTHROPIC_API_KEY",
            ),
            ("codex_cli", "openai"): (
                "api_key_env",
                "openai_api_key",
                "OPENAI_API_KEY",
            ),
            ("opencode", "opencode-go"): (
                "composite",
                "opencode_api_key",
                "OPENCODE_API_KEY",
            ),
        }
        contract = standard_contracts.get((runtime_id, provider_id))
        if contract is not None:
            materialization_mode, secret_role, env_key = contract
            completed.setdefault(
                "runtime_materialization_mode", materialization_mode
            )
            completed.setdefault(
                "secret_refs", {secret_role: f"env://{env_key}"}
            )
    # #3821: adapter fixtures carry backend-derived isolation policy so the
    # shared launch-ready predicate evaluates them the way production does.
    if "clear_env_keys" not in completed and "clearEnvKeys" not in completed:
        try:
            from moonmind.provider_profiles.isolation_policy import (
                derive_isolation_policy as _derive_fixture_policy,
            )

            _source = completed.get("credential_source")
            _source = getattr(_source, "value", _source) or ""
            _materialization = completed.get("runtime_materialization_mode")
            _materialization = (
                getattr(_materialization, "value", _materialization) or ""
            )
            if _source == "oauth_volume" and _materialization == "oauth_home":
                _method = "oauth"
            elif _source == "secret_ref":
                _method = "api_key"
            elif _source == "none":
                _method = "none"
            else:
                _method = ""
            _derived = _derive_fixture_policy(
                runtime_id=runtime_id,
                provider_id=completed.get("provider_id"),
                authentication_method=_method,
                credential_source=_source,
                runtime_materialization_mode=_materialization,
            )
            if _derived is not None:
                completed["clear_env_keys"] = list(_derived.keys)
        except Exception:
            # Best-effort fixture enrichment only; a derivation failure leaves
            # the profile without keys, preserving the pre-existing behavior.
            pass
    return completed


def _fake_profiles(profiles: list[dict[str, Any]]):
    """Return an async callable that yields production-shaped test profiles."""

    async def _fetcher(*, runtime_id: str):
        return {
            "profiles": [
                _complete_fake_profile(profile, runtime_id=runtime_id)
                for profile in profiles
            ]
        }

    return _fetcher

def _noop_slot_requester(**_kwargs):
    pass

async def _async_noop(**_kwargs):
    pass

# ---------------------------------------------------------------------------
# Environment shaping tests
# ---------------------------------------------------------------------------

async def test_shape_environment_for_oauth_clears_sensitive_vars():
    base = {
        "HOME": "/home/user",
        "GOOGLE_API_KEY": "secret-key",
        "GEMINI_API_KEY": "gemini-key",
        "OPENAI_API_KEY": "openai-key",
        "PATH": "/usr/bin",
    }
    shaped = shape_environment_for_oauth(base, volume_mount_path="/mnt/auth")
    # Sensitive keys must be absent.
    for key in OAUTH_CLEARED_VARS:
        assert key not in shaped, f"Expected {key} to be cleared"
    assert shaped["HOME"] == "/home/user"
    assert shaped["MANAGED_AUTH_VOLUME_PATH"] == "/mnt/auth"

async def test_shape_environment_for_oauth_without_mount_path():
    base = {"HOME": "/home/user", "GEMINI_API_KEY": "secret"}
    shaped = shape_environment_for_oauth(base, volume_mount_path=None)
    assert "MANAGED_AUTH_VOLUME_PATH" not in shaped
    assert "GEMINI_API_KEY" not in shaped

async def test_shape_environment_for_oauth_clears_github_cli_tokens():
    base = {
        "HOME": "/home/user",
        "GITHUB_TOKEN": "github-token",
        "OPENAI_API_KEY": "secret",
    }
    shaped = shape_environment_for_oauth(base, volume_mount_path=None)
    assert "GITHUB_TOKEN" not in shaped
    assert "OPENAI_API_KEY" not in shaped

async def test_shape_environment_for_api_key_sets_ref():
    base = {"HOME": "/home/user"}
    shaped = shape_environment_for_api_key(
        base, api_key_ref="secrets/my-api-key", account_label="ci-bot"
    )
    assert shaped["MANAGED_API_KEY_REF"] == "secrets/my-api-key"
    assert shaped["MANAGED_ACCOUNT_LABEL"] == "ci-bot"
    assert shaped["HOME"] == "/home/user"

async def test_shape_environment_for_api_key_without_ref():
    base = {"HOME": "/home/user"}
    shaped = shape_environment_for_api_key(base, api_key_ref=None, account_label=None)
    assert "MANAGED_API_KEY_REF" not in shaped
    assert "MANAGED_ACCOUNT_LABEL" not in shaped

async def test_launch_context_exports_execution_profile_ref() -> None:
    context = build_managed_profile_launch_context(
        profile={
            "profile_id": "codex_default",
            "credential_source": "oauth_volume",
        },
        runtime_for_profile="codex_cli",
        workflow_id="wf-agent-run-1",
        default_credential_source="oauth_volume",
    )

    assert context.profile_id == "codex_default"
    assert (
        context.delta_env_overrides["MOONMIND_EXECUTION_PROFILE_REF"]
        == "codex_default"
    )
    assert (
        context.delta_env_overrides["MOONMIND_EXECUTION_PROFILE_RUNTIME"]
        == "codex_cli"
    )


async def test_launch_context_preserves_profile_workload_mode_and_owner() -> None:
    # Single-user (#4349): legacy ``owner_user_id``/``ownerUserId`` is
    # provenance, never launch authority; the execution context carries no
    # human identity.
    context = build_managed_profile_launch_context(
        profile={
            "profile_id": "codex-no-docker",
            "credential_source": "oauth_volume",
            "owner_user_id": "user-123",
            "runtime_profile": {
                "workloadMode": "no-docker",
                "workspace": {
                    "volume": "agent_workspaces",
                    "mountPath": "/work/agent_jobs",
                    "lifecycle": "session",
                },
                "agent": {
                    "workspace": {"mountPath": "/work/agent_jobs"},
                    "dockerClient": {
                        "enabled": False,
                        "composePlugin": False,
                        "daemonInAgent": False,
                    },
                },
                "labels": {"moonmind.workload_mode": "no-docker"},
            },
        },
        runtime_for_profile="codex_cli",
        workflow_id="wf-agent-run-1",
        default_credential_source="oauth_volume",
    )

    assert context.workload_mode == "no-docker"
    assert context.owner_user_id is None


async def test_pre_cutover_launch_context_defaults_to_container_jobs() -> None:
    context = ManagedProfileLaunchContext(
        profile_id="legacy-profile",
        credential_source="oauth_volume",
        delta_env_overrides={},
        passthrough_env_keys=[],
        env_keys_count=0,
    )

    assert context.workload_mode == "container-jobs"
    assert context.owner_user_id is None

async def test_launch_context_rejects_non_mapping_runtime_profile() -> None:
    with pytest.raises(
        ValueError, match="runtime_profile must be a mapping of profile fields"
    ):
        build_managed_profile_launch_context(
            profile={
                "profile_id": "codex_default",
                "credential_source": "oauth_volume",
                "runtime_profile": ["not", "a", "mapping"],
            },
            runtime_for_profile="codex_cli",
            workflow_id="wf-agent-run-1",
            default_credential_source="oauth_volume",
        )


async def test_launch_context_reserved_execution_profile_keys_cannot_be_overridden() -> None:
    context = build_managed_profile_launch_context(
        profile={
            "profile_id": "codex_default",
            "credential_source": "oauth_volume",
            "runtime_env_overrides": {
                "MOONMIND_EXECUTION_PROFILE_REF": "wrong-profile",
                "MOONMIND_EXECUTION_PROFILE_RUNTIME": "claude_code",
                "SAFE_RUNTIME_FLAG": "enabled",
            },
        },
        runtime_for_profile="codex_cli",
        workflow_id="wf-agent-run-1",
        default_credential_source="oauth_volume",
    )

    assert (
        context.delta_env_overrides["MOONMIND_EXECUTION_PROFILE_REF"]
        == "codex_default"
    )
    assert (
        context.delta_env_overrides["MOONMIND_EXECUTION_PROFILE_RUNTIME"]
        == "codex_cli"
    )
    assert context.delta_env_overrides["SAFE_RUNTIME_FLAG"] == "enabled"

# ---------------------------------------------------------------------------
# Profile resolution tests
# ---------------------------------------------------------------------------

async def test_resolve_profile_by_id():
    profiles = [
        {"profile_id": "prof-A", "credential_source": "secret_ref"},
        {"profile_id": "prof-B", "credential_source": "oauth_volume"},
    ]
    calls: list[tuple] = []

    async def _slot_req(*, requester_workflow_id: str, runtime_id: str):
        calls.append(("slot_request", requester_workflow_id, runtime_id))

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(profiles),
        slot_requester=_slot_req,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-123",
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        executionProfileRef="prof-B",
        correlationId="corr-1",
        idempotencyKey="idem-1",
    )
    handle = await adapter.start(request)
    assert handle.agent_kind == "managed"
    assert handle.metadata["profile_id"] == "prof-B"
    assert handle.metadata["credential_source"] == "oauth_volume"
    # Slot acquisition is now handled by AgentRun before adapter.start(),
    # so the adapter should NOT send a redundant slot request.
    assert ("slot_request", "wf-123", "claude_code") not in calls

async def test_resolve_profile_by_id_rejects_not_launch_ready():
    profiles = [
        {
            "profile_id": "prof-disabled",
            "credential_source": "oauth_volume",
            "enabled": True,
            "launch_ready": False,
        }
    ]

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(profiles),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-not-ready",
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        executionProfileRef="prof-disabled",
        correlationId="corr-not-ready",
        idempotencyKey="idem-not-ready",
    )
    with pytest.raises(ProfileResolutionError, match="not launch-ready"):
        await adapter.start(request)

async def test_resolve_profile_auto_picks_runtime_default():
    profiles = [
        {
            "profile_id": "first",
            "credential_source": "secret_ref",
            "is_default": False,
        },
        {
            "profile_id": "second",
            "credential_source": "oauth_volume",
            "is_default": True,
        },
    ]

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(profiles),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-auto",
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="codex_cli",
        executionProfileRef="auto",
        correlationId="corr-auto",
        idempotencyKey="idem-auto",
    )
    handle = await adapter.start(request)
    assert handle.metadata["profile_id"] == "second"

async def test_resolve_profile_selector_excludes_not_launch_ready_default():
    profiles = [
        {
            "profile_id": "blocked-default",
            "credential_source": "secret_ref",
            "is_default": True,
            "launch_ready": False,
            "priority": 300,
            "available_slots": 9,
        },
        {
            "profile_id": "ready-fallback",
            "credential_source": "oauth_volume",
            "is_default": False,
            "launch_ready": True,
            "priority": 100,
            "available_slots": 1,
        },
    ]

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(profiles),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-ready-fallback",
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="codex_cli",
        executionProfileRef="auto",
        correlationId="corr-ready-fallback",
        idempotencyKey="idem-ready-fallback",
    )
    handle = await adapter.start(request)
    assert handle.metadata["profile_id"] == "ready-fallback"

async def test_resolve_profile_selector_filters():
    profiles = [
        {
            "profile_id": "prof-a",
            "credential_source": "secret_ref",
            "provider_id": "anthropic",
            "runtime_materialization_mode": "api_key_env",
            "secret_refs": {"anthropic_api_key": "env://ANTHROPIC_API_KEY"},
            "tags": ["premium", "fast"],
            "priority": 10,
        },
        {
            "profile_id": "prof-b",
            "credential_source": "oauth_volume",
            "provider_id": "anthropic",
            "runtime_materialization_mode": "oauth_home",
            "max_parallel_runs": 1,
            "tags": ["standard"],
            "priority": 20,
        },
        {
            "profile_id": "prof-c",
            "credential_source": "secret_ref",
            "provider_id": "minimax",
            "runtime_materialization_mode": "env_bundle",
            "secret_refs": {"provider_api_key": "env://MINIMAX_API_KEY"},
            "env_template": {
                "ANTHROPIC_AUTH_TOKEN": {
                    "from_secret_ref": "provider_api_key"
                },
                "ANTHROPIC_BASE_URL": "https://api.minimax.io/anthropic",
            },
            "tags": ["premium"],
            "priority": 5,
            "available_slots": 5,
        },
        {
            "profile_id": "prof-d",
            "credential_source": "secret_ref",
            "provider_id": "minimax",
            "runtime_materialization_mode": "env_bundle",
            "secret_refs": {"provider_api_key": "env://MINIMAX_API_KEY"},
            "env_template": {
                "ANTHROPIC_AUTH_TOKEN": {
                    "from_secret_ref": "provider_api_key"
                },
                "ANTHROPIC_BASE_URL": "https://api.minimax.io/anthropic",
            },
            "tags": ["premium"],
            "priority": 5,
            "available_slots": 10,
        },
    ]

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(profiles),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-selectors",
    )

    from moonmind.schemas.agent_runtime_models import (
        AgentExecutionRequest,
        ProfileSelector,
    )

    # 1. Match by exact providerId and runtimeMaterializationMode
    req1 = AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        correlationId="corr",
        idempotencyKey="idem",
        profileSelector=ProfileSelector(
            providerId="anthropic", runtimeMaterializationMode="oauth_home"
        ),
    )
    h1 = await adapter.start(req1)
    assert h1.metadata["profile_id"] == "prof-b"

    # 2. Match by tagsAny
    req2 = AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        correlationId="corr",
        idempotencyKey="idem",
        profileSelector=ProfileSelector(tagsAny=["premium"]),
    )
    h2 = await adapter.start(req2)
    assert h2.metadata["profile_id"] == "prof-a"

    # 3. Match by tagsAll
    req3 = AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        correlationId="corr",
        idempotencyKey="idem",
        profileSelector=ProfileSelector(tagsAll=["premium", "fast"]),
    )
    h3 = await adapter.start(req3)
    assert h3.metadata["profile_id"] == "prof-a"

    # 4. Tie-breaking by available slots when priority is equal
    req4 = AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        correlationId="corr",
        idempotencyKey="idem",
        profileSelector=ProfileSelector(providerId="minimax"),
    )
    h4 = await adapter.start(req4)
    assert h4.metadata["profile_id"] == "prof-d"

    # 5. Invalid selector causing error
    req5 = AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        correlationId="corr",
        idempotencyKey="idem",
        profileSelector=ProfileSelector(tagsAll=["nonexistent"]),
    )
    with pytest.raises(
        ProfileResolutionError, match="No eligible provider profiles"
    ):
        await adapter.start(req5)

async def test_start_does_not_turn_ambient_github_tokens_into_profile_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profiles = [
        {
            "profile_id": "oauth-prof",
            "credential_source": ProviderCredentialSource.OAUTH_VOLUME,
            "volume_mount_path": "/mnt/auth",
            "command_template": ["gemini"],
        }
    ]
    captured_payload: dict[str, Any] = {}

    async def _run_launcher(**kwargs: Any):
        payload = kwargs.get("payload")
        if isinstance(payload, dict):
            captured_payload.update(payload)
        return {"status": "launching"}

    monkeypatch.setenv("GITHUB_TOKEN", "ghp-direct")
    monkeypatch.setenv("OPENAI_API_KEY", "should-not-leak")

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(profiles),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-gh-token",
        run_launcher=_run_launcher,
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        executionProfileRef="oauth-prof",
        correlationId="corr-gh",
        idempotencyKey="idem-gh",
    )
    await adapter.start(request)

    assert captured_payload["workflow_id"] == "wf-gh-token"

    profile_payload = (
        captured_payload.get("profile")
        if isinstance(captured_payload.get("profile"), dict)
        else {}
    )
    env_overrides = (
        profile_payload.get("env_overrides")
        if isinstance(profile_payload.get("env_overrides"), dict)
        else profile_payload.get("envOverrides")
        if isinstance(profile_payload.get("envOverrides"), dict)
        else {}
    )
    passthrough_env_keys = (
        profile_payload.get("passthrough_env_keys")
        if isinstance(profile_payload.get("passthrough_env_keys"), list)
        else profile_payload.get("passthroughEnvKeys")
        if isinstance(profile_payload.get("passthroughEnvKeys"), list)
        else []
    )
    assert passthrough_env_keys == []
    assert "GITHUB_TOKEN" not in env_overrides
    assert "OPENAI_API_KEY" not in env_overrides


def _continuation_adapter(run_launcher: Any) -> ManagedAgentAdapter:
    class _Store:
        @staticmethod
        def load(run_id: str):
            raise AssertionError("the workflow-side adapter must not read run records")

        @staticmethod
        def save(record: Any):
            raise AssertionError("the workflow-side adapter must not write run records")

    return ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(
            [
                {
                    "profile_id": "claude-profile",
                    "credential_source": ProviderCredentialSource.OAUTH_VOLUME,
                    "command_template": ["claude"],
                }
            ]
        ),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-continuation",
        runtime_id="claude_code",
        run_store=_Store(),
        run_launcher=run_launcher,
    )


def _continuation_request() -> Any:
    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    return AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        executionProfileRef="claude-profile",
        correlationId="corr-continuation",
        idempotencyKey="idem-continuation",
        workspaceSpec={
            "workspaceLocator": {
                "kind": "managed_runtime",
                "runtimeId": "claude_code",
                "agentRunId": "existing-run",
                "relativePath": "repo",
            }
        },
    )


async def test_start_hands_restored_workspace_resolution_to_launch_activity() -> None:
    captured_payload: dict[str, Any] = {}

    async def _run_launcher(**kwargs: Any):
        captured_payload.update(kwargs["payload"])
        return {"status": "launching"}

    await _continuation_adapter(_run_launcher).start(_continuation_request())

    assert captured_payload["run_id"] == "existing-run"
    assert captured_payload["workspace_path"] is None
    assert captured_payload["restored_workspace_workflow_ids"] == [
        "corr-continuation",
        "wf-continuation",
    ]
    assert captured_payload["restoration_requirement"] is None


async def test_start_reports_restored_workspace_owned_by_another_agent_run() -> None:
    from temporalio.exceptions import ActivityError, ApplicationError

    from moonmind.workflows.adapters.managed_agent_adapter import (
        MANAGED_WORKSPACE_OWNERSHIP_MISMATCH_ERROR,
    )

    async def _run_launcher(**kwargs: Any):
        try:
            raise ApplicationError(
                "managed workspace locator belongs to another AgentRun",
                type=MANAGED_WORKSPACE_OWNERSHIP_MISMATCH_ERROR,
                non_retryable=True,
            )
        except ApplicationError as cause:
            raise ActivityError(
                "activity failed",
                scheduled_event_id=1,
                started_event_id=2,
                identity="test-worker",
                activity_type="agent_runtime.launch",
                activity_id="activity-1",
                retry_state=None,
            ) from cause

    with pytest.raises(
        RuntimeError, match="managed workspace locator belongs to another AgentRun"
    ):
        await _continuation_adapter(_run_launcher).start(_continuation_request())

async def test_start_applies_runtime_env_overrides_and_key_target() -> None:
    profiles = [
        {
            "profile_id": "minimax",
            "credential_source": "secret_ref",
            "api_key_ref": "MINIMAX_API_KEY",
            "api_key_env_var": "ANTHROPIC_AUTH_TOKEN",
            "runtime_env_overrides": {
                "ANTHROPIC_BASE_URL": "https://api.minimax.io/anthropic",
                "ANTHROPIC_MODEL": "MiniMax-M2.7",
            },
            "command_template": ["claude"],
        }
    ]
    captured_payload: dict[str, Any] = {}

    async def _run_launcher(**kwargs: Any):
        payload = kwargs.get("payload")
        if isinstance(payload, dict):
            captured_payload.update(payload)
        return {"status": "launching"}

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(profiles),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-mm",
        runtime_id="claude_code",
        run_launcher=_run_launcher,
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        executionProfileRef="minimax",
        correlationId="corr-mm",
        idempotencyKey="idem-mm",
    )
    await adapter.start(request)

    profile_payload = captured_payload.get("profile") or {}
    env_overrides = profile_payload.get("env_overrides") or profile_payload.get(
        "envOverrides"
    )
    assert isinstance(env_overrides, dict)
    assert env_overrides.get("MANAGED_API_KEY_REF") is None
    assert env_overrides.get("MANAGED_API_KEY_TARGET_ENV") is None
    assert env_overrides.get("ANTHROPIC_BASE_URL") == "https://api.minimax.io/anthropic"
    assert env_overrides.get("ANTHROPIC_MODEL") == "MiniMax-M2.7"

async def test_start_passes_profile_default_model_to_launcher() -> None:
    profiles = [
        {
            "profile_id": "claude-minimax",
            "default_model": "MiniMax-M2.7",
            "model_overrides": {"small_fast": "MiniMax-M2.7"},
            "command_template": ["claude"],
        }
    ]
    captured_payload: dict[str, Any] = {}

    async def _run_launcher(**kwargs: Any):
        payload = kwargs.get("payload")
        if isinstance(payload, dict):
            captured_payload.update(payload)
        return {"status": "launching"}

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(profiles),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-profile-default-model",
        runtime_id="claude_code",
        run_launcher=_run_launcher,
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        executionProfileRef="claude-minimax",
        correlationId="corr-profile-default-model",
        idempotencyKey="idem-profile-default-model",
    )
    await adapter.start(request)

    profile_payload = captured_payload.get("profile") or {}
    assert profile_payload.get("defaultModel") == "MiniMax-M2.7"
    assert profile_payload.get("modelOverrides") == {"small_fast": "MiniMax-M2.7"}

async def test_start_passes_rich_provider_profile_fields_to_launcher() -> None:
    profiles = [
        {
            "profile_id": "codex-openrouter",
            "profile_version": "2026-08-30T10:00:00+00:00",
            "provider_id": "openrouter",
            "provider_label": "OpenRouter",
            "credential_source": "secret_ref",
            "runtime_materialization_mode": "composite",
            "default_model": "qwen/qwen3.6-plus",
            "model_tiers": [
                {"label": "Plan", "model": "gpt-5-mini", "effort": "low"},
                {"label": "Implement", "model": "gpt-5.5", "effort": "high"},
            ],
            "default_model_tier": 2,
            "command_behavior": {"suppress_default_model_flag": True},
            "env_template": {
                "OPENROUTER_API_KEY": {"from_secret_ref": "provider_api_key"},
            },
            "file_templates": [
                {
                    "path": "{{runtime_support_dir}}/codex-home/config.toml",
                    "format": "toml",
                    "merge_strategy": "replace",
                    "content_template": {
                        "model_provider": "openrouter",
                    },
                }
            ],
            "home_path_overrides": {
                "CODEX_HOME": "{{runtime_support_dir}}/codex-home",
            },
            "secret_refs": {"provider_api_key": "env://OPENROUTER_API_KEY"},
            "clear_env_keys": [
                "OPENAI_API_KEY",
                "OPENAI_BASE_URL",
                "OPENROUTER_API_KEY",
            ],
            "command_template": ["codex", "exec"],
        }
    ]
    captured_payload: dict[str, Any] = {}

    async def _run_launcher(**kwargs: Any):
        payload = kwargs.get("payload")
        if isinstance(payload, dict):
            captured_payload.update(payload)
        return {"status": "launching"}

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(profiles),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-openrouter",
        runtime_id="codex_cli",
        run_launcher=_run_launcher,
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="codex_cli",
        executionProfileRef="codex-openrouter",
        correlationId="corr-openrouter",
        idempotencyKey="idem-openrouter",
    )
    await adapter.start(request)

    profile_payload = captured_payload.get("profile") or {}
    assert profile_payload["profileVersion"] == "2026-08-30T10:00:00+00:00"
    assert profile_payload.get("providerId") == "openrouter"
    assert profile_payload.get("providerLabel") == "OpenRouter"
    assert profile_payload.get("credentialSource") == "secret_ref"
    assert profile_payload.get("runtimeMaterializationMode") == "composite"
    assert profile_payload.get("modelTiers") == [
        {
            "label": "Plan",
            "model": "gpt-5-mini",
            "effort": "low",
            "parameters": {},
            "annotations": {},
        },
        {
            "label": "Implement",
            "model": "gpt-5.5",
            "effort": "high",
            "parameters": {},
            "annotations": {},
        },
    ]
    assert profile_payload.get("defaultModelTier") == 2
    assert profile_payload.get("commandBehavior") == {
        "suppress_default_model_flag": True
    }
    assert profile_payload.get("envTemplate") == {
        "OPENROUTER_API_KEY": {"from_secret_ref": "provider_api_key"}
    }
    assert profile_payload.get("fileTemplates") == [
        {
            "path": "{{runtime_support_dir}}/codex-home/config.toml",
            "format": "toml",
            "mergeStrategy": "replace",
            "contentTemplate": {"model_provider": "openrouter"},
            "permissions": None,
        }
    ]
    assert profile_payload.get("homePathOverrides") == {
        "CODEX_HOME": "{{runtime_support_dir}}/codex-home"
    }

async def test_start_falls_back_to_runtime_default_model_when_profile_blank() -> None:
    profiles = [
        {
            "profile_id": "codex-defaults",
            "command_template": ["codex", "exec"],
        }
    ]
    captured_payload: dict[str, Any] = {}

    async def _run_launcher(**kwargs: Any):
        payload = kwargs.get("payload")
        if isinstance(payload, dict):
            captured_payload.update(payload)
        return {"status": "launching"}

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(profiles),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-runtime-default-model",
        runtime_id="codex_cli",
        run_launcher=_run_launcher,
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="codex_cli",
        executionProfileRef="codex-defaults",
        correlationId="corr-runtime-default-model",
        idempotencyKey="idem-runtime-default-model",
    )
    await adapter.start(request)

    profile_payload = captured_payload.get("profile") or {}
    assert profile_payload.get("defaultModel") == "gpt-5.5"
    assert profile_payload.get("defaultEffort") == "high"


async def test_start_carries_launcher_terminal_contract_back_to_workflow_request() -> None:
    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    async def _run_launcher(**_kwargs: Any):
        return {
            "status": "launching",
            "terminalContract": {
                "contractId": "batch_workflows_fanout.v1",
                "owner": "agent",
                "evidenceKind": "workspace_json",
                "relativePath": "artifacts/batch-workflows-result.json",
                "expectedSchemaVersion": "moonmind.batch-workflows-result.v1",
                "executionRef": "step-1",
            },
        }

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(
            [{"profile_id": "claude-default", "command_template": ["claude"]}]
        ),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-terminal-contract",
        runtime_id="claude_code",
        run_launcher=_run_launcher,
    )
    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        executionProfileRef="claude-default",
        correlationId="corr-terminal-contract",
        idempotencyKey="idem-terminal-contract",
    )

    await adapter.start(request)

    assert request.terminal_contract is not None
    assert request.terminal_contract.contract_id == "batch_workflows_fanout.v1"

async def test_start_applies_proxy_mode_when_tagged_proxy_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MOONMIND_ALLOW_LOCAL_ENCRYPTION_KEY_GENERATION", "1")
    profiles = [
        {
            "profile_id": "proxy-prof",
            "credential_source": "secret_ref",
            "api_key_ref": "db://123", # Not evaluated in proxy
            "command_template": ["claude"],
            "tags": ["proxy-first"],
            "provider_id": "anthropic",
            "secret_refs": {"anthropic_api_key": "db://123"},
        }
    ]
    captured_payload: dict[str, Any] = {}

    async def _run_launcher(**kwargs: Any):
        payload = kwargs.get("payload")
        if isinstance(payload, dict):
            captured_payload.update(payload)
        return {"status": "launching"}

    activity_runtime = TemporalAgentRuntimeActivities()

    async def _launch_context_builder(**kwargs: Any):
        return await activity_runtime.agent_runtime_build_launch_context(kwargs)

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(profiles),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-proxy",
        runtime_id="claude_code",
        run_launcher=_run_launcher,
        launch_context_builder=_launch_context_builder,
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        executionProfileRef="proxy-prof",
        correlationId="corr-proxy",
        idempotencyKey="idem-proxy",
    )
    await adapter.start(request)

    profile_payload = captured_payload.get("profile") or {}
    env_overrides = profile_payload.get("env_overrides") or profile_payload.get("envOverrides")
    
    assert isinstance(env_overrides, dict)
    # The proxy token must be generated but db_encrypted should not leak
    assert "db://123" not in env_overrides.values()
    assert "MANAGED_API_KEY_REF" not in env_overrides
    assert "MOONMIND_PROXY_TOKEN" in env_overrides
    assert "ANTHROPIC_BASE_URL" in env_overrides
    assert "proxy/anthropic" in env_overrides["ANTHROPIC_BASE_URL"]

async def test_resolve_profile_raises_when_not_found():
    profiles = [{"profile_id": "exists", "credential_source": "secret_ref"}]

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(profiles),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-404",
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        executionProfileRef="does-not-exist",
        correlationId="corr-x",
        idempotencyKey="idem-x",
    )
    with pytest.raises(ProfileResolutionError, match="not found"):
        await adapter.start(request)

async def test_resolve_profile_raises_when_no_profiles():
    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-empty",
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        executionProfileRef="auto",
        correlationId="corr-none",
        idempotencyKey="idem-none",
    )
    with pytest.raises(ProfileResolutionError, match="No enabled provider profiles"):
        await adapter.start(request)

async def test_start_rejects_non_managed_agent_kind():
    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([{"profile_id": "p", "credential_source": "secret_ref"}]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-bad",
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    request = AgentExecutionRequest(
        agentKind="external",
        agentId="openclaw",
        executionProfileRef="auto",
        correlationId="corr-ext",
        idempotencyKey="idem-ext",
    )
    with pytest.raises(ValueError, match="managed"):
        await adapter.start(request)


async def test_start_rejects_unknown_runtime_before_profile_lookup_or_launch():
    profile_lookups = 0

    async def profile_fetcher(**_kwargs: Any) -> list[dict[str, Any]]:
        nonlocal profile_lookups
        profile_lookups += 1
        return [{"profile_id": "custom", "credential_source": "secret_ref"}]

    adapter = ManagedAgentAdapter(
        profile_fetcher=profile_fetcher,
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-custom",
        runtime_id="custom_runtime",
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="custom_runtime",
        executionProfileRef="auto",
        correlationId="corr-custom",
        idempotencyKey="idem-custom",
    )
    with pytest.raises(RuntimeCapabilityError, match="unknown agent runtime"):
        await adapter.start(request)
    assert profile_lookups == 0

# ---------------------------------------------------------------------------
# Slot release and 429 cooldown tests
# ---------------------------------------------------------------------------

async def test_release_slot_signals_manager():
    released: list[dict] = []

    async def _releaser(*, requester_workflow_id: str, profile_id: str):
        released.append(
            {"wf": requester_workflow_id, "profile_id": profile_id}
        )

    profiles = [{"profile_id": "prof-release", "credential_source": "secret_ref"}]
    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(profiles),
        slot_requester=_async_noop,
        slot_releaser=_releaser,
        cooldown_reporter=_async_noop,
        workflow_id="wf-release",
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    await adapter.start(
        AgentExecutionRequest(
            agentKind="managed",
            agentId="claude_code",
            executionProfileRef="prof-release",
            correlationId="corr-rel",
            idempotencyKey="idem-rel",
        )
    )
    assert adapter._active_profile_id == "prof-release"

    await adapter.release_slot()
    assert adapter._active_profile_id is None
    assert len(released) == 1
    assert released[0]["profile_id"] == "prof-release"
    assert released[0]["wf"] == "wf-release"

async def test_report_429_cooldown_uses_active_profile():
    reported: list[dict] = []

    async def _reporter(*, profile_id: str, cooldown_seconds: int):
        reported.append({"profile_id": profile_id, "secs": cooldown_seconds})

    profiles = [{"profile_id": "prof-429", "credential_source": "secret_ref"}]
    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(profiles),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_reporter,
        workflow_id="wf-429",
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    await adapter.start(
        AgentExecutionRequest(
            agentKind="managed",
            agentId="claude_code",
            executionProfileRef="prof-429",
            correlationId="corr-429",
            idempotencyKey="idem-429",
        )
    )
    await adapter.report_429_cooldown(cooldown_seconds=600)
    assert len(reported) == 1
    assert reported[0]["profile_id"] == "prof-429"
    assert reported[0]["secs"] == 600

async def test_report_429_cooldown_raises_without_active_profile():
    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-429-noactive",
    )
    with pytest.raises(ValueError, match="profile_id is required"):
        await adapter.report_429_cooldown(cooldown_seconds=300)

# ---------------------------------------------------------------------------
# provider_profile_list activity tests (integration against in-memory SQLite DB)
# ---------------------------------------------------------------------------

@asynccontextmanager
async def _patched_session_context(session_factory):
    """Yield a session from *session_factory* as an async-context-manager.

    Used to monkeypatch ``get_async_session_context`` so that the
    ``provider_profile_list`` activity method hits the in-memory SQLite DB
    instead of the real Postgres connection string.
    """
    async with session_factory() as session:
        yield session

async def test_provider_profile_list_returns_enabled_profiles(tmp_path: Path):
    async with _in_memory_db(tmp_path) as session_factory:
        async with session_factory() as session:
            session.add(
                ManagedAgentProviderProfile(
                    profile_id="gprofile-1",
                    runtime_id="claude_code",
                    provider_id="anthropic",
                    credential_source=ProviderCredentialSource.OAUTH_VOLUME,
                    runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
                    volume_ref="oauth-volume://claude",
                    volume_mount_path="/home/app/.claude",
                    account_label="primary",
                    # #3821: backend-derived isolation policy for
                    # claude_code/anthropic/oauth.
                    clear_env_keys=[
                        "ANTHROPIC_API_KEY",
                        "ANTHROPIC_AUTH_TOKEN",
                        "ANTHROPIC_BASE_URL",
                        "CLAUDE_API_KEY",
                        "OPENAI_API_KEY",
                    ],
                    max_parallel_runs=1,
                    cooldown_after_429_seconds=300,
                    rate_limit_policy=ManagedAgentRateLimitPolicy.BACKOFF,
                    enabled=True,
                    auth_state=ProviderProfileAuthState.CONNECTED,
                    last_auth_method=ProviderProfileAuthMethod.OAUTH_VOLUME,
                )
            )
            session.add(
                ManagedAgentProviderProfile(
                    profile_id="gprofile-disabled",
                    runtime_id="claude_code",
                    provider_id="anthropic",
                    credential_source=ProviderCredentialSource.SECRET_REF,
                    runtime_materialization_mode=RuntimeMaterializationMode.ENV_BUNDLE,
                    max_parallel_runs=1,
                    cooldown_after_429_seconds=300,
                    rate_limit_policy=ManagedAgentRateLimitPolicy.BACKOFF,
                    enabled=False,
                )
            )
            await session.commit()

        service = TemporalArtifactService(
            TemporalArtifactRepository(session),
            store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
        )
        activities = TemporalArtifactActivities(service)

        import api_service.db.base as _db_base_mod

        orig = _db_base_mod.get_async_session_context
        _db_base_mod.get_async_session_context = lambda: _patched_session_context(session_factory)
        try:
            result = await activities.provider_profile_list(runtime_id="claude_code")
        finally:
            _db_base_mod.get_async_session_context = orig

        assert "profiles" in result
        profiles = result["profiles"]
        assert len(profiles) == 1
        assert profiles[0]["profile_id"] == "gprofile-1"
        assert isinstance(profiles[0]["profile_version"], str)
        assert profiles[0]["profile_version"]
        assert profiles[0]["credential_source"] == "oauth_volume"
        assert profiles[0]["enabled"] is True
        assert profiles[0]["auth_state"] == "connected"
        assert profiles[0]["max_parallel_runs"] == 1
        assert {status["profile_id"] for status in result["profile_statuses"]} == {
            "gprofile-1",
            "gprofile-disabled",
        }
        disabled_status = next(
            status
            for status in result["profile_statuses"]
            if status["profile_id"] == "gprofile-disabled"
        )
        assert disabled_status["launch_ready"] is False

async def test_provider_profile_list_returns_empty_for_unknown_runtime(tmp_path: Path):
    async with _in_memory_db(tmp_path) as session_factory:
        service = TemporalArtifactService(
            TemporalArtifactRepository(session_factory()),
            store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
        )
        activities = TemporalArtifactActivities(service)

        import api_service.db.base as _db_base_mod

        orig = _db_base_mod.get_async_session_context
        _db_base_mod.get_async_session_context = lambda: _patched_session_context(session_factory)
        try:
            result = await activities.provider_profile_list(runtime_id="nonexistent_runtime")
        finally:
            _db_base_mod.get_async_session_context = orig

        assert result == {"profiles": [], "profile_statuses": [], "scopes": []}

async def test_provider_profile_list_filters_by_runtime_id(tmp_path: Path):
    async with _in_memory_db(tmp_path) as session_factory:
        async with session_factory() as session:
            for runtime, pid in [("codex_cli", "g1"), ("claude_code", "c1")]:
                provider_id = "openai" if runtime == "codex_cli" else "anthropic"
                secret_role = (
                    "openai_api_key"
                    if runtime == "codex_cli"
                    else "anthropic_api_key"
                )
                env_key = "OPENAI_API_KEY" if runtime == "codex_cli" else "ANTHROPIC_API_KEY"
                session.add(
                    ManagedAgentProviderProfile(
                        profile_id=pid,
                        runtime_id=runtime,
                        provider_id=provider_id,
                        credential_source=ProviderCredentialSource.SECRET_REF,
                        runtime_materialization_mode=RuntimeMaterializationMode.API_KEY_ENV,
                        secret_refs={secret_role: f"env://{env_key}"},
                        # #3821: backend-derived isolation policy for the
                        # row's runtime/provider/api_key contract.
                        clear_env_keys=(
                            [
                                "OPENAI_BASE_URL",
                                "OPENAI_ORG_ID",
                                "OPENAI_PROJECT",
                                "MINIMAX_API_KEY",
                            ]
                            if runtime == "codex_cli"
                            else [
                                "ANTHROPIC_AUTH_TOKEN",
                                "ANTHROPIC_BASE_URL",
                                "CLAUDE_API_KEY",
                                "OPENAI_API_KEY",
                            ]
                        ),
                        max_parallel_runs=1,
                        cooldown_after_429_seconds=300,
                        rate_limit_policy=ManagedAgentRateLimitPolicy.QUEUE,
                        enabled=True,
                        auth_state=ProviderProfileAuthState.CONNECTED,
                        last_auth_method=ProviderProfileAuthMethod.SECRET_REF,
                    )
                )
            await session.commit()

        service = TemporalArtifactService(
            TemporalArtifactRepository(session),
            store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
        )
        activities = TemporalArtifactActivities(service)

        import api_service.db.base as _db_base_mod

        orig = _db_base_mod.get_async_session_context
        _db_base_mod.get_async_session_context = lambda: _patched_session_context(session_factory)
        try:
            result = await activities.provider_profile_list(runtime_id="claude_code")
        finally:
            _db_base_mod.get_async_session_context = orig

        profiles = result["profiles"]
        assert len(profiles) == 1
        assert profiles[0]["profile_id"] == "c1"

async def test_provider_profile_list_filters_to_launch_ready_profiles(
    tmp_path: Path,
):
    """MM-877: manager sync must exclude setup stubs and not-ready profiles."""
    async with _in_memory_db(tmp_path) as session_factory:
        async with session_factory() as session:
            session.add_all(
                [
                    ManagedAgentProviderProfile(
                        profile_id="ready-secret",
                        runtime_id="codex_cli",
                        provider_id="openai",
                        credential_source=ProviderCredentialSource.SECRET_REF,
                        runtime_materialization_mode=RuntimeMaterializationMode.API_KEY_ENV,
                        secret_refs={"openai_api_key": "env://OPENAI_API_KEY"},
                        # #3821: backend-derived isolation policy for
                        # codex_cli/openai/api_key.
                        clear_env_keys=[
                            "OPENAI_BASE_URL",
                            "OPENAI_ORG_ID",
                            "OPENAI_PROJECT",
                            "MINIMAX_API_KEY",
                        ],
                        max_parallel_runs=1,
                        cooldown_after_429_seconds=300,
                        rate_limit_policy=ManagedAgentRateLimitPolicy.BACKOFF,
                        enabled=True,
                        auth_state=ProviderProfileAuthState.CONNECTED,
                        last_auth_method=ProviderProfileAuthMethod.SECRET_REF,
                    ),
                    ManagedAgentProviderProfile(
                        profile_id="disabled-setup-stub",
                        runtime_id="codex_cli",
                        credential_source=ProviderCredentialSource.NONE,
                        runtime_materialization_mode=RuntimeMaterializationMode.COMPOSITE,
                        max_parallel_runs=1,
                        cooldown_after_429_seconds=300,
                        rate_limit_policy=ManagedAgentRateLimitPolicy.BACKOFF,
                        enabled=False,
                        auth_state=ProviderProfileAuthState.NOT_CONFIGURED,
                    ),
                    ManagedAgentProviderProfile(
                        profile_id="connected-secret-without-binding",
                        runtime_id="codex_cli",
                        credential_source=ProviderCredentialSource.SECRET_REF,
                        runtime_materialization_mode=RuntimeMaterializationMode.ENV_BUNDLE,
                        max_parallel_runs=1,
                        cooldown_after_429_seconds=300,
                        rate_limit_policy=ManagedAgentRateLimitPolicy.BACKOFF,
                        enabled=True,
                        auth_state=ProviderProfileAuthState.CONNECTED,
                        last_auth_method=ProviderProfileAuthMethod.SECRET_REF,
                    ),
                    ManagedAgentProviderProfile(
                        profile_id="connected-oauth-without-volume",
                        runtime_id="codex_cli",
                        credential_source=ProviderCredentialSource.OAUTH_VOLUME,
                        runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
                        volume_mount_path="/mnt/auth",
                        max_parallel_runs=1,
                        cooldown_after_429_seconds=300,
                        rate_limit_policy=ManagedAgentRateLimitPolicy.BACKOFF,
                        enabled=True,
                        auth_state=ProviderProfileAuthState.CONNECTED,
                        last_auth_method=ProviderProfileAuthMethod.OAUTH_VOLUME,
                    ),
                ]
            )
            await session.commit()

        service = TemporalArtifactService(
            TemporalArtifactRepository(session),
            store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
        )
        activities = TemporalArtifactActivities(service)

        import api_service.db.base as _db_base_mod

        orig = _db_base_mod.get_async_session_context
        _db_base_mod.get_async_session_context = lambda: _patched_session_context(
            session_factory
        )
        try:
            result = await activities.provider_profile_list(runtime_id="codex_cli")
        finally:
            _db_base_mod.get_async_session_context = orig

        assert [profile["profile_id"] for profile in result["profiles"]] == [
            "ready-secret"
        ]
        assert {
            status["profile_id"] for status in result["profile_statuses"]
        } == {
            "ready-secret",
            "disabled-setup-stub",
            "connected-secret-without-binding",
            "connected-oauth-without-volume",
        }


async def test_provider_profile_list_includes_unavailable_profiles_with_leases(
    tmp_path: Path,
):
    """Lease recovery retains disabled/unready owners without routing to them."""
    async with _in_memory_db(tmp_path) as session_factory:
        async with session_factory() as session:
            session.add_all(
                [
                    ManagedAgentProviderProfile(
                        profile_id="disabled-leased",
                        runtime_id="codex_cli",
                        credential_source=ProviderCredentialSource.OAUTH_VOLUME,
                        runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
                        max_parallel_runs=1,
                        cooldown_after_429_seconds=300,
                        rate_limit_policy=ManagedAgentRateLimitPolicy.BACKOFF,
                        enabled=False,
                        auth_state=ProviderProfileAuthState.CONNECTED,
                        last_auth_method=ProviderProfileAuthMethod.OAUTH_VOLUME,
                    ),
                    ManagedAgentProviderProfile(
                        profile_id="unready-leased",
                        runtime_id="codex_cli",
                        credential_source=ProviderCredentialSource.OAUTH_VOLUME,
                        runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
                        max_parallel_runs=1,
                        cooldown_after_429_seconds=300,
                        rate_limit_policy=ManagedAgentRateLimitPolicy.BACKOFF,
                        enabled=True,
                        auth_state=ProviderProfileAuthState.CONNECTED,
                        last_auth_method=ProviderProfileAuthMethod.OAUTH_VOLUME,
                    ),
                    ProviderProfileSlotLease(
                        runtime_id="codex_cli",
                        workflow_id="disabled-owner",
                        profile_id="disabled-leased",
                    ),
                    ProviderProfileSlotLease(
                        runtime_id="codex_cli",
                        workflow_id="unready-owner",
                        profile_id="unready-leased",
                    ),
                ]
            )
            await session.commit()

        service = TemporalArtifactService(
            TemporalArtifactRepository(session),
            store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
        )
        activities = TemporalArtifactActivities(service)

        import api_service.db.base as _db_base_mod

        orig = _db_base_mod.get_async_session_context
        _db_base_mod.get_async_session_context = lambda: _patched_session_context(
            session_factory
        )
        try:
            result = await activities.provider_profile_list(runtime_id="codex_cli")
        finally:
            _db_base_mod.get_async_session_context = orig

        profiles = {
            profile["profile_id"]: profile for profile in result["profiles"]
        }
        assert set(profiles) == {"disabled-leased", "unready-leased"}
        assert profiles["disabled-leased"]["enabled"] is False
        assert profiles["disabled-leased"]["launch_ready"] is False
        assert profiles["unready-leased"]["enabled"] is True
        assert profiles["unready-leased"]["launch_ready"] is False

async def test_provider_profile_list_preserves_secret_ref_materialization_fields(
    tmp_path: Path,
):
    async with _in_memory_db(tmp_path) as session_factory:
        async with session_factory() as session:
            session.add(
                ManagedAgentProviderProfile(
                    profile_id="claude-minimax",
                    runtime_id="claude_code",
                    provider_id="minimax",
                    credential_source=ProviderCredentialSource.SECRET_REF,
                    runtime_materialization_mode=RuntimeMaterializationMode.ENV_BUNDLE,
                    secret_refs={"provider_api_key": "env://MINIMAX_API_KEY"},
                    clear_env_keys=[
                        "ANTHROPIC_API_KEY",
                        "ANTHROPIC_AUTH_TOKEN",
                        "ANTHROPIC_BASE_URL",
                        "MINIMAX_API_KEY",
                    ],
                    env_template={
                        "ANTHROPIC_AUTH_TOKEN": {
                            "from_secret_ref": "provider_api_key"
                        },
                        "ANTHROPIC_BASE_URL": "https://api.minimax.io/anthropic",
                        "ANTHROPIC_MODEL": "MiniMax-M2.7",
                    },
                    max_parallel_runs=1,
                    cooldown_after_429_seconds=300,
                    rate_limit_policy=ManagedAgentRateLimitPolicy.BACKOFF,
                    enabled=True,
                    auth_state=ProviderProfileAuthState.CONNECTED,
                    last_auth_method=ProviderProfileAuthMethod.SECRET_REF,
                )
            )
            await session.commit()

        service = TemporalArtifactService(
            TemporalArtifactRepository(session),
            store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
        )
        activities = TemporalArtifactActivities(service)

        import api_service.db.base as _db_base_mod

        orig = _db_base_mod.get_async_session_context
        _db_base_mod.get_async_session_context = lambda: _patched_session_context(
            session_factory
        )
        try:
            result = await activities.provider_profile_list(runtime_id="claude_code")
        finally:
            _db_base_mod.get_async_session_context = orig

        profiles = result["profiles"]
        assert len(profiles) == 1
        assert profiles[0]["profile_id"] == "claude-minimax"
        assert profiles[0]["secret_refs"] == {
            "provider_api_key": "env://MINIMAX_API_KEY"
        }
        assert profiles[0]["clear_env_keys"] == [
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "MINIMAX_API_KEY",
        ]
        assert profiles[0]["env_template"] == {
            "ANTHROPIC_AUTH_TOKEN": {
                "from_secret_ref": "provider_api_key"
            },
            "ANTHROPIC_BASE_URL": "https://api.minimax.io/anthropic",
            "ANTHROPIC_MODEL": "MiniMax-M2.7",
        }

async def test_provider_profile_list_preserves_path_aware_codex_materialization_fields(
    tmp_path: Path,
):
    async with _in_memory_db(tmp_path) as session_factory:
        async with session_factory() as session:
            session.add(
                ManagedAgentProviderProfile(
                    profile_id="codex-openrouter",
                    runtime_id="codex_cli",
                    provider_id="openrouter",
                    provider_label="OpenRouter",
                    credential_source=ProviderCredentialSource.SECRET_REF,
                    runtime_materialization_mode=RuntimeMaterializationMode.COMPOSITE,
                    secret_refs={"provider_api_key": "env://OPENROUTER_API_KEY"},
                    clear_env_keys=[
                        "OPENAI_API_KEY",
                        "OPENAI_BASE_URL",
                        "OPENROUTER_API_KEY",
                    ],
                    env_template={
                        "OPENROUTER_API_KEY": {
                            "from_secret_ref": "provider_api_key"
                        }
                    },
                    file_templates=[
                        {
                            "path": "{{runtime_support_dir}}/codex-home/config.toml",
                            "format": "toml",
                            "merge_strategy": "replace",
                            "content_template": {
                                "model_provider": "openrouter"
                            },
                        }
                    ],
                    home_path_overrides={
                        "CODEX_HOME": "{{runtime_support_dir}}/codex-home"
                    },
                    command_behavior={
                        "suppress_default_model_flag": True,
                        "billing": {
                            "inputPerMillionUsd": 0.2,
                            "outputPerMillionUsd": 0.8,
                        },
                    },
                    max_parallel_runs=4,
                    cooldown_after_429_seconds=300,
                    rate_limit_policy=ManagedAgentRateLimitPolicy.BACKOFF,
                    enabled=True,
                    auth_state=ProviderProfileAuthState.CONNECTED,
                    last_auth_method=ProviderProfileAuthMethod.SECRET_REF,
                )
            )
            await session.commit()

        service = TemporalArtifactService(
            TemporalArtifactRepository(session),
            store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
        )
        activities = TemporalArtifactActivities(service)

        import api_service.db.base as _db_base_mod

        orig = _db_base_mod.get_async_session_context
        _db_base_mod.get_async_session_context = lambda: _patched_session_context(
            session_factory
        )
        try:
            result = await activities.provider_profile_list(runtime_id="codex_cli")
        finally:
            _db_base_mod.get_async_session_context = orig

        profiles = result["profiles"]
        assert len(profiles) == 1
        assert profiles[0]["provider_label"] == "OpenRouter"
        assert profiles[0]["env_template"] == {
            "OPENROUTER_API_KEY": {"from_secret_ref": "provider_api_key"}
        }
        assert profiles[0]["file_templates"] == [
            {
                "path": "{{runtime_support_dir}}/codex-home/config.toml",
                "format": "toml",
                "merge_strategy": "replace",
                "content_template": {"model_provider": "openrouter"},
            }
        ]
        assert profiles[0]["home_path_overrides"] == {
            "CODEX_HOME": "{{runtime_support_dir}}/codex-home"
        }
        assert profiles[0]["command_behavior"] == {
            "suppress_default_model_flag": True,
            "billing": {
                "inputPerMillionUsd": 0.2,
                "outputPerMillionUsd": 0.8,
            },
        }
        assert profiles[0]["billing"] == {
            "inputPerMillionUsd": 0.2,
            "outputPerMillionUsd": 0.8,
        }


def _launch_ready_claude_profile(**tier_fields: Any) -> ManagedAgentProviderProfile:
    return ManagedAgentProviderProfile(
        profile_id="claude-tiers",
        runtime_id="claude_code",
        provider_id="anthropic",
        credential_source=ProviderCredentialSource.OAUTH_VOLUME,
        runtime_materialization_mode=RuntimeMaterializationMode.OAUTH_HOME,
        volume_ref="oauth-volume://claude",
        volume_mount_path="/home/app/.claude",
        clear_env_keys=[
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "CLAUDE_API_KEY",
            "OPENAI_API_KEY",
        ],
        max_parallel_runs=1,
        cooldown_after_429_seconds=300,
        rate_limit_policy=ManagedAgentRateLimitPolicy.BACKOFF,
        enabled=True,
        auth_state=ProviderProfileAuthState.CONNECTED,
        last_auth_method=ProviderProfileAuthMethod.OAUTH_VOLUME,
        **tier_fields,
    )


async def _list_claude_profiles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, session: AsyncSession
) -> list[dict[str, Any]]:
    import api_service.db.base as _db_base_mod

    @asynccontextmanager
    async def _session_context():
        yield session

    monkeypatch.setattr(_db_base_mod, "get_async_session_context", _session_context)
    activities = TemporalArtifactActivities(
        TemporalArtifactService(
            TemporalArtifactRepository(session),
            store=LocalTemporalArtifactStore(tmp_path / "artifacts"),
        )
    )
    result = await activities.provider_profile_list(runtime_id="claude_code")
    return result["profiles"]


_RUNTIME_DEFAULT_TIER = {
    "label": "Runtime default",
    "model": None,
    "effort": None,
    "parameters": {},
    "annotations": {},
}


_LEGACY_DEFAULT_TIER = {
    "label": "Legacy default",
    "model": "claude-legacy-model",
    "effort": "high",
    "parameters": {},
    "annotations": {},
}


@pytest.mark.parametrize(
    ("stored_tiers", "stored_default_tier"),
    [
        pytest.param([], 1, id="empty-tiers"),
        pytest.param([_RUNTIME_DEFAULT_TIER], 1, id="runtime-default-placeholder"),
        pytest.param([_LEGACY_DEFAULT_TIER], None, id="missing-default-tier"),
    ],
)
async def test_provider_profile_list_snapshot_normalizes_legacy_model_tiers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    stored_tiers: list[dict[str, Any]],
    stored_default_tier: int | None,
):
    async with _in_memory_db(tmp_path) as session_factory:
        async with session_factory() as session:
            session.add(
                _launch_ready_claude_profile(
                    default_model="claude-legacy-model",
                    default_effort="high",
                    model_tiers=stored_tiers,
                    default_model_tier=1,
                )
            )
            await session.commit()

        # default_model_tier is NOT NULL, so a legacy row without a default is
        # simulated on an unflushed identity-map instance the activity loads.
        async with session_factory(autoflush=False) as session:
            row = await session.get(ManagedAgentProviderProfile, "claude-tiers")
            row.default_model_tier = stored_default_tier
            profiles = await _list_claude_profiles(monkeypatch, tmp_path, session)

    assert len(profiles) == 1
    assert profiles[0]["model_tiers"] == [_LEGACY_DEFAULT_TIER]
    assert profiles[0]["default_model_tier"] == 1
    assert profiles[0]["default_model"] == "claude-legacy-model"
    assert profiles[0]["default_effort"] == "high"


async def test_provider_profile_list_snapshot_keeps_explicit_model_tier_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    explicit_tiers = [
        {
            "label": label,
            "model": model,
            "effort": effort,
            "parameters": {},
            "annotations": {},
        }
        for label, model, effort in (
            ("Plan", "claude-opus", "high"),
            ("Implement", "claude-sonnet", "medium"),
            ("Review", "claude-haiku", "low"),
        )
    ]
    async with _in_memory_db(tmp_path) as session_factory:
        async with session_factory() as session:
            session.add(
                _launch_ready_claude_profile(
                    default_model="claude-legacy-model",
                    default_effort="xhigh",
                    model_tiers=explicit_tiers,
                    default_model_tier=2,
                )
            )
            await session.commit()

        async with session_factory() as session:
            profiles = await _list_claude_profiles(monkeypatch, tmp_path, session)

    assert len(profiles) == 1
    assert profiles[0]["model_tiers"] == explicit_tiers
    assert profiles[0]["default_model_tier"] == 2


# ---------------------------------------------------------------------------
# Store-backed status / fetch_result tests
# ---------------------------------------------------------------------------

async def test_status_reads_from_store(tmp_path: Path):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-status-1",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-store",
        run_store=store,
    )

    status = await adapter.status("run-status-1")
    assert status.status == "completed"
    assert status.agent_id == "claude_code"

async def test_status_falls_back_to_stub_without_store():
    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-nostub",
    )

    status = await adapter.status("nonexistent")
    assert status.status == "running"  # stub default

async def test_fetch_result_reads_from_store(tmp_path: Path):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-1",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            log_artifact_ref="artifact://logs/stdout",
            diagnostics_ref="artifact://diag/123",
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result",
        run_store=store,
    )

    result = await adapter.fetch_result("run-result-1")
    assert result.failure_class is None
    assert "artifact://logs/stdout" in result.output_refs
    assert "artifact://diag/123" in result.output_refs


async def test_fetch_result_surfaces_auto_publish_evidence_for_fix_comments(
    tmp_path: Path,
):
    from datetime import UTC, datetime, timedelta

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.publish_auto_evidence import (
        parse_auto_publish_evidence,
    )
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    artifacts_path = workspace_path / "artifacts"
    artifacts_path.mkdir(parents=True)
    started_at = datetime.now(tz=UTC) - timedelta(seconds=1)
    (artifacts_path / "publish_result.json").write_text(
        (
            "{\n"
            '  "schemaVersion": "moonmind.publish.auto.v1",\n'
            '  "mode": "auto",\n'
            '  "owner": "agent",\n'
            '  "skillId": "fix-comments",\n'
            '  "executionRef": "workflow:run:fix-comments:execution:1",\n'
            '  "status": "verified",\n'
            '  "action": "push",\n'
            '  "repository": "MoonLadderStudios/Tactics",\n'
            '  "branch": "codex/dnd-barbarian-class-design-20260705",\n'
            '  "localHead": "96ff4e3852352a8afab9e4251d0221bda5acefea",\n'
            '  "remoteBranchHead": "96ff4e3852352a8afab9e4251d0221bda5acefea",\n'
            '  "remoteVerified": true,\n'
            '  "pushed": true,\n'
            '  "merged": false,\n'
            '  "prUrl": null,\n'
            '  "blockedReason": null,\n'
            '  "rawLog": "must not enter Temporal metadata",\n'
            '  "verificationCommands": [\n'
            '    "git rev-parse HEAD",\n'
            '    "git ls-remote origin refs/heads/codex/dnd-barbarian-class-design-20260705"\n'
            "  ]\n"
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-fix-comments-publish-evidence",
            agent_id="codex_cli",
            runtime_id="codex_cli",
            status="completed",
            started_at=started_at,
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-fix-comments-publish-evidence",
        run_store=store,
    )

    direct_result = await adapter.fetch_result(
        "run-result-fix-comments-publish-evidence"
    )
    assert "publishResult" not in direct_result.metadata

    result = await adapter.fetch_result(
        "run-result-fix-comments-publish-evidence",
        include_workspace_auto_publish_evidence=True,
    )

    publish_result = result.metadata["publishResult"]
    assert result.failure_class is None
    assert publish_result["skillId"] == "fix-comments"
    assert publish_result["pushed"] is True
    assert "rawLog" not in publish_result
    assert (
        parse_auto_publish_evidence(publish_result).finish_code
        == "PUBLISHED_BRANCH"
    )


async def test_fetch_result_ignores_stale_auto_publish_evidence(
    tmp_path: Path,
):
    import os
    from datetime import UTC, datetime, timedelta

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    artifacts_path = workspace_path / "artifacts"
    artifacts_path.mkdir(parents=True)
    publish_path = artifacts_path / "publish_result.json"
    publish_path.write_text(
        (
            "{\n"
            '  "schemaVersion": "moonmind.publish.auto.v1",\n'
            '  "mode": "auto",\n'
            '  "owner": "agent",\n'
            '  "skillId": "fix-comments",\n'
            '  "executionRef": "workflow:run:fix-comments:execution:1",\n'
            '  "status": "verified",\n'
            '  "action": "push",\n'
            '  "repository": "MoonLadderStudios/Tactics",\n'
            '  "branch": "codex/dnd-barbarian-class-design-20260705",\n'
            '  "localHead": "96ff4e3852352a8afab9e4251d0221bda5acefea",\n'
            '  "remoteBranchHead": "96ff4e3852352a8afab9e4251d0221bda5acefea",\n'
            '  "remoteVerified": true,\n'
            '  "pushed": true,\n'
            '  "merged": false,\n'
            '  "prUrl": null,\n'
            '  "blockedReason": null,\n'
            '  "verificationCommands": ["git rev-parse HEAD"]\n'
            "}\n"
        ),
        encoding="utf-8",
    )
    started_at = datetime.now(tz=UTC)
    stale_time = (started_at - timedelta(minutes=5)).timestamp()
    os.utime(publish_path, (stale_time, stale_time))

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-stale-publish-evidence",
            agent_id="codex_cli",
            runtime_id="codex_cli",
            status="completed",
            started_at=started_at,
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-stale-publish-evidence",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-stale-publish-evidence",
        include_workspace_auto_publish_evidence=True,
    )

    assert "publishResult" not in result.metadata


async def test_fetch_result_does_not_bypass_pr_resolver_publish_normalization(
    tmp_path: Path,
):
    from datetime import UTC, datetime, timedelta

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    resolver_dir = workspace_path / "var" / "pr_resolver"
    artifact_dir = workspace_path / "artifacts"
    resolver_dir.mkdir(parents=True)
    artifact_dir.mkdir(parents=True)
    (resolver_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "merged",\n'
            '  "merge_outcome": "merged",\n'
            '  "mergeAutomationDisposition": "merged"\n'
            "}\n"
        ),
        encoding="utf-8",
    )
    (artifact_dir / "publish_result.json").write_text(
        (
            "{\n"
            '  "schemaVersion": "moonmind.publish.auto.v1",\n'
            '  "mode": "auto",\n'
            '  "owner": "agent",\n'
            '  "skillId": "pr-resolver",\n'
            '  "executionRef": "workflow:run:pr-resolver:execution:1",\n'
            '  "status": "verified",\n'
            '  "action": "merge",\n'
            '  "repository": "MoonLadderStudios/MoonMind",\n'
            '  "branch": "codex/fix-auto-publish-evidence-adapter",\n'
            '  "remoteVerified": true,\n'
            '  "pushed": false,\n'
            '  "merged": true,\n'
            '  "prUrl": null,\n'
            '  "blockedReason": null,\n'
            '  "verificationCommands": ["gh pr view 3008"]\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-invalid-publish-evidence",
            agent_id="codex_cli",
            runtime_id="codex_cli",
            status="completed",
            started_at=datetime.now(tz=UTC) - timedelta(seconds=1),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-invalid-publish-evidence",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-invalid-publish-evidence",
        pr_resolver_expected=True,
        include_workspace_auto_publish_evidence=True,
    )

    assert result.metadata["mergeAutomationDisposition"] == "merged"
    assert "publishResult" not in result.metadata


async def test_fetch_result_marks_failed_pr_resolver_artifact_as_failure(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    artifacts_path = workspace_path / "artifacts"
    artifacts_path.mkdir(parents=True)
    (artifacts_path / "pr_resolver_result.json").write_text(
        (
            "{\n"
            '  "status": "failed",\n'
            '  "final_reason": "no pull requests found for branch",\n'
            '  "next_step": "manual_review"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-failure",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-failure",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-failure", pr_resolver_expected=True
    )
    assert result.failure_class == "execution_error"
    assert result.summary is not None
    assert "pr-resolver reported status 'failed'" in result.summary
    assert "manual_review" in result.summary
    # The failure is the Skill's validated verdict, so the parent must not
    # retry it as a generic runtime failure.
    assert result.metadata["prResolverTerminalVerdictApplied"] is True


async def test_fetch_result_keeps_runtime_failure_beside_a_resolver_verdict(
    tmp_path: Path,
):
    """A specific runtime failure is not relabeled as the Skill's verdict.

    The artifact is still reported, but the parent needs to know the failure
    it sees is the runtime's, so its bounded retry stays available.
    """
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "blocked",\n'
            '  "final_reason": "deferred_comments",\n'
            '  "next_step": "manual_review"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-runtime-failure-beside-verdict",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="failed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
            failure_class="execution_error",
            error_message="Model stream disconnected before completion",
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-runtime-failure-beside-verdict",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-runtime-failure-beside-verdict", pr_resolver_expected=True
    )

    assert result.failure_class == "execution_error"
    assert "reported status 'blocked'" not in (result.summary or "")
    assert result.metadata["mergeAutomationDisposition"] == "manual_review"
    assert "prResolverTerminalVerdictApplied" not in result.metadata

async def test_fetch_result_treats_pr_resolver_reenter_gate_as_continuation(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "attempts_exhausted",\n'
            '  "mergeAutomationDisposition": "reenter_gate",\n'
            '  "final_reason": "actionable_comments",\n'
            '  "next_step": "run_fix_comments_skill"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-blocked",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-blocked",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-blocked",
        pr_resolver_expected=True,
        pr_resolver_merge_gate_owned=True,
    )
    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "reenter_gate"


async def test_fetch_result_treats_pr_resolver_review_request_as_continuation(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "schema_version": "moonmind.pr-resolver-result.v1",\n'
            '  "status": "blocked",\n'
            '  "mergeAutomationDisposition": "request_review",\n'
            '  "final_reason": "fresh_review_required_after_remediation",\n'
            '  "next_step": "request_automated_review"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-review-request",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-review-request",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-review-request",
        pr_resolver_expected=True,
        pr_resolver_merge_gate_owned=True,
    )

    assert result.failure_class is None
    assert result.provider_error_code is None
    assert result.metadata["mergeAutomationDisposition"] == "request_review"


async def test_fetch_result_derives_pr_resolver_reenter_gate_from_next_step(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "blocked",\n'
            '  "final_reason": "ci_running",\n'
            '  "next_step": "retry_finalize_after_backoff"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-ci-wait",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-ci-wait",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-ci-wait",
        pr_resolver_expected=True,
        pr_resolver_merge_gate_owned=True,
    )
    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "reenter_gate"

async def test_fetch_result_reports_standalone_pr_resolver_next_step_as_failure(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "attempts_exhausted",\n'
            '  "mergeAutomationDisposition": "reenter_gate",\n'
            '  "final_reason": "ci_failures",\n'
            '  "next_step": "run_fix_ci_skill"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-standalone-ci",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-standalone-ci",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-standalone-ci",
        pr_resolver_expected=True,
    )

    assert result.failure_class == "execution_error"
    assert result.summary is not None
    assert "pr-resolver reported status 'attempts_exhausted'" in result.summary
    assert "ci_failures" in result.summary
    assert "next_step=run_fix_ci_skill" in result.summary
    assert "mergeAutomationDisposition" not in result.metadata

async def test_fetch_result_normalizes_pr_resolver_reenter_values(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "blocked",\n'
            '  "mergeAutomationDisposition": "Reenter_Gate",\n'
            '  "final_reason": "actionable_comments",\n'
            '  "next_step": "RUN_FIX_COMMENTS_SKILL"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-mixed-case",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="failed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
            failure_class="execution_error",
            error_message="Process exited with code 3",
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-mixed-case",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-mixed-case",
        pr_resolver_expected=True,
        pr_resolver_merge_gate_owned=True,
    )
    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "reenter_gate"

async def test_fetch_result_prefers_terminal_status_over_skipped_merge_outcome(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "blocked",\n'
            '  "merge_outcome": "skipped",\n'
            '  "final_reason": "actionable_comments",\n'
            '  "next_step": "run_fix_comments_skill"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-blocked-skipped",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-blocked-skipped",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-blocked-skipped",
        pr_resolver_expected=True,
        pr_resolver_merge_gate_owned=True,
    )
    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "reenter_gate"

async def test_fetch_result_upgrades_generic_failed_exit_with_pr_result(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "attempts_exhausted",\n'
            '  "final_reason": "actionable_comments",\n'
            '  "next_step": "manual_review"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-generic-failed",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="failed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
            failure_class="execution_error",
            error_message="Process exited with code 1",
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-generic-failed",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-generic-failed", pr_resolver_expected=True
    )
    assert result.failure_class == "user_error"
    assert result.summary is not None
    assert "pr-resolver reported status 'attempts_exhausted'" in result.summary
    assert "manual_review" in result.summary

async def test_fetch_result_clears_generic_failed_exit_for_reenter_gate(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "attempts_exhausted",\n'
            '  "mergeAutomationDisposition": "reenter_gate",\n'
            '  "final_reason": "actionable_comments",\n'
            '  "next_step": "run_fix_comments_skill"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-generic-reenter",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="failed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
            failure_class="execution_error",
            error_message="Process exited with code 3",
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-generic-reenter",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-generic-reenter",
        pr_resolver_expected=True,
        pr_resolver_merge_gate_owned=True,
    )
    assert result.failure_class is None
    assert result.summary == "pr-resolver requested merge automation re-entry."
    assert result.metadata["mergeAutomationDisposition"] == "reenter_gate"

async def test_fetch_result_prefers_terminal_result_over_newer_attempt(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    attempts_dir = result_dir / "attempts"
    attempts_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "attempts_exhausted",\n'
            '  "final_reason": "merge_conflicts",\n'
            '  "next_step": "run_fix_merge_conflicts_skill"\n'
            "}\n"
        ),
        encoding="utf-8",
    )
    (attempts_dir / "finalize_attempt_3.json").write_text(
        (
            "{\n"
            '  "status": "blocked",\n'
            '  "final_reason": "ci_running",\n'
            '  "next_step": "retry_finalize_after_backoff",\n'
            '  "timestamp": "2026-04-05T17:01:30+00:00"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-latest-attempt",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-latest-attempt",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-latest-attempt",
        pr_resolver_expected=True,
        pr_resolver_merge_gate_owned=True,
    )
    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "reenter_gate"
    assert result.metadata["prResolverLatestAttempt"]["reason"] == "ci_running"

async def test_fetch_result_does_not_let_merged_attempt_override_terminal_failure(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    attempts_dir = result_dir / "attempts"
    attempts_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "attempts_exhausted",\n'
            '  "final_reason": "merge_conflicts",\n'
            '  "next_step": "manual_review"\n'
            "}\n"
        ),
        encoding="utf-8",
    )
    (attempts_dir / "finalize_attempt_4.json").write_text(
        (
            "{\n"
            '  "status": "merged",\n'
            '  "final_reason": "ci_complete",\n'
            '  "next_step": "done",\n'
            '  "timestamp": "2026-04-05T17:05:00+00:00"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-merged-attempt",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-merged-attempt",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-merged-attempt", pr_resolver_expected=True
    )
    assert result.failure_class == "execution_error"
    assert "attempts_exhausted" in (result.summary or "")
    assert result.metadata["mergeAutomationDisposition"] == "manual_review"

async def test_fetch_result_ignores_merged_pr_resolver_artifact(tmp_path: Path):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    artifacts_path = workspace_path / "artifacts"
    artifacts_path.mkdir(parents=True)
    (artifacts_path / "pr_resolver_result.json").write_text(
        "{\n  \"status\": \"merged\",\n  \"next_step\": \"done\"\n}\n",
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-merged",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-merged",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-merged", pr_resolver_expected=True
    )
    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "merged"

async def test_fetch_result_maps_final_outcome_pr_resolver_result(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    artifacts_path = workspace_path / "artifacts"
    artifacts_path.mkdir(parents=True)
    (artifacts_path / "pr_resolver_result.json").write_text(
        (
            "{\n"
            '  "pr": 1652,\n'
            '  "url": "https://github.com/MoonLadderStudios/Tactics/pull/1652",\n'
            '  "actions": ["enabled auto-merge with merge method"],\n'
            '  "finalOutcome": "merged",\n'
            '  "mergedAt": "2026-04-28T09:03:57Z",\n'
            '  "mergedBy": "nsticco"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-final-outcome",
            agent_id="codex_cli",
            runtime_id="codex_cli",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-final-outcome",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-final-outcome", pr_resolver_expected=True
    )
    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "merged"

async def test_fetch_result_maps_action_merged_pr_resolver_result(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    artifacts_path = workspace_path / "artifacts"
    artifacts_path.mkdir(parents=True)
    (artifacts_path / "pr_resolver_result.json").write_text(
        (
            "{\n"
            '  "pr": 1671,\n'
            '  "url": "https://github.com/MoonLadderStudios/Tactics/pull/1671",\n'
            '  "action": "merged",\n'
            '  "mergeMethod": "merge",\n'
            '  "mergedAt": "2026-04-29T10:01:45Z",\n'
            '  "mergeCommit": "f7ba84cf489824c2d2a321963f8aa0f8e78013d2"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-action-merged",
            agent_id="codex_cli",
            runtime_id="codex_cli",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-action-merged",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-action-merged", pr_resolver_expected=True
    )
    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "merged"

async def test_fetch_result_prefers_nested_terminal_status_over_action(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    artifacts_path = workspace_path / "artifacts"
    artifacts_path.mkdir(parents=True)
    (artifacts_path / "pr_resolver_result.json").write_text(
        (
            "{\n"
            '  "pr": 1672,\n'
            '  "url": "https://github.com/MoonLadderStudios/Tactics/pull/1672",\n'
            '  "action": "retry_finalize_after_backoff",\n'
            '  "final": {\n'
            '    "finalOutcome": "merged",\n'
            '    "headSha": "b00f1234"\n'
            "  }\n"
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-nested-terminal-with-action",
            agent_id="codex_cli",
            runtime_id="codex_cli",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-nested-terminal-with-action",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-nested-terminal-with-action",
        pr_resolver_expected=True,
    )
    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "merged"
    assert result.metadata["headSha"] == "b00f1234"

async def test_fetch_result_maps_merge_object_pr_resolver_result(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    artifacts_path = workspace_path / "artifacts"
    artifacts_path.mkdir(parents=True)
    (artifacts_path / "pr_resolver_result.json").write_text(
        (
            "{\n"
            '  "pr": 1654,\n'
            '  "url": "https://github.com/MoonLadderStudios/Tactics/pull/1654",\n'
            '  "branch": "149-initiative-current-cursor",\n'
            '  "actions": ["Enabled merge via gh pr merge --auto --merge"],\n'
            '  "merge": {\n'
            '    "state": "MERGED",\n'
            '    "merged_at": "2026-04-28T08:28:55Z",\n'
            '    "merge_commit": "d56a1c93f590b7b871242f950f7b499da5887bfc"\n'
            "  }\n"
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-merge-object",
            agent_id="codex_cli",
            runtime_id="codex_cli",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-merge-object",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-merge-object", pr_resolver_expected=True
    )
    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "merged"

async def test_fetch_result_prefers_explicit_pr_resolver_disposition(tmp_path: Path):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "merged",\n'
            '  "merge_outcome": "merged",\n'
            '  "mergeAutomationDisposition": "already_merged",\n'
            '  "reason": "ci_complete"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-explicit-disposition",
            agent_id="codex_cli",
            runtime_id="codex_cli",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-explicit-disposition",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-explicit-disposition", pr_resolver_expected=True
    )

    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "already_merged"

async def test_fetch_result_normalizes_pr_resolver_publish_result_evidence(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.publish_auto_evidence import (
        parse_auto_publish_evidence,
    )
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    artifact_dir = workspace_path / "artifacts"
    result_dir.mkdir(parents=True)
    artifact_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "merged",\n'
            '  "merge_outcome": "merged",\n'
            '  "mergeAutomationDisposition": "merged",\n'
            '  "executionRef": "workflow:run:pr-resolver:execution:1",\n'
            '  "reason": "ci_complete"\n'
            "}\n"
        ),
        encoding="utf-8",
    )
    (artifact_dir / "publish_result.json").write_text(
        (
            "{\n"
            '  "schemaVersion": "moonmind.publish.auto.v1",\n'
            '  "mode": "auto",\n'
            '  "owner": "agent",\n'
            '  "status": "published",\n'
            '  "action": "merge",\n'
            '  "repository": "MoonLadderStudios/MoonMind",\n'
            '  "prUrl": "https://github.com/MoonLadderStudios/MoonMind/pull/2970",\n'
            '  "branch": "fetch-jira-issue-mm-1107-through-the-det-25649d51",\n'
            '  "headSha": "51fc10087379596d08df45b9017724e6b81e2eb2",\n'
            '  "verification": {\n'
            '    "githubPrState": "MERGED",\n'
            '    "remoteHeadVerified": true,\n'
            '    "localTests": [\n'
            '      {"command": "./tools/test_unit.sh --dashboard-only", "status": "passed"}\n'
            "    ]\n"
            "  }\n"
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-publish-evidence",
            agent_id="codex_cli",
            runtime_id="codex_cli",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-publish-evidence",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-publish-evidence", pr_resolver_expected=True
    )

    publish_result = result.metadata["publishResult"]
    assert result.failure_class is None
    assert publish_result["status"] == "verified"
    assert publish_result["action"] == "merge"
    assert publish_result["skillId"] == "pr-resolver"
    assert publish_result["repository"] == "MoonLadderStudios/MoonMind"
    assert publish_result["merged"] is True
    assert (
        publish_result["prUrl"]
        == "https://github.com/MoonLadderStudios/MoonMind/pull/2970"
    )
    assert publish_result["verificationCommands"]
    assert parse_auto_publish_evidence(publish_result).finish_code == "PUBLISHED_PR"

async def test_fetch_result_fails_when_expected_pr_resolver_artifact_missing(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    workspace_path.mkdir()
    attempts = workspace_path / "var" / "pr_resolver" / "attempts"
    attempts.mkdir(parents=True)
    (attempts / "attempt-1.json").write_text(
        '{"status":"blocked","reason":"ci_running","next_step":"retry"}',
        encoding="utf-8",
    )
    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-missing-artifact",
            agent_id="codex_cli",
            runtime_id="codex_cli",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-missing-artifact",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-missing-artifact", pr_resolver_expected=True
    )

    assert result.failure_class == "execution_error"
    assert "pr-resolver execution incomplete" in (result.summary or "")
    assert "reported status 'blocked'" not in (result.summary or "")
    assert result.retry_recommendation == "retry_new_session"
    assert result.metadata["failureCode"] == "INCOMPLETE_TERMINAL_CONTRACT"
    assert result.metadata["contractId"] == "pr-resolver.v1"
    assert result.metadata["terminalResultPresent"] is False
    assert result.metadata["missingEvidence"] == ["var/pr_resolver/result.json"]
    assert result.metadata["latestAttemptRef"].endswith("attempt-1.json")
    assert result.metadata["prResolverLatestAttempt"]["reason"] == "ci_running"
    assert "mergeAutomationDisposition" not in result.metadata


async def test_fetch_result_omits_pr_resolver_metadata_when_not_expected(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    workspace_path.mkdir()
    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-batch-skill",
            agent_id="codex_cli",
            runtime_id="codex_cli",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )
    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-batch-skill",
        run_store=store,
    )

    result = await adapter.fetch_result("run-result-batch-skill")

    assert result.failure_class is None
    assert "contractId" not in result.metadata
    assert "failureCode" not in result.metadata
    assert "terminalResultPresent" not in result.metadata
    assert "missingEvidence" not in result.metadata


async def test_fetch_result_fails_when_pr_resolver_artifact_and_attempts_missing(
    tmp_path: Path,
):
    from datetime import datetime, timezone

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    workspace_path.mkdir()
    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-no-evidence",
            agent_id="codex_cli",
            runtime_id="codex_cli",
            status="completed",
            started_at=datetime.now(tz=timezone.utc),
            workspace_path=str(workspace_path),
        )
    )
    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-no-evidence",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-no-evidence",
        pr_resolver_expected=True,
        pr_resolver_merge_gate_owned=True,
    )

    assert result.failure_class == "execution_error"
    assert result.retry_recommendation == "continue_same_session"
    assert result.metadata["failureCode"] == "INCOMPLETE_TERMINAL_CONTRACT"
    assert result.metadata["missingEvidence"] == ["var/pr_resolver/result.json"]
    assert "latestAttemptRef" not in result.metadata

async def test_fetch_result_maps_final_state_merged_pr_resolver_artifact_metadata(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    artifacts_path = workspace_path / "artifacts"
    artifacts_path.mkdir(parents=True)
    (artifacts_path / "pr_resolver_result.json").write_text(
        (
            "{\n"
            '  "generatedAt": "2026-04-25T15:34:55.886536Z",\n'
            '  "headSha": "   ",\n'
            '  "final": {\n'
            '    "state": "MERGED",\n'
            '    "mergedAt": "2026-04-25T15:34:22Z",\n'
            '    "headRefOid": "49061ed20f6b2260ba9564e71f4f896e3f96d3df"\n'
            "  }\n"
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-final-merged",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-final-merged",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-final-merged", pr_resolver_expected=True
    )
    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "merged"
    assert (
        result.metadata["headSha"]
        == "49061ed20f6b2260ba9564e71f4f896e3f96d3df"
    )


async def test_fetch_result_maps_tactics_final_state_object_pr_resolver_metadata(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    artifacts_path = workspace_path / "artifacts"
    artifacts_path.mkdir(parents=True)
    (artifacts_path / "pr_resolver_result.json").write_text(
        (
            "{\n"
            '  "final_state": {\n'
            '    "state": "MERGED",\n'
            '    "head_commit": "ac70bf9e3350ea728a1cd1332081160ae25390c3"\n'
            "  }\n"
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-tactics-final-state",
            agent_id="codex_cli",
            runtime_id="codex_cli",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-tactics-final-state",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-tactics-final-state", pr_resolver_expected=True
    )
    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "merged"
    assert (
        result.metadata["headSha"]
        == "ac70bf9e3350ea728a1cd1332081160ae25390c3"
    )


async def test_fetch_result_maps_final_latest_head_sha_metadata(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    artifacts_path = workspace_path / "artifacts"
    artifacts_path.mkdir(parents=True)
    (artifacts_path / "pr_resolver_result.json").write_text(
        (
            "{\n"
            '  "status": "merged",\n'
            '  "headSha": "   ",\n'
            '  "final": {\n'
            '    "headRefOid": "   ",\n'
            '    "latestHeadSha": "latest-final-sha"\n'
            "  }\n"
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-final-latest-head-sha",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-final-latest-head-sha",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-final-latest-head-sha", pr_resolver_expected=True
    )
    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "merged"
    assert result.metadata["headSha"] == "latest-final-sha"


async def test_fetch_result_maps_outcome_merged_pr_resolver_artifact_metadata(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    artifacts_path = workspace_path / "artifacts"
    artifacts_path.mkdir(parents=True)
    (artifacts_path / "pr_resolver_result.json").write_text(
        (
            "{\n"
            '  "pr": 1640,\n'
            '  "url": "https://github.com/MoonLadderStudios/Tactics/pull/1640",\n'
            '  "status": "success",\n'
            '  "outcome": "merged",\n'
            '  "merged_at": "2026-04-25T20:58:09Z",\n'
            '  "head_oid": "1abd16796a984860ca922cd1d6d22c42db34be6b"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-outcome-merged",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-outcome-merged",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-outcome-merged", pr_resolver_expected=True
    )

    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "merged"
    assert (
        result.metadata["headSha"]
        == "1abd16796a984860ca922cd1d6d22c42db34be6b"
    )


async def test_fetch_result_maps_nested_merge_outcome_pr_resolver_artifact_metadata(
    tmp_path: Path,
):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    artifacts_path = workspace_path / "artifacts"
    artifacts_path.mkdir(parents=True)
    (artifacts_path / "pr_resolver_result.json").write_text(
        (
            "{\n"
            '  "pr": 1644,\n'
            '  "url": "https://github.com/MoonLadderStudios/Tactics/pull/1644",\n'
            '  "mergeOutcome": {\n'
            '    "state": "MERGED",\n'
            '    "mergedAt": "2026-04-27T07:04:59Z",\n'
            '    "headSha": "35c8dabd1008114bc13438e654a168b7dccb380b"\n'
            "  }\n"
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-nested-merge-outcome",
            agent_id="codex_cli",
            runtime_id="codex_cli",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-nested-merge-outcome",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-nested-merge-outcome", pr_resolver_expected=True
    )

    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "merged"
    assert (
        result.metadata["headSha"]
        == "35c8dabd1008114bc13438e654a168b7dccb380b"
    )


async def test_fetch_result_maps_already_merged_pr_resolver_artifact_metadata(tmp_path: Path):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "merged",\n'
            '  "reason": "already_merged",\n'
            '  "headSha": "abc123"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-already-merged",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-already-merged",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-already-merged", pr_resolver_expected=True
    )

    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "already_merged"
    assert result.metadata["headSha"] == "abc123"

async def test_fetch_result_returns_empty_for_non_terminal(tmp_path: Path):
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-running",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="running",
            started_at=datetime.now(tz=UTC),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-running",
        run_store=store,
    )

    result = await adapter.fetch_result("run-running")
    # Non-terminal: should return default empty result
    assert result.failure_class is None
    assert result.output_refs == []

async def test_fetch_result_ignores_pr_resolver_artifact_when_not_expected(
    tmp_path: Path,
):
    """When pr_resolver_expected=False (default), pr-resolver artifacts
    in the workspace must NOT override the run result.  This protects
    against agents that autonomously invoke pr-resolver for tasks that
    were not PR-resolution tasks."""
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "attempts_exhausted",\n'
            '  "final_reason": "merge_conflicts",\n'
            '  "next_step": "run_fix_merge_conflicts_skill"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-unexpected",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-unexpected",
        run_store=store,
    )

    # Default: pr_resolver_expected=False
    result = await adapter.fetch_result("run-result-pr-unexpected")
    # The pr-resolver artifact should be ignored — no override
    assert result.failure_class is None
    assert result.summary is not None
    assert "pr-resolver" not in result.summary
    assert result.retry_recommendation is None

# ---------------------------------------------------------------------------
# Regression: env_overrides must be delta-only (not full shaped env)
# ---------------------------------------------------------------------------

async def test_start_with_sensitive_runtime_env_overrides_does_not_raise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for WorkflowTaskFailed loop caused by passing the full
    shaped environment as env_overrides to ManagedRuntimeProfile.

    The claude_minimax profile has ``runtime_env_overrides`` that include a
    key like ``ANTHROPIC_AUTH_TOKEN``, which is flagged as sensitive by the
    ManagedRuntimeProfile validator.  The adapter MUST only put safe,
    profile-specific delta keys (not the full base env) in env_overrides.
    Sensitive runtime_env_overrides entries are excluded from env_overrides and
    must be routed through secret_refs instead.

    Previously this raised:
      ValidationError: envOverrides must not contain raw credential keys
    which caused the AgentRun child workflow to fail every WorkflowTaskFailed
    retry cycle (including cancel handling), making the workflow impossible to
    cancel or terminate gracefully.
    """
    profiles = [
        {
            "profile_id": "claude_minimax",
            "provider_id": "minimax",
            "credential_source": "secret_ref",
            "runtime_materialization_mode": "env_bundle",
            "api_key_ref": "MINIMAX_API_KEY",
            "api_key_env_var": "ANTHROPIC_AUTH_TOKEN",
            # Sensitive-keyed override: previously triggered ValidationError
            "runtime_env_overrides": {
                "ANTHROPIC_BASE_URL": "https://api.minimax.io/anthropic",
                "ANTHROPIC_MODEL": "MiniMax-M2.7",
                # This key has a sensitive fragment ("token") and previously
                # caused the ManagedRuntimeProfile validator to reject the whole
                # env_overrides dict when it was passed as shaped_env.
                "ANTHROPIC_AUTH_TOKEN": "dummy-token-value",
            },
            "secret_refs": {
                "provider_api_key": "secrets/minimax-api-key",
            },
            "env_template": {
                "ANTHROPIC_AUTH_TOKEN": {
                    "from_secret_ref": "provider_api_key"
                },
                "ANTHROPIC_BASE_URL": "https://api.minimax.io/anthropic",
            },
            "command_template": ["claude"],
        }
    ]
    captured_payload: dict = {}

    async def _run_launcher(**kwargs):
        payload = kwargs.get("payload")
        if isinstance(payload, dict):
            captured_payload.update(payload)
        return {"status": "launching"}

    # Simulate the ambient worker environment having the MINIMAX key set.
    monkeypatch.setenv("MINIMAX_API_KEY", "raw-minimax-secret")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "raw-anthropic-token")

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles(profiles),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-minimax-regression",
        runtime_id="claude_code",
        run_launcher=_run_launcher,
    )

    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    request = AgentExecutionRequest(
        agentKind="managed",
        agentId="claude_code",
        executionProfileRef="claude_minimax",
        correlationId="corr-minimax",
        idempotencyKey="idem-minimax",
    )
    # This must NOT raise ValidationError (regression guard).
    handle = await adapter.start(request)
    assert handle.metadata["profile_id"] == "claude_minimax"

    profile_payload = captured_payload.get("profile") or {}
    env_overrides = profile_payload.get("envOverrides") or profile_payload.get(
        "env_overrides"
    ) or {}

    # Sensitive-keyed entries must NOT appear in env_overrides.
    assert "ANTHROPIC_AUTH_TOKEN" not in env_overrides, (
        "Sensitive runtime_env_override key must not be in env_overrides"
    )
    assert "MINIMAX_API_KEY" not in env_overrides, (
        "Raw API key must not appear in env_overrides"
    )
    assert "MANAGED_API_KEY_TARGET_ENV" not in env_overrides
    assert "MANAGED_API_KEY_REF" not in env_overrides
    # Non-sensitive runtime_env_overrides keys are passed through.
    assert env_overrides.get("ANTHROPIC_BASE_URL") == "https://api.minimax.io/anthropic"
    assert env_overrides.get("ANTHROPIC_MODEL") == "MiniMax-M2.7"


def test_pr_resolver_merge_gate_human_approval_is_not_an_agent_failure(
    tmp_path: Path,
) -> None:
    """A gate that needs a human approval is the parent's decision, not a crash.

    Reproduces resolver:pr:831:...:5, which cleared every resolver-owned
    blocker and reported the one thing automation cannot supply: a required
    approving review. The merge-gate parent owns that terminal, exactly as it
    already owns ``reenter_gate`` and ``request_review``.
    """

    resolver = tmp_path / "var" / "pr_resolver"
    resolver.mkdir(parents=True)
    (resolver / "result.json").write_text(
        '{"status":"blocked","mergeAutomationDisposition":"manual_review",'
        '"reason":"merge_gate_requires_human_approval",'
        '"final_reason":"merge_gate_requires_human_approval",'
        '"next_step":"manual_review","finish_mode":"fix_only"}',
        encoding="utf-8",
    )

    failure_class, summary = _derive_pr_resolver_failure(
        str(tmp_path), merge_gate_owned=True
    )

    assert failure_class is None
    assert summary is None


def test_pr_resolver_merge_gate_human_approval_is_user_actionable_standalone(
    tmp_path: Path,
) -> None:
    """Without a merge-gate parent it is still the operator's action, not ours."""

    resolver = tmp_path / "var" / "pr_resolver"
    resolver.mkdir(parents=True)
    (resolver / "result.json").write_text(
        '{"status":"blocked","mergeAutomationDisposition":"manual_review",'
        '"reason":"merge_gate_requires_human_approval",'
        '"next_step":"manual_review"}',
        encoding="utf-8",
    )

    failure_class, summary = _derive_pr_resolver_failure(str(tmp_path))

    assert failure_class == "user_error"
    assert summary is not None
    assert "merge_gate_requires_human_approval" in summary


def test_pr_resolver_other_manual_review_reasons_still_fail_under_merge_gate(
    tmp_path: Path,
) -> None:
    """The exemption is scoped to the human-approval gate, not manual_review."""

    resolver = tmp_path / "var" / "pr_resolver"
    resolver.mkdir(parents=True)
    (resolver / "result.json").write_text(
        '{"status":"blocked","mergeAutomationDisposition":"manual_review",'
        '"reason":"publish_unavailable","next_step":"manual_review"}',
        encoding="utf-8",
    )

    failure_class, summary = _derive_pr_resolver_failure(
        str(tmp_path), merge_gate_owned=True
    )

    assert failure_class == "execution_error"
    assert summary is not None


def test_pr_resolver_local_commit_failure_reports_the_local_condition(
    tmp_path: Path,
) -> None:
    resolver = tmp_path / "var" / "pr_resolver"
    resolver.mkdir(parents=True)
    (resolver / "result.json").write_text(
        '{"status":"blocked","mergeAutomationDisposition":"failed",'
        '"reason":"local_commit_failed","next_step":"provide_commit_identity"}',
        encoding="utf-8",
    )

    failure_class, summary = _derive_pr_resolver_failure(
        str(tmp_path), merge_gate_owned=True
    )

    assert failure_class == "execution_error"
    assert summary == (
        "pr-resolver reported status 'blocked'; local_commit_failed; "
        "next_step=provide_commit_identity"
    )


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {
                "reason": "local_commit_failed",
                "next_step": "provide_commit_identity",
                "localCommit": {"kind": "identity_missing", "attempts": 1},
            },
            "retry_step_execution",
        ),
        (
            {
                "reason": "local_commit_failed",
                "next_step": "provide_commit_identity",
                "localCommit": {"kind": "identity_missing", "attempts": 2},
            },
            None,
        ),
        (
            {
                "reason": "local_commit_failed",
                "next_step": "provide_commit_signing",
                "localCommit": {"kind": "signing_failed", "attempts": 1},
            },
            None,
        ),
        (
            {
                "reason": "local_commit_failed",
                "next_step": "address_commit_hook_failure",
                "localCommit": {
                    "kind": "hook_rejected",
                    "attempts": 3,
                    "exhausted": True,
                },
            },
            None,
        ),
        ({"reason": "publish_unavailable", "next_step": "manual_review"}, None),
    ],
    ids=["identity", "identity-repeat", "signing", "hook-exhausted", "publish"],
)
def test_pr_resolver_metadata_retries_only_host_repairable_commit_identity(
    tmp_path: Path, payload: dict[str, Any], expected: str | None
) -> None:
    import json

    resolver = tmp_path / "var" / "pr_resolver"
    resolver.mkdir(parents=True)
    disposition = (
        "manual_review" if payload["reason"] == "publish_unavailable" else "failed"
    )
    (resolver / "result.json").write_text(
        json.dumps(
            {"status": "blocked", "mergeAutomationDisposition": disposition, **payload}
        ),
        encoding="utf-8",
    )

    metadata = _derive_pr_resolver_metadata(str(tmp_path), merge_gate_owned=True)

    assert metadata["mergeAutomationDisposition"] == disposition
    assert metadata.get("retryRecommendation") == expected


async def test_fetch_result_clears_generic_failed_exit_for_human_approval_gate(
    tmp_path: Path,
):
    """A non-zero exit must not bury the validated human-approval verdict."""

    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        (
            "{\n"
            '  "status": "blocked",\n'
            '  "mergeAutomationDisposition": "manual_review",\n'
            '  "reason": "merge_gate_requires_human_approval",\n'
            '  "final_reason": "merge_gate_requires_human_approval",\n'
            '  "next_step": "manual_review",\n'
            '  "finish_mode": "fix_only"\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-result-pr-human-approval",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="failed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
            failure_class="execution_error",
            error_message="Process exited with code 3",
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-result-pr-human-approval",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-result-pr-human-approval",
        pr_resolver_expected=True,
        pr_resolver_merge_gate_owned=True,
    )

    assert result.failure_class is None
    assert result.metadata["mergeAutomationDisposition"] == "manual_review"
    assert "merge_gate_requires_human_approval" in result.summary


async def test_fetch_result_publishes_merge_gate_ownership_for_terminal_evaluation(
    tmp_path: Path,
):
    """The terminal-contract boundary needs the ownership fact in metadata."""

    import json
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        json.dumps(
            {
                "status": "blocked",
                "mergeAutomationDisposition": "manual_review",
                "reason": "merge_gate_requires_human_approval",
                "next_step": "manual_review",
            }
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-ownership-marker",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="completed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-ownership-marker",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-ownership-marker",
        pr_resolver_expected=True,
        pr_resolver_merge_gate_owned=True,
    )

    assert result.metadata["prResolverMergeGateOwned"] is True
    assert result.metadata["prResolverFinalReason"] == (
        "merge_gate_requires_human_approval"
    )


async def test_fetch_result_does_not_clear_unrelated_manual_review_failures(
    tmp_path: Path,
):
    """Only the validated approval reason may clear a generic process exit.

    A terminal artifact can carry an explicit disposition with no failing
    status, which returns no derived failure class and previously reached the
    clearing branch on disposition alone.
    """

    import json
    from datetime import UTC, datetime

    from moonmind.schemas.agent_runtime_models import ManagedRunRecord
    from moonmind.workflows.temporal.runtime.store import ManagedRunStore

    workspace_path = tmp_path / "workspace"
    result_dir = workspace_path / "var" / "pr_resolver"
    result_dir.mkdir(parents=True)
    (result_dir / "result.json").write_text(
        json.dumps(
            {
                "mergeAutomationDisposition": "manual_review",
                "reason": "publish_unavailable",
            }
        ),
        encoding="utf-8",
    )

    store = ManagedRunStore(tmp_path / "run_store")
    store.save(
        ManagedRunRecord(
            run_id="run-unrelated-manual-review",
            agent_id="claude_code",
            runtime_id="claude_code",
            status="failed",
            started_at=datetime.now(tz=UTC),
            workspace_path=str(workspace_path),
            failure_class="execution_error",
            error_message="Process exited with code 3",
        )
    )

    adapter = ManagedAgentAdapter(
        profile_fetcher=_fake_profiles([]),
        slot_requester=_async_noop,
        slot_releaser=_async_noop,
        cooldown_reporter=_async_noop,
        workflow_id="wf-unrelated-manual-review",
        run_store=store,
    )

    result = await adapter.fetch_result(
        "run-unrelated-manual-review",
        pr_resolver_expected=True,
        pr_resolver_merge_gate_owned=True,
    )

    assert result.failure_class == "execution_error"
