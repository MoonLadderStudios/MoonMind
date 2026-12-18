"""A workflow launch that could wait for a person is refused before any effect.

Any authored permission option used to switch the unattended default off, so
a Codex sandbox-only choice started with no approval policy and choices that
ask (Codex on-request, Claude plan) started as written, for a new session and
for a context fork alike (MoonLadderStudios/MoonMind#5750). The decision is now
made after an attempt's own session or fork is reconciled and before Omnigent
creates or forks anything, so a retry never adds a second session.
"""

import copy
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from moonmind.omnigent.bridge_store import (
    WORKFLOW_LAUNCH_DEFAULTS,
    WORKFLOW_LAUNCH_DEFAULTS_KEY,
)
from moonmind.omnigent.session_launch import prepare_workflow_session_create
from moonmind.workflows.adapters.omnigent_agent_adapter import (
    OmnigentLaunchPermissionError,
    OmnigentResolvedTarget,
    build_omnigent_selection,
)
from tests.unit.omnigent.test_headless_claude_permission_mode import (
    _bind_generic,
    _request,
)

_CODEX_DEFAULT = ["--sandbox", "danger-full-access", "--ask-for-approval", "never"]
_CLAUDE_DEFAULT = [
    "--permission-mode",
    "bypassPermissions",
    "--disallowedTools",
    "ScheduleWakeup",
]
_WAKEUP_DENY = ["--disallowedTools", "ScheduleWakeup"]

# (harness, authored arguments, launched arguments or None when refused)
_MATRIX = {
    "codex-omitted": ("codex-native", [], _CODEX_DEFAULT),
    "codex-compatible": (
        "codex-native",
        ["--ask-for-approval", "never", "--sandbox", "read-only"],
        ["--ask-for-approval", "never", "--sandbox", "read-only"],
    ),
    "codex-partial": (
        "codex-native",
        ["--sandbox", "workspace-write"],
        ["--sandbox", "workspace-write", "--ask-for-approval", "never"],
    ),
    "codex-conflicting": ("codex-native", ["--ask-for-approval", "on-request"], None),
    "codex-aliased-compatible": ("codex-native", ["--yolo"], ["--yolo"]),
    "codex-aliased-conflicting": (
        "codex-native",
        ["-c", "approval_policy=untrusted"],
        None,
    ),
    "claude-omitted": ("claude-native", [], _CLAUDE_DEFAULT),
    "claude-compatible": (
        "claude-native",
        ["--permission-mode", "dontAsk"],
        ["--permission-mode", "dontAsk", *_WAKEUP_DENY],
    ),
    "claude-conflicting": ("claude-native", ["--permission-mode", "plan"], None),
    "claude-aliased-compatible": (
        "claude-native",
        ["--dangerously-skip-permissions"],
        ["--dangerously-skip-permissions", *_WAKEUP_DENY],
    ),
    "claude-aliased-conflicting": (
        "claude-native",
        ["--permission-mode=acceptEdits"],
        None,
    ),
}
_CASES = pytest.mark.parametrize(
    ("harness", "authored", "launched"), list(_MATRIX.values()), ids=list(_MATRIX)
)
_CONFLICTING = pytest.mark.parametrize(
    ("harness", "authored"),
    [
        ("codex-native", ["--ask-for-approval", "on-request"]),
        ("claude-native", ["--permission-mode", "plan"]),
    ],
    ids=["codex", "claude"],
)


def _bound(harness, authored):
    request = _request({"terminalLaunchArgs": authored})
    return _bind_generic(request, harness)


def _bridge(*, session_id=None, defaults=WORKFLOW_LAUNCH_DEFAULTS):
    metadata = (
        {}
        if defaults is None
        else {WORKFLOW_LAUNCH_DEFAULTS_KEY: copy.deepcopy(defaults)}
    )
    return SimpleNamespace(
        metadata_=metadata, omnigent_session_id=session_id, omnigent_agent_id="agent-1"
    )


