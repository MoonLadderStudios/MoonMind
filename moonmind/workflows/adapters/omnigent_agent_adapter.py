"""Omnigent external-agent request validation and target resolution.

MM-990 implements the bounded adapter contract slice from
``docs/Omnigent/OmnigentAdapter.md``: Omnigent-specific selection stays under
``parameters.omnigent``, workspace rules are host-type specific, repository
tasks normalize repository URLs into the managed session workspace, and target
resolution is deterministic.

Source issue traceability: MM-981 -> MM-990.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Literal
from urllib.parse import urlparse

from moonmind.omnigent.bridge_security import enforce_id_only_labels
from moonmind.omnigent.failure_classification import (
    OmnigentFailureReason,
    classify_omnigent_failure,
)
from moonmind.omnigent.harness_platform.execution_plan import (
    bind_omnigent_model_selection,
)
from moonmind.omnigent.harness_platform.failures import HarnessPlatformError
from moonmind.omnigent.repository_sources import (
    RepositorySourceError,
    normalize_repository_source,
)
from moonmind.provider_profiles.claude_configuration import merge_disallowed_tools
from moonmind.schemas.agent_runtime_models import (
    AgentExecutionRequest,
    AgentRunHandle,
    AgentRunResult,
    AgentRunStatus,
    FailureClass,
    ProviderCapabilityDescriptor,
)
from moonmind.workflows.adapters.base_external_agent_adapter import (
    BaseExternalAgentAdapter,
)

HostType = Literal["managed", "external"]

# §17 invalid-session-create-payload row -> user_error, resolved through the one
# shared classifier so request validation and terminal execution agree on the
# canonical MoonMind failure class (OB-§17 / DESIGN-REQ-010; MM-1140 -> MM-1153).
_INVALID_SESSION_PAYLOAD_FAILURE_CLASS: FailureClass = (
    classify_omnigent_failure(OmnigentFailureReason.INVALID_SESSION_PAYLOAD)
    or "user_error"
)

_OMNIGENT_CAPABILITY = ProviderCapabilityDescriptor(
    providerName="omnigent",
    supportsCallbacks=False,
    supportsCancel=False,
    supportsResultFetch=False,
    defaultPollHintSeconds=15,
    execution_style="streaming_gateway",
)

_ROOT_SELECTION_KEYS = {
    "endpointRef",
    "endpoint_ref",
    "agent",
    "agentId",
    "agentName",
    "bundleRef",
    "harnessOverride",
    "session",
    "hostType",
    "hostId",
    "modelOverride",
    "reasoningEffort",
    "terminalLaunchArgs",
}

class OmnigentAdapterError(ValueError):
    """Adapter validation error carrying the canonical MoonMind failure class."""

    def __init__(self, message: str, *, failure_class: FailureClass) -> None:
        super().__init__(message)
        self.failure_class = failure_class


@dataclass(frozen=True, slots=True)
class OmnigentAgentSelection:
    agent_id: str | None = None
    agent_name: str | None = None
    bundle_ref: str | None = None
    harness_override: str | None = None


@dataclass(frozen=True, slots=True)
class OmnigentSessionSelection:
    host_type: HostType = "managed"
    host_id: str | None = None
    workspace: str | None = None
    title: str | None = None
    labels: dict[str, Any] = field(default_factory=dict)
    model_override: str | None = None
    reasoning_effort: str | None = None
    terminal_launch_args: list[str] = field(default_factory=list)
    collaboration_mode: str | None = None
    allow_empty_workspace: bool = False
    process_home: str | None = None
    # ``"none"`` asks for a session that can run no tool at all.
    tool_access: str | None = None


@dataclass(frozen=True, slots=True)
class OmnigentExecutionSelection:
    endpoint_ref: str = "default"
    agent: OmnigentAgentSelection = field(default_factory=OmnigentAgentSelection)
    session: OmnigentSessionSelection = field(default_factory=OmnigentSessionSelection)
    prompt: dict[str, Any] = field(default_factory=dict)
    capture: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class OmnigentResolvedTarget:
    agent_id: str
    source: Literal[
        "agent_id",
        "agent_name",
        "bundle_ref",
        "default_agent_id",
        "default_agent_name",
    ]
    agent_name: str | None = None


def build_omnigent_selection(
    request: AgentExecutionRequest,
) -> OmnigentExecutionSelection:
    """Validate and normalize the Omnigent-specific selection block."""

    if request.agent_kind != "external":
        raise OmnigentAdapterError(
            "Omnigent only supports external agent_kind",
            failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
        )
    if request.agent_id.strip().lower() != "omnigent":
        raise OmnigentAdapterError(
            "Omnigent target selection must not alter top-level agentId; "
            "use agentId='omnigent'",
            failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
        )

    parameters = dict(request.parameters or {})
    leaked = sorted(key for key in _ROOT_SELECTION_KEYS if key in parameters)
    if leaked:
        raise OmnigentAdapterError(
            "Omnigent selection fields must be nested under parameters.omnigent: "
            + ", ".join(leaked),
            failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
        )

    raw = parameters.get("omnigent")
    if raw is None:
        raw_payload: Mapping[str, Any] = {}
    elif isinstance(raw, Mapping):
        raw_payload = raw
    else:
        raise OmnigentAdapterError(
            "parameters.omnigent must be an object",
            failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
        )

    agent = _parse_agent(raw_payload.get("agent"))
    session = _parse_session(raw_payload.get("session"))
    if session.process_home is not None:
        import re

        from moonmind.omnigent.host_services.runtime_scripts import _RUNTIME_CONTEXT_DIR
        if (agent.harness_override != "claude-native" or session.host_type != "external"
            or not re.fullmatch(re.escape(_RUNTIME_CONTEXT_DIR) + r"/[A-Za-z0-9][A-Za-z0-9_.-]*-home", session.process_home)
            or session.process_home.rsplit("/", 1)[1] in {"claude-home", "codex-home"}):
            raise OmnigentAdapterError(
                "process HOME requires the admitted private Claude host directory",
                failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
            )
    try:
        bound_request = bind_omnigent_model_selection(
            request,
            model=_clean(parameters.get("model")) or session.model_override,
            effort=_clean(parameters.get("effort")) or session.reasoning_effort,
        )
    except HarnessPlatformError as exc:
        raise OmnigentAdapterError(
            str(exc), failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS
        ) from exc
    session = replace(
        session,
        model_override=bound_request.parameters["model"],
        reasoning_effort=bound_request.parameters["effort"],
    )
    session = _normalize_session_workspace(
        request=request,
        parameters=parameters,
        session=session,
    )
    _validate_session(session)

    return OmnigentExecutionSelection(
        endpoint_ref=_clean(raw_payload.get("endpointRef")) or "default",
        agent=agent,
        session=session,
        prompt=_mapping(
            raw_payload.get("prompt"),
            field_name="parameters.omnigent.prompt",
        ),
        capture=_mapping(
            raw_payload.get("capture"),
            field_name="parameters.omnigent.capture",
        ),
    )


async def resolve_omnigent_target(
    selection: OmnigentExecutionSelection,
    *,
    list_agents: Callable[[], Awaitable[list[Mapping[str, Any]]]],
    upload_agent_bundle: Callable[[str], Awaitable[Mapping[str, Any]]],
    default_agent: OmnigentAgentSelection | None,
) -> OmnigentResolvedTarget:
    """Resolve target agent in the MM-990 canonical order."""

    agent = selection.agent
    if agent.agent_id:
        return OmnigentResolvedTarget(agent_id=agent.agent_id, source="agent_id")

    if agent.agent_name:
        resolved = await _resolve_agent_name(agent.agent_name, list_agents=list_agents)
        return OmnigentResolvedTarget(
            agent_id=resolved,
            source="agent_name",
            agent_name=agent.agent_name,
        )

    if agent.bundle_ref:
        created = await upload_agent_bundle(agent.bundle_ref)
        created_id = _extract_agent_id(created)
        if created_id:
            return OmnigentResolvedTarget(
                agent_id=created_id,
                source="bundle_ref",
            )
        raise OmnigentAdapterError(
            "Omnigent bundle upload did not return an agent id",
            failure_class="integration_error",
        )

    if default_agent and default_agent.agent_id:
        return OmnigentResolvedTarget(
            agent_id=default_agent.agent_id,
            source="default_agent_id",
        )

    default_name = _clean(default_agent.agent_name if default_agent else None)
    if default_name:
        resolved = await _resolve_agent_name(default_name, list_agents=list_agents)
        return OmnigentResolvedTarget(
            agent_id=resolved,
            source="default_agent_name",
            agent_name=default_name,
        )

    raise OmnigentAdapterError(
        "Unable to resolve Omnigent target agent",
        failure_class="integration_error",
    )


# Workflow launch-default entry whose tools every workflow Claude launch denies.
CLAUDE_DISALLOWED_TOOLS_DEFAULTS_KEY = "claude-native:disallowedTools"


# Tools a ``toolAccess: none`` Claude session denies. Its ``dontAsk`` mode
# already refuses every tool that would ask; this list also covers the tools
# that run without asking (reads, search, sub-agents, Skills, task lists) and
# the ``omnigent`` MCP server, whose tools create sessions and schedules.
CLAUDE_NO_TOOL_ACCESS_DENIES = (
    "Agent",
    "Task",
    "Bash",
    "BashOutput",
    "KillShell",
    "Read",
    "Write",
    "Edit",
    "MultiEdit",
    "NotebookRead",
    "NotebookEdit",
    "Glob",
    "Grep",
    "LS",
    "LSP",
    "WebFetch",
    "WebSearch",
    "Skill",
    "SlashCommand",
    "ToolSearch",
    "TodoWrite",
    "TaskCreate",
    "TaskGet",
    "TaskList",
    "TaskUpdate",
    "TaskOutput",
    "TaskStop",
    "Workflow",
    "Monitor",
    "CronCreate",
    "CronDelete",
    "CronList",
    "RemoteTrigger",
    "PushNotification",
    "SendMessage",
    "ListAgents",
    "EnterWorktree",
    "ExitWorktree",
    "EnterPlanMode",
    "ExitPlanMode",
    "AskUserQuestion",
    "mcp__omnigent",
)


class OmnigentToolAccessError(OmnigentAdapterError):
    """A session without tool access cannot be enforced on this launch.

    Raised before Omnigent creates a session, so nothing runs unrestricted.
    """

    code = "omnigent_tool_access_unsupported"

    def __init__(self, message: str) -> None:
        super().__init__(message, failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS)


class OmnigentLaunchPermissionError(OmnigentAdapterError):
    """A workflow launch authored a permission choice that can wait for a person.

    Nobody answers prompts inside a workflow step, so the launch is refused
    before Omnigent creates or forks a session; a retry is refused the same way.
    """

    code = "omnigent_launch_permission_prompts"

    def __init__(self, message: str) -> None:
        super().__init__(message, failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS)


def _shown(value: str | None) -> str:
    return "(no value)" if value is None else value[:80]


# Codex options that take the next argument as their value, so that value is
# never read as an option of its own.
_CODEX_VALUE_OPTIONS = frozenset(
    "-c --config -s --sandbox -a --ask-for-approval -p --profile --add-dir -m "
    "--model -C --cd -i --image --local-provider --enable --disable "
    "--remote-auth-token-env".split()
)
_CODEX_CONFIG_SIDES = {
    "approval_policy": "approval",
    "approvals_reviewer": "reviewer",
    "sandbox_mode": "sandbox",
    "default_permissions": "sandbox",
}


def _codex_config_value(raw: str) -> str:
    """Read a ``-c key=value`` value the way Codex does: TOML, else literal."""

    import tomllib

    try:
        value = tomllib.loads(f"value = {raw}")["value"]
    except tomllib.TOMLDecodeError:
        return raw.strip().strip("'\"")
    return value if isinstance(value, str) else raw.strip()


@dataclass(frozen=True, slots=True)
class _CodexPermissionOption:
    # ``approval`` and ``sandbox`` are the two halves of the pair; ``bypass``
    # covers both, ``reviewer`` picks who answers, ``asking`` presets ask.
    side: str
    value: str | None
    shown: str
    tokens: list[str]


def _codex_permission_options(args: list[str]) -> list[_CodexPermissionOption]:
    found: list[_CodexPermissionOption] = []
    index = 0
    while index < len(args) and args[index] != "--":
        arg = args[index]
        if arg.startswith("--"):
            flag, joined, value = arg.partition("=")
        elif arg.startswith("-") and len(arg) > 1:
            flag, value = arg[:2], arg[2:].removeprefix("=")
            joined = "=" if len(arg) > 2 else ""
        else:
            index += 1
            continue
        span = 1
        if flag in _CODEX_VALUE_OPTIONS and not joined:
            span = 2
            value = args[index + 1] if index + 1 < len(args) else None
        tokens = args[index : index + span]
        index += span
        if flag in {"-a", "--ask-for-approval"}:
            shown = f"--ask-for-approval {_shown(value)}"
            found.append(_CodexPermissionOption("approval", value, shown, tokens))
        elif flag in {"-s", "--sandbox"}:
            shown = f"--sandbox {_shown(value)}"
            found.append(_CodexPermissionOption("sandbox", value, shown, tokens))
        elif flag in {"-c", "--config"} and value is not None:
            key, _, raw = value.partition("=")
            side = _CODEX_CONFIG_SIDES.get(key.strip())
            if side is not None:
                setting = _codex_config_value(raw)
                shown = f"-c {key.strip()}={_shown(setting)}"
                found.append(_CodexPermissionOption(side, setting, shown, tokens))
        elif flag in {"--dangerously-bypass-approvals-and-sandbox", "--yolo"}:
            found.append(_CodexPermissionOption("bypass", None, flag, tokens))
        elif flag in {"--full-auto", "--approve-for-me", "--not-so-yolo"}:
            # These ask on request; automatic review still asks about actions
            # it judges unsafe.
            found.append(_CodexPermissionOption("asking", None, flag, tokens))
    return found


def _unattended_codex_args(args: list[str], defaults: list[str]) -> list[str]:
    """Keep an unattended authored choice and fill its omitted half."""

    options = _codex_permission_options(args)
    sides = {option.side for option in options}
    never_asks = bool(sides & {"approval", "bypass"})
    for option in options:
        if (
            option.side == "asking"
            or (option.side == "approval" and option.value != "never")
            or (option.side == "reviewer" and not never_asks)
        ):
            shown = option.shown
            raise OmnigentLaunchPermissionError(
                "Workflow steps run unattended, but terminalLaunchArgs choose a "
                f"Codex permission that can wait for a person: {shown}. Use "
                "--ask-for-approval never (an authored --sandbox is kept) or "
                "--dangerously-bypass-approvals-and-sandbox, or leave the "
                "permission options out for the workflow default."
            )
    if "bypass" in sides:
        return args
    if not sides:
        return [*args, *defaults]
    missing = {"approval", "sandbox"} - sides
    return [
        *args,
        *(
            token
            for option in _codex_permission_options(defaults)
            if option.side in missing
            for token in option.tokens
        ),
    ]


# Modes that never wait for a person; dontAsk denies whatever it would ask.
_UNATTENDED_CLAUDE_MODES = frozenset({"bypassPermissions", "dontAsk"})


def _claude_permission_options(args: list[str]) -> list[tuple[str, str | None]]:
    found: list[tuple[str, str | None]] = []
    for index, arg in enumerate(args):
        if arg == "--":
            break
        flag, joined, attached = arg.partition("=")
        if flag == "--permission-mode":
            following = args[index + 1] if index + 1 < len(args) else None
            found.append(("mode", attached if joined else following))
        elif arg in {"--dangerously-skip-permissions", "--restricted"}:
            found.append((arg, None))
    return found


def authors_claude_permission(args: list[str]) -> bool:
    """Whether authored Claude arguments choose a permission mode themselves."""

    return any(
        kind in {"mode", "--dangerously-skip-permissions"}
        for kind, _ in _claude_permission_options(args)
    )


def _unattended_claude_args(args: list[str], defaults: list[str]) -> list[str]:
    for kind, mode in _claude_permission_options(args):
        if kind == "--restricted" or (
            kind == "mode" and mode not in _UNATTENDED_CLAUDE_MODES
        ):
            shown = (
                "--restricted, which refuses bypassPermissions and leaves some "
                "writes to a person"
                if kind == "--restricted"
                else f"--permission-mode {_shown(mode)}"
            )
            raise OmnigentLaunchPermissionError(
                "Workflow steps run unattended, but terminalLaunchArgs choose a "
                f"Claude permission mode that can wait for a person: {shown}. Use "
                "--permission-mode bypassPermissions, or dontAsk to deny what it "
                "would ask about, or leave the mode out for the workflow default."
            )
    return args if authors_claude_permission(args) else [*args, *defaults]


_UNATTENDED_LAUNCH = {
    "claude-native": _unattended_claude_args,
    "codex-native": _unattended_codex_args,
}


def _no_tool_claude_args(args: list[str]) -> list[str]:
    """Launch Claude so that it can run no tool, or refuse the launch."""

    for kind, mode in _claude_permission_options(args):
        if kind != "mode" or mode != "dontAsk":
            shown = kind if kind != "mode" else f"--permission-mode {_shown(mode)}"
            raise OmnigentToolAccessError(
                "A session without tool access launches Claude with "
                f"--permission-mode dontAsk, but terminalLaunchArgs choose {shown}."
            )
    restricted = list(args)
    if not authors_claude_permission(restricted):
        restricted.extend(["--permission-mode", "dontAsk"])
    merge_disallowed_tools(restricted, list(CLAUDE_NO_TOOL_ACCESS_DENIES))
    return restricted


def build_omnigent_session_create_payload(
    *,
    request: AgentExecutionRequest,
    selection: OmnigentExecutionSelection,
    target: OmnigentResolvedTarget,
    launch_defaults: Mapping[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Build the JSON session-create payload sent to Omnigent.

    With workflow ``launch_defaults``, raises
    :class:`OmnigentLaunchPermissionError` for an authored permission choice
    that can wait for a person.
    """

    session = selection.session
    terminal_launch_args = list(session.terminal_launch_args)
    # Only workflow execution supplies its frozen defaults. Interactive callers,
    # where a person can answer, and rows frozen before a harness had a default
    # keep their authored arguments as written.
    defaults = launch_defaults or {}
    harness = selection.agent.harness_override or ""
    if session.tool_access == "none":
        # Only the Claude harness can deny every tool at launch. Other
        # harnesses refuse instead of starting a session that could use tools.
        if harness != "claude-native":
            raise OmnigentToolAccessError(
                "This step must run without tool access, which only the "
                f"claude-native harness enforces at launch; {harness or 'this harness'} "
                "cannot. Use a Claude Code Provider Profile."
            )
        terminal_launch_args = _no_tool_claude_args(terminal_launch_args)
    if harness in _UNATTENDED_LAUNCH and harness in defaults:
        terminal_launch_args = _UNATTENDED_LAUNCH[harness](
            terminal_launch_args, defaults[harness]
        )
    if harness == "claude-native":
        merge_disallowed_tools(
            terminal_launch_args,
            defaults.get(CLAUDE_DISALLOWED_TOOLS_DEFAULTS_KEY, []),
        )
    title = (
        session.title
        or _clean((request.parameters or {}).get("title"))
        or "MoonMind Agent Task"
    )
    payload: dict[str, Any] = {
        "agent_id": target.agent_id,
        "title": title,
        # §16 rule 4: session labels carry MoonMind ids and the idempotency key
        # but never secrets; caller-supplied labels are guarded before merge.
        "labels": enforce_id_only_labels(
            {
                "moonmind.correlation_id": request.correlation_id,
                "moonmind.idempotency_key": request.idempotency_key,
                **session.labels,
            }
        ),
        "host_type": session.host_type,
        "workspace": session.workspace,
        "model_override": session.model_override,
        "reasoning_effort": session.reasoning_effort,
        "terminal_launch_args": terminal_launch_args,
        "process_home": session.process_home,
    }
    if session.host_type == "external":
        payload["host_id"] = session.host_id
    if session.collaboration_mode:
        payload["collaboration_mode"] = session.collaboration_mode
    return {key: value for key, value in payload.items() if value is not None}


