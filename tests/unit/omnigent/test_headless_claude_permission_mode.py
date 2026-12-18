"""Workflow-step Claude sessions launch in an unattended permission mode.

A MoonMind workflow step has no human at the Claude terminal; the operator
authorized the work by launching the workflow. Without an explicit launch mode
Claude Code falls back to the account default (``auto``), whose classifier
refused the batch-pr-resolver helper as "Merge Without Review" and failed
mm:e7413769-f241-4695-af14-0723d9322cbc on every retry.

A step also ends with its turn, so nothing owns a deferred ``ScheduleWakeup``
continuation; the direct Claude strategy denies it for the same reason, and the
deny holds whatever permission mode the step authored.

An authored mode that can ask a person (``plan``, ``acceptEdits``...) used to
launch unchanged (MoonLadderStudios/MoonMind#5750); it is now refused before
the launch, and only modes that never wait for a person are kept.
"""

from types import SimpleNamespace

import pytest

from moonmind.omnigent.bridge_store import WORKFLOW_LAUNCH_DEFAULTS
from moonmind.omnigent.realizers.generic_host import GenericOmnigentHostRealizer
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from moonmind.workflows.adapters.omnigent_agent_adapter import (
    OmnigentResolvedTarget,
    build_omnigent_selection,
    build_omnigent_session_create_payload,
)


def _request(session: dict | None = None) -> AgentExecutionRequest:
    omnigent: dict = {}
    if session is not None:
        omnigent["session"] = session
    return AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="mm:wf",
        idempotencyKey="mm:wf:node-1",
        parameters={"omnigent": omnigent},
    )


def _bind_generic(
    request: AgentExecutionRequest, harness: str, **host_context
) -> AgentExecutionRequest:
    plan = SimpleNamespace(
        planRef="plan-1",
        payload=SimpleNamespace(
            agentSource={"upstreamId": "agent-1"},
            endpointRef="endpoint-1",
            harnessId=harness,
            hostClassRef="host-class-1",
            launchPolicyRef="launch-1",
            capturePolicy={},
            modelConfig=SimpleNamespace(
                qualifiedId="model-1", effort="high", normalizedOptions={}
            ),
        ),
    )
    binding = SimpleNamespace(
        bindingId="binding-1",
        providerLeases={},
        hostBindingRef="host-binding-1",
        hostLeaseRef="host-lease-1",
    )
    realizer = object.__new__(GenericOmnigentHostRealizer)
    return realizer._bind_exact_host(
        request,
        plan,
        {
            "omnigentHostId": "host-1",
            "workspacePath": "/workspaces/run",
            **host_context,
        },
        binding,
    )


def _launch_args(bound: AgentExecutionRequest) -> list[str]:
    payload = build_omnigent_session_create_payload(
        request=bound,
        selection=build_omnigent_selection(bound),
        target=OmnigentResolvedTarget(agent_id="agent-1", source="agent_id"),
        launch_defaults=WORKFLOW_LAUNCH_DEFAULTS,
    )
    return payload["terminal_launch_args"]


_BINDERS = pytest.mark.parametrize("bind", [_bind_generic])
_DENY_WAKEUP = ["--disallowedTools", "ScheduleWakeup"]


@_BINDERS
def test_claude_workflow_session_launches_without_permission_prompts(bind):
    assert _launch_args(bind(_request(), "claude-native")) == [
        "--permission-mode",
        "bypassPermissions",
        *_DENY_WAKEUP,
    ]


@_BINDERS
@pytest.mark.parametrize(
    "explicit",
    [
        ["--permission-mode", "bypassPermissions"],
        ["--permission-mode=bypassPermissions"],
        # dontAsk denies whatever it would have asked about.
        ["--permission-mode", "dontAsk"],
        ["--dangerously-skip-permissions"],
    ],
)
def test_unattended_claude_permission_choice_is_kept(bind, explicit):
    request = _request({"terminalLaunchArgs": ["--verbose", *explicit]})

    assert _launch_args(bind(request, "claude-native")) == [
        "--verbose",
        *explicit,
        *_DENY_WAKEUP,
    ]