class _ForkProvider:
    """Record every Omnigent call a context fork makes, and the attempt's phases."""

    def __init__(self, *, existing_fork=False):
        self.phases = {
            "runtimeContextContinuation": {
                "sourceSessionId": "source",
                "sourceRuntimeBindingRef": "binding-source",
                "epoch": "epoch",
            }
        }
        self.snapshot = {
            "id": "fork",
            # The title the lookup uses to find this binding's own fork.
            "title": "MoonMind context "
            + hashlib.sha256(b"binding-1").hexdigest()[:40],
            "agent_id": "agent-1",
            "host_id": "host-1",
            "runner_id": "runner" if existing_fork else None,
            "labels": {
                "omnigent.fork.source_id": "source",
                "omnigent.fork.carry_history": "1",
            },
        }
        self.sessions = [self.snapshot] if existing_fork else []
        self.sink = SimpleNamespace(
            binding=SimpleNamespace(
                bindingId="binding-1", phaseResults=self.phases, omnigentSessionId=None
            ),
            record_phase=AsyncMock(side_effect=self._record),
            session_created=AsyncMock(),
        )
        self.client = SimpleNamespace(
            list_sessions=AsyncMock(side_effect=self._list),
            fork_session=AsyncMock(side_effect=self._fork),
            get_session=AsyncMock(side_effect=lambda _id: self.snapshot),
            update_session=AsyncMock(return_value=self.snapshot),
            launch_runner=AsyncMock(return_value={"runner_id": "runner"}),
            create_session=AsyncMock(),
        )

    async def _record(self, phase, value):
        self.phases[phase] = value

    async def _list(self, **_):
        return {"data": self.sessions, "has_more": False}

    async def _fork(self, source, payload):
        self.snapshot["title"] = payload["title"]
        self.sessions.append(self.snapshot)
        return self.snapshot

    def effects(self):
        return [
            name
            for name in (
                "fork_session",
                "launch_runner",
                "update_session",
                "create_session",
            )
            if getattr(self.client, name).await_count
        ]


async def _prepare(bound, *, client, bridge, sink=None):
    return await prepare_workflow_session_create(
        request=bound,
        selection=build_omnigent_selection(bound),
        target=OmnigentResolvedTarget(agent_id="agent-1", source="agent_id"),
        client=client,
        bridge=bridge,
        run_store=SimpleNamespace(attach_session=AsyncMock()),
        provider_idempotency_key="provider-key",
        session_authority_sink=sink,
    )


@pytest.mark.asyncio
@_CASES
async def test_new_session_launches_only_an_unattended_choice(
    harness, authored, launched
):
    client = AsyncMock()
    bound = _bound(harness, authored)

    for _attempt in range(2):
        if launched is None:
            with pytest.raises(OmnigentLaunchPermissionError) as refused:
                await _prepare(bound, client=client, bridge=_bridge())
            assert refused.value.code == "omnigent_launch_permission_prompts"
            assert " ".join(authored).replace("=", " ") in str(refused.value).replace(
                "=", " "
            )
        else:
            payload, attached = await _prepare(bound, client=client, bridge=_bridge())
            assert attached is None
            assert payload["terminal_launch_args"] == launched
    # Deciding needs no provider call; a refused retry makes none either.
    assert client.mock_calls == []