class OmnigentExternalAdapter(BaseExternalAgentAdapter):
    """Registry entry for Omnigent; execution uses integration.omnigent.execute."""

    def __init__(self) -> None:
        super().__init__(accepted_agent_ids=frozenset({"omnigent"}))

    @property
    def provider_capability(self) -> ProviderCapabilityDescriptor:
        return _OMNIGENT_CAPABILITY

    async def do_start(
        self,
        request: AgentExecutionRequest,
        title: str,
        description: str,
        metadata: dict[str, Any],
    ) -> AgentRunHandle:
        raise RuntimeError(
            "Omnigent executes via integration.omnigent.execute only; "
            "start activity is not registered for this provider."
        )

    async def do_status(self, run_id: str) -> AgentRunStatus:
        raise RuntimeError(
            "Omnigent uses streaming execution; status polling is unused."
        )

    async def do_fetch_result(self, run_id: str) -> AgentRunResult:
        raise RuntimeError("Omnigent uses streaming execution; fetch_result is unused.")

    async def do_cancel(self, run_id: str) -> AgentRunStatus:
        raise RuntimeError("Omnigent cancels via activity cancellation on execute.")


def _parse_agent(raw: object) -> OmnigentAgentSelection:
    payload = _mapping(raw, field_name="parameters.omnigent.agent")
    return OmnigentAgentSelection(
        agent_id=_clean(payload.get("agentId")),
        agent_name=_clean(payload.get("agentName")),
        bundle_ref=_clean(payload.get("bundleRef")),
        harness_override=_clean(payload.get("harnessOverride")),
    )