@_BINDERS
@pytest.mark.parametrize(
    ("explicit", "named"),
    [
        (["--permission-mode", "plan"], "--permission-mode plan"),
        (["--permission-mode=acceptEdits"], "--permission-mode acceptEdits"),
        (["--permission-mode", "default"], "--permission-mode default"),
        (["--permission-mode", "manual"], "--permission-mode manual"),
        # Its classifier can refuse requested work and then hand back to a person.
        (["--permission-mode", "auto"], "--permission-mode auto"),
        (["--permission-mode", "someday"], "--permission-mode someday"),
        (["--permission-mode"], "--permission-mode (no value)"),
        # Every spelling must agree; the one that asks is not silently dropped.
        (
            ["--dangerously-skip-permissions", "--permission-mode", "plan"],
            "--permission-mode plan",
        ),
        # Restricted mode refuses bypassPermissions and leaves writes to a person.
        (["--restricted"], "--restricted"),
    ],
)
def test_claude_permission_choice_that_can_ask_is_refused(bind, explicit, named):
    from moonmind.workflows.adapters.omnigent_agent_adapter import (
        OmnigentLaunchPermissionError,
    )

    request = _request({"terminalLaunchArgs": ["--verbose", *explicit]})
    with pytest.raises(OmnigentLaunchPermissionError) as refused:
        _launch_args(bind(request, "claude-native"))

    message = str(refused.value)
    assert refused.value.code == "omnigent_launch_permission_prompts"
    assert named in message
    assert "--permission-mode bypassPermissions" in message
    assert "dontAsk" in message


@_BINDERS
@pytest.mark.parametrize(
    ("authored", "merged"),
    [
        (["--disallowedTools", "Bash"], ["--disallowedTools", "Bash,ScheduleWakeup"]),
        (
            ["--disallowedTools=WebFetch,ScheduleWakeup"],
            ["--disallowedTools", "WebFetch,ScheduleWakeup"],
        ),
        (
            ["--disallowed-tools", "Edit"],
            ["--disallowedTools", "Edit,ScheduleWakeup"],
        ),
    ],
)
def test_wakeup_deny_merges_into_authored_disallowed_tools(bind, authored, merged):
    request = _request(
        {"terminalLaunchArgs": ["--permission-mode", "dontAsk", *authored]}
    )

    assert _launch_args(bind(request, "claude-native")) == [
        "--permission-mode",
        "dontAsk",
        *merged,
    ]


@_BINDERS
def test_authored_denials_survive_the_default_mode(bind):
    request = _request(
        {"terminalLaunchArgs": ["--disallowedTools", "Bash(git push:*)"]}
    )

    assert _launch_args(bind(request, "claude-native")) == [
        "--disallowedTools",
        "Bash(git push:*),ScheduleWakeup",
        "--permission-mode",
        "bypassPermissions",
    ]


@_BINDERS
def test_unattended_mode_is_added_beside_other_launch_args(bind):
    request = _request({"terminalLaunchArgs": ["--verbose"]})

    assert _launch_args(bind(request, "claude-native")) == [
        "--verbose",
        "--permission-mode",
        "bypassPermissions",
        *_DENY_WAKEUP,
    ]


def test_claude_workflow_session_carries_the_plan_effort():
    # The direct strategy's ``--effort``: the claude-native harness turns the
    # session's reasoning effort into the same flag.
    bound = _bind_generic(_request(), "claude-native")
    payload = build_omnigent_session_create_payload(
        request=bound,
        selection=build_omnigent_selection(bound),
        target=OmnigentResolvedTarget(agent_id="agent-1", source="agent_id"),
        launch_defaults=WORKFLOW_LAUNCH_DEFAULTS,
    )

    assert payload["reasoning_effort"] == "high"


@_BINDERS
def test_other_harnesses_receive_no_claude_flag(bind):
    assert _launch_args(bind(_request(), "opencode-native")) == []