@pytest.mark.asyncio
@_CASES
async def test_context_fork_launches_only_an_unattended_choice(
    harness, authored, launched
):
    provider = _ForkProvider()
    bound = _bound(harness, authored)

    if launched is None:
        for _attempt in range(2):
            with pytest.raises(OmnigentLaunchPermissionError):
                await _prepare(
                    bound, client=provider.client, bridge=_bridge(), sink=provider.sink
                )
        # Looking for an earlier fork is the only call; nothing is forked,
        # bound or launched, and no fork intent blocks a corrected retry.
        assert provider.effects() == []
        assert provider.client.list_sessions.await_count == 2
        assert set(provider.phases) == {"runtimeContextContinuation"}
        return

    _payload, attached = await _prepare(
        bound, client=provider.client, bridge=_bridge(), sink=provider.sink
    )
    assert attached == "fork"
    provider.client.fork_session.assert_awaited_once()
    assert (
        provider.client.fork_session.await_args.args[1]["terminal_launch_args"]
        == launched
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("continuation", [False, True], ids=["create", "fork"])
async def test_provider_profile_denials_survive_an_unattended_choice(continuation):
    provider = _ForkProvider()
    bound = _bind_generic(
        _request({"terminalLaunchArgs": ["--permission-mode", "dontAsk"]}),
        "claude-native",
        claudeDeniedTools=["Bash(git push:*)"],
    )

    payload, _attached = await _prepare(
        bound,
        client=provider.client,
        bridge=_bridge(),
        sink=provider.sink if continuation else None,
    )

    launched = (
        provider.client.fork_session.await_args.args[1] if continuation else payload
    )["terminal_launch_args"]
    assert launched == [
        "--permission-mode",
        "dontAsk",
        "--disallowedTools",
        "Bash(git push:*),ScheduleWakeup",
    ]


@pytest.mark.asyncio
@_CONFLICTING
async def test_retry_reattaches_the_session_an_attempt_already_has(harness, authored):
    client = AsyncMock()

    _payload, attached = await _prepare(
        _bound(harness, authored), client=client, bridge=_bridge(session_id="existing")
    )

    assert attached == "existing"
    assert client.mock_calls == []


@pytest.mark.asyncio
@_CONFLICTING
async def test_retry_reattaches_the_fork_an_attempt_already_made(harness, authored):
    provider = _ForkProvider(existing_fork=True)

    _payload, attached = await _prepare(
        _bound(harness, authored),
        client=provider.client,
        bridge=_bridge(),
        sink=provider.sink,
    )

    assert attached == "fork"
    provider.client.fork_session.assert_not_awaited()
    provider.client.launch_runner.assert_not_awaited()
    assert provider.phases["runtimeContextForkBound"]["sessionId"] == "fork"


@pytest.mark.asyncio
@_CONFLICTING
async def test_attempt_frozen_before_its_harness_default_keeps_its_arguments(
    harness, authored
):
    # Rows saved with no default for this harness launched authored arguments
    # as written; a retry after the upgrade keeps that recorded decision.
    payload, attached = await _prepare(
        _bound(harness, authored),
        client=AsyncMock(),
        bridge=_bridge(defaults={"opencode-native": []}),
    )

    assert attached is None
    assert payload["terminal_launch_args"] == authored


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session", "code", "named"),
    [
        (
            {"terminalLaunchArgs": ["-a", "on-request"]},
            "omnigent_launch_permission_prompts",
            "--ask-for-approval on-request",
        ),
        # Codex cannot deny every tool at launch, so a no-tool step is refused.
        (
            {"toolAccess": "none"},
            "omnigent_tool_access_unsupported",
            "claude-native",
        ),
    ],
    ids=["asks", "tool-access"],
)
async def test_refused_step_fails_without_creating_a_session(
    monkeypatch, tmp_path, session, code, named
):
    from moonmind.omnigent.bridge_artifacts import LocalOmnigentArtifactGateway
    from moonmind.omnigent.execute import run_omnigent_execution
    from moonmind.schemas.agent_runtime_models import AgentExecutionRequest

    calls = []

    class Client:
        def __init__(self, **_):
            pass

        def __getattr__(self, name):
            async def record(*args, **kwargs):
                calls.append(name)
                return {}

            return record

    monkeypatch.setenv("OMNIGENT_ENABLED", "true")
    monkeypatch.setenv("OMNIGENT_SERVER_URL", "https://omnigent.test")
    monkeypatch.setattr("moonmind.omnigent.execute.OmnigentHttpClient", Client)
    request = AgentExecutionRequest(
        agentKind="external",
        agentId="omnigent",
        correlationId="corr-refused",
        idempotencyKey="idem-refused",
        parameters={
            "omnigent": {
                "agent": {"agentId": "agent-1", "harnessOverride": "codex-native"},
                "session": {"allowEmptyWorkspace": True, **session},
                "prompt": {"text": "Do the task"},
            }
        },
    )

    for _attempt in range(2):
        result = await run_omnigent_execution(
            request, artifact_gateway=LocalOmnigentArtifactGateway(root=tmp_path)
        )
        assert result.provider_error_code == code
        assert result.failure_class == "user_error"
        assert result.retry_recommendation == "do_not_retry"
        assert named in result.summary
    assert not {"create_session", "fork_session", "post_event"} & set(calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "authored",
    [["--ask-for-approval", "on-request"], ["--permission-mode", "plan"]],
    ids=["codex", "claude"],
)
async def test_interactive_session_keeps_a_choice_that_asks(tmp_path, authored):
    # A person is present in an interactive session, so nothing is refused or
    # replaced, even on a store that freezes workflow defaults for its rows.
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    from api_service.db.models import Base
    from moonmind.omnigent.bridge_artifacts import OmnigentArtifactGateway
    from moonmind.omnigent.bridge_proxy import (
        BridgePrincipalBinding,
        BridgeSessionCreateRequest,
        OmnigentBridgeSessionProxy,
    )
    from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/bridge.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    created = []

    class Client:
        async def list_agents(self):
            return [{"id": "agent-1", "name": "codex-native-ui"}]

        async def create_session(self, payload):
            created.append(payload)
            return {"id": "session-1"}

        async def get_session(self, session_id):
            return {"id": session_id, "status": "idle"}

    proxy = OmnigentBridgeSessionProxy(
        run_store=OmnigentBridgeSessionStore(
            sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        ),
        client=Client(),
        artifact_gateway=OmnigentArtifactGateway(),
    )
    try:
        await proxy.create_session(
            request=BridgeSessionCreateRequest(
                agent_id="agent-1",
                workspace="https://github.com/org/repo#main",
                terminal_launch_args=authored,
            ),
            binding=BridgePrincipalBinding(
                workflow_id="mm:wf", correlation_id="corr", idempotency_key="idem"
            ),
        )
    finally:
        await engine.dispose()

    assert [payload["terminal_launch_args"] for payload in created] == [authored]