def _parse_session(raw: object) -> OmnigentSessionSelection:
    payload = _mapping(raw, field_name="parameters.omnigent.session")
    host_type = _clean(payload.get("hostType")) or "managed"
    if host_type not in {"managed", "external"}:
        raise OmnigentAdapterError(
            "parameters.omnigent.session.hostType must be 'managed' or 'external'",
            failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
        )
    labels = _mapping(
        payload.get("labels"),
        field_name="parameters.omnigent.session.labels",
    )
    launch_args = payload.get("terminalLaunchArgs") or []
    if not isinstance(launch_args, list) or not all(
        isinstance(item, str) for item in launch_args
    ):
        raise OmnigentAdapterError(
            "parameters.omnigent.session.terminalLaunchArgs must be a string array",
            failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
        )
    tool_access = payload.get("toolAccess")
    if tool_access is not None and tool_access != "none":
        raise OmnigentAdapterError(
            "parameters.omnigent.session.toolAccess must be 'none' when set",
            failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
        )
    return OmnigentSessionSelection(
        host_type=host_type,
        host_id=_clean(payload.get("hostId")),
        process_home=_clean(payload.get("processHome")),
        workspace=_clean(payload.get("workspace")),
        title=_clean(payload.get("title")),
        labels=dict(labels),
        model_override=_clean(payload.get("modelOverride")),
        reasoning_effort=_clean(payload.get("reasoningEffort")),
        terminal_launch_args=list(launch_args),
        collaboration_mode=_clean(payload.get("collaborationMode")),
        allow_empty_workspace=bool(payload.get("allowEmptyWorkspace", False)),
        tool_access=tool_access,
    )