@_BINDERS
@pytest.mark.parametrize("invalid", ["--verbose", {"--verbose": True}, 7])
def test_invalid_launch_arguments_are_rejected_before_defaulting(bind, invalid):
    from moonmind.workflows.adapters.omnigent_agent_adapter import OmnigentAdapterError

    request = _request({"terminalLaunchArgs": invalid})
    with pytest.raises(OmnigentAdapterError, match="must be a string array"):
        _launch_args(bind(request, "claude-native"))


class _WorkerStopped(BaseException):
    """An execution worker disappears after the provider accepted creation."""


@pytest.mark.asyncio
@_BINDERS
@pytest.mark.parametrize("legacy", [True, False])
async def test_session_launch_retries_preserve_pre_upgrade_payload(
    bind, legacy, monkeypatch, tmp_path
):
    import copy

    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    from api_service.db.models import Base, OmnigentBridgeSession
    from moonmind.omnigent.bridge_artifacts import LocalOmnigentArtifactGateway
    from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore
    from moonmind.omnigent.execute import run_omnigent_execution

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/bridge.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    store = OmnigentBridgeSessionStore(sessions)
    authored = _request({"terminalLaunchArgs": ["--verbose"]})
    bound = bind(authored, "claude-native")
    expected = ["--verbose"]
    if not legacy:
        expected += ["--permission-mode", "bypassPermissions", *_DENY_WAKEUP]
    provider_payloads = []

    if legacy:
        row = await store.get_or_create(
            request=bound,
            endpoint_ref="endpoint-1",
            agent_id="agent-1",
            agent_name=None,
            target_metadata={},
        )
        # An explicitly saved empty default is authoritative, even when the
        # create reached the provider before the session ID was attached.
        async with sessions() as session:
            legacy_row = await session.get(OmnigentBridgeSession, row.bridge_session_id)
            legacy_row.metadata_ = {"workflowLaunchDefaults": {}}
            await session.commit()
        old_payload = build_omnigent_session_create_payload(
            request=bound,
            selection=build_omnigent_selection(bound),
            target=OmnigentResolvedTarget(agent_id="agent-1", source="agent_id"),
        )
        old_payload["terminal_launch_args"] = ["--verbose"]
        old_payload["idempotency_key"] = bound.idempotency_key
        old_payload["labels"]["moonmind.issue"] = "MM-1059"
        provider_payloads.append(old_payload)

    class Client:
        def __init__(self, **kwargs):
            pass

        async def list_agents(self):
            return [{"id": "agent-1", "name": "claude-native-ui"}]

        async def create_session(self, payload):
            # The launch decision must already be durable before this effect.
            row = await store.get_existing(bound.idempotency_key)
            assert row is not None
            if not legacy:
                assert row.metadata_["workflowLaunchDefaults"] == (
                    WORKFLOW_LAUNCH_DEFAULTS
                )
            assert payload["terminal_launch_args"] == expected
            if provider_payloads:
                assert payload == provider_payloads[0]
            provider_payloads.append(copy.deepcopy(payload))
            return {"id": "session-1"}

        async def get_session(self, session_id):
            raise _WorkerStopped()

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", Client)
    real_attach = store.attach_session

    async def crash_before_attach(*args, **kwargs):
        raise _WorkerStopped()

    monkeypatch.setattr(store, "attach_session", crash_before_attach)
    try:
        with pytest.raises(_WorkerStopped):
            await run_omnigent_execution(
                bound,
                run_store=store,
                artifact_gateway=LocalOmnigentArtifactGateway(
                    root=tmp_path / "capture"
                ),
            )
        assert (
            await store.get_existing(bound.idempotency_key)
        ).omnigent_session_id is None
        # A replacement worker's changed defaults cannot reinterpret this row.
        monkeypatch.setattr(
            "moonmind.omnigent.bridge_store.WORKFLOW_LAUNCH_DEFAULTS",
            {"claude-native": ["--permission-mode", "plan"]},
        )
        monkeypatch.setattr(store, "attach_session", real_attach)
        with pytest.raises(_WorkerStopped):
            await run_omnigent_execution(
                bind(authored, "claude-native"),
                run_store=store,
                artifact_gateway=LocalOmnigentArtifactGateway(
                    root=tmp_path / "capture"
                ),
            )
        assert (
            await store.get_existing(bound.idempotency_key)
        ).omnigent_session_id == "session-1"
        assert len(provider_payloads) == (3 if legacy else 2)
        assert authored.parameters["omnigent"]["session"]["terminalLaunchArgs"] == [
            "--verbose"
        ]
    finally:
        await engine.dispose()