def _normalize_session_workspace(
    *,
    request: AgentExecutionRequest,
    parameters: Mapping[str, Any],
    session: OmnigentSessionSelection,
) -> OmnigentSessionSelection:
    if session.host_type != "managed" or session.workspace:
        return session

    repository = _find_repository_url(request.workspace_spec)
    workspace_context = parameters.get("workspaceContext")
    if repository is None and isinstance(workspace_context, Mapping):
        repository = _find_repository_url(workspace_context)
    omnigent = parameters.get("omnigent")
    if repository is None and isinstance(omnigent, Mapping):
        nested_context = omnigent.get("workspaceContext")
        if isinstance(nested_context, Mapping):
            repository = _find_repository_url(nested_context)

    if repository is None:
        return session

    workspace = _repository_workspace_value(repository, request.workspace_spec)
    return replace(session, workspace=workspace)


def _validate_session(session: OmnigentSessionSelection) -> None:
    if session.host_type == "managed":
        if session.host_id:
            raise OmnigentAdapterError(
                "Managed Omnigent sessions reject caller-provided hostId",
                failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
            )
        if not session.workspace and not session.allow_empty_workspace:
            raise OmnigentAdapterError(
                "Managed Omnigent sessions require a repository workspace or "
                "parameters.omnigent.session.allowEmptyWorkspace=true",
                failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
            )
        if session.workspace and not _is_git_url_with_optional_branch(
            session.workspace
        ):
            raise OmnigentAdapterError(
                "Managed Omnigent session.workspace must be a git repository "
                "URL or absent",
                failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
            )
        return

    if not session.host_id:
        raise OmnigentAdapterError(
            "External Omnigent sessions require hostId",
            failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
        )
    if not session.workspace:
        raise OmnigentAdapterError(
            "External Omnigent sessions require an absolute host workspace path",
            failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
        )
    if _is_git_url_with_optional_branch(session.workspace):
        raise OmnigentAdapterError(
            "External Omnigent session.workspace must be a host path, "
            "not a repository URL",
            failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
        )
    if not session.workspace.startswith("/"):
        raise OmnigentAdapterError(
            "External Omnigent session.workspace must be an absolute host path",
            failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
        )


async def _resolve_agent_name(
    agent_name: str,
    *,
    list_agents: Callable[[], Awaitable[list[Mapping[str, Any]]]],
) -> str:
    for agent in await list_agents():
        if _clean(agent.get("name")) == agent_name:
            agent_id = _extract_agent_id(agent)
            if agent_id:
                return agent_id
    raise OmnigentAdapterError(
        f"Unknown Omnigent agent name: {agent_name}",
        failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
    )


def _extract_agent_id(payload: Mapping[str, Any]) -> str | None:
    return (
        _clean(payload.get("id"))
        or _clean(payload.get("agentId"))
        or _clean(payload.get("agent_id"))
        or None
    )


def _find_repository_url(payload: Mapping[str, Any] | None) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    for key in ("repository", "repositoryUrl", "repoUrl", "gitUrl"):
        value = payload.get(key)
        if isinstance(value, str):
            if _is_git_url_with_optional_branch(value):
                return value
            try:
                normalized, source_kind = normalize_repository_source(value)
            except RepositorySourceError:
                normalized = ""
                source_kind = ""
            if source_kind in {"github_https", "remote"} and normalized:
                return normalized
        if isinstance(value, Mapping):
            nested = _find_repository_url(value)
            if nested:
                return nested
    return None


def _repository_workspace_value(
    repository: str,
    workspace_spec: Mapping[str, Any],
) -> str:
    branch = _clean(workspace_spec.get("branch")) or _clean(
        workspace_spec.get("startingBranch")
    )
    if branch and "#" not in repository:
        return f"{repository}#{branch}"
    return repository


def _is_git_url_with_optional_branch(value: str) -> bool:
    candidate = value.split("#", 1)[0]
    parsed = urlparse(candidate)
    if parsed.scheme in {"http", "https", "ssh", "git"} and parsed.netloc:
        return True
    if candidate.startswith("git@") and ":" in candidate:
        return True
    return False


def _mapping(raw: object, *, field_name: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise OmnigentAdapterError(
            f"{field_name} must be an object",
            failure_class=_INVALID_SESSION_PAYLOAD_FAILURE_CLASS,
        )
    return dict(raw)


def _clean(value: object | None) -> str | None:
    text = str(value or "").strip()
    return text or None


__all__ = [
    "OmnigentAdapterError",
    "OmnigentAgentSelection",
    "OmnigentExecutionSelection",
    "OmnigentExternalAdapter",
    "OmnigentLaunchPermissionError",
    "OmnigentResolvedTarget",
    "OmnigentSessionSelection",
    "authors_claude_permission",
    "build_omnigent_selection",
    "build_omnigent_session_create_payload",
    "resolve_omnigent_target",
]