@_BINDERS
def test_session_payload_without_saved_defaults_preserves_authored_arguments(bind):
    bound = bind(_request({"terminalLaunchArgs": ["--verbose"]}), "claude-native")
    payload = build_omnigent_session_create_payload(
        request=bound,
        selection=build_omnigent_selection(bound),
        target=OmnigentResolvedTarget(agent_id="agent-1", source="agent_id"),
    )
    assert payload["terminal_launch_args"] == ["--verbose"]


@pytest.mark.asyncio
@_BINDERS
@pytest.mark.parametrize(
    "predecessor_args", [None, [], ["--permission-mode", "bypassPermissions"]]
)
async def test_unmarked_retry_reconciles_actual_predecessor_session(
    bind, predecessor_args, monkeypatch, tmp_path
):
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    from api_service.db.models import Base, OmnigentBridgeSession
    from moonmind.omnigent.bridge_artifacts import LocalOmnigentArtifactGateway
    from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore
    from moonmind.omnigent.execute import run_omnigent_execution

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/bridge.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    store = OmnigentBridgeSessionStore(sessions)
    request = bind(_request(), "claude-native")
    row = await store.get_or_create(
        request=request,
        endpoint_ref="endpoint-1",
        agent_id="agent-1",
        agent_name=None,
        target_metadata={},
    )
    async with sessions() as db:
        persisted = await db.get(OmnigentBridgeSession, row.bridge_session_id)
        persisted.metadata_ = {}
        await db.commit()
    provider = {
        "id": "predecessor-session",
        "agent_id": "agent-1",
        "host_id": "host-1",
        "terminal_launch_args": predecessor_args,
        "labels": {
            "moonmind.correlation_id": request.correlation_id,
            "moonmind.idempotency_key": request.idempotency_key,
        },
    }
    lookups = []

    class Client:
        def __init__(self, **kwargs):
            pass

        async def list_agents(self):
            return [{"id": "agent-1", "name": "claude-native-ui"}]

        async def list_sessions(self, *, agent_id, after=None):
            lookups.append((agent_id, after))
            return {
                "data": [] if predecessor_args is None else [provider],
                "has_more": False,
                "last_id": provider["id"],
            }

        async def create_session(self, payload):
            assert (
                predecessor_args is None
            ), "Never replay an accepted predecessor create with guessed flags"
            persisted = await store.get_existing(request.idempotency_key)
            assert (
                persisted.metadata_["workflowLaunchDefaults"]
                == WORKFLOW_LAUNCH_DEFAULTS
            )
            assert payload["terminal_launch_args"] == [
                "--permission-mode",
                "bypassPermissions",
                *_DENY_WAKEUP,
            ]
            provider.update(payload)
            return {"id": provider["id"]}

        async def get_session(self, session_id):
            assert session_id == provider["id"]
            if (await store.get_existing(request.idempotency_key)).omnigent_session_id:
                raise _WorkerStopped()
            return provider

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", Client)
    try:
        with pytest.raises(_WorkerStopped):
            await run_omnigent_execution(
                request,
                run_store=store,
                artifact_gateway=LocalOmnigentArtifactGateway(
                    root=tmp_path / "capture"
                ),
            )
        assert lookups == [("agent-1", None)]
        assert (
            await store.get_existing(request.idempotency_key)
        ).omnigent_session_id == provider["id"]
        assert provider["terminal_launch_args"] == (
            predecessor_args
            if predecessor_args is not None
            else ["--permission-mode", "bypassPermissions", *_DENY_WAKEUP]
        )
    finally:
        await engine.dispose()
