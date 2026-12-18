"""MM-990 tests for Omnigent request validation and target resolution."""

from __future__ import annotations

import pytest

from moonmind.schemas.agent_runtime_models import AgentExecutionRequest
from moonmind.workflows.adapters.omnigent_agent_adapter import (
    OmnigentAgentSelection,
    OmnigentAdapterError,
    OmnigentExternalAdapter,
    OmnigentResolvedTarget,
    build_omnigent_selection,
    build_omnigent_session_create_payload,
    resolve_omnigent_target,
)


def _request(**overrides: object) -> AgentExecutionRequest:
    payload = {
        "agentKind": "external",
        "agentId": "omnigent",
        "executionProfileRef": "profile:test",
        "correlationId": "corr-1",
        "idempotencyKey": "idem-1",
        "parameters": {
            "title": "MM-990 task",
            "omnigent": {"session": {"allowEmptyWorkspace": True}},
        },
    }
    payload.update(overrides)
    return AgentExecutionRequest(**payload)


def test_omnigent_selection_fields_must_be_nested_under_parameters_omnigent() -> None:
    req = _request(
        parameters={
            "agent": {"agentId": "ag_top"},
            "omnigent": {"session": {"allowEmptyWorkspace": True}},
        }
    )

    with pytest.raises(OmnigentAdapterError) as exc:
        build_omnigent_selection(req)

    assert exc.value.failure_class == "user_error"
    assert "parameters.omnigent" in str(exc.value)


def test_omnigent_selection_does_not_change_top_level_agent_identity() -> None:
    req = _request(
        agentId="omnigent_codex",
        parameters={"omnigent": {"agent": {"agentId": "ag_1"}}},
    )

    with pytest.raises(OmnigentAdapterError) as exc:
        build_omnigent_selection(req)

    assert exc.value.failure_class == "user_error"
    assert "agentId='omnigent'" in str(exc.value)


def test_managed_session_rejects_host_id_and_local_workspace() -> None:
    req = _request(
        parameters={
            "omnigent": {
                "session": {
                    "hostType": "managed",
                    "hostId": "host_1",
                    "workspace": "/work/repo",
                }
            }
        }
    )

    with pytest.raises(OmnigentAdapterError, match="hostId"):
        build_omnigent_selection(req)

    req = _request(
        parameters={
            "omnigent": {
                "session": {
                    "hostType": "managed",
                    "workspace": "/work/repo",
                }
            }
        }
    )

    with pytest.raises(OmnigentAdapterError, match="git repository URL"):
        build_omnigent_selection(req)


def test_managed_session_requires_workspace_unless_explicit_empty_workspace() -> None:
    req = _request(parameters={"omnigent": {"session": {"hostType": "managed"}}})

    with pytest.raises(OmnigentAdapterError, match="allowEmptyWorkspace"):
        build_omnigent_selection(req)

    allowed = _request(
        parameters={
            "omnigent": {
                "session": {"hostType": "managed", "allowEmptyWorkspace": True}
            }
        }
    )

    selection = build_omnigent_selection(allowed)

    assert selection.session.workspace is None
    assert selection.session.allow_empty_workspace is True


def test_managed_repository_task_normalizes_repo_url_and_branch() -> None:
    req = _request(
        workspaceSpec={
            "repository": "https://github.com/MoonLadderStudios/MoonMind.git",
            "branch": "feature/mm-990",
        },
        parameters={
            "title": "Edit repo",
            "omnigent": {"session": {"hostType": "managed"}},
        },
    )

    selection = build_omnigent_selection(req)

    assert (
        selection.session.workspace
        == "https://github.com/MoonLadderStudios/MoonMind.git#feature/mm-990"
    )


def test_managed_repository_task_normalizes_github_slug() -> None:
    req = _request(
        workspaceSpec={
            "repository": "MoonLadderStudios/Tactics",
            "workspaceLocator": {
                "kind": "sandbox",
                "workspaceId": "710b70b2b7957c3094f196ce",
                "relativePath": "repo",
            },
        },
        parameters={
            "repository": "MoonLadderStudios/Tactics",
            "omnigent": {"session": {"hostType": "managed"}},
        },
    )

    selection = build_omnigent_selection(req)

    assert (
        selection.session.workspace
        == "https://github.com/MoonLadderStudios/Tactics.git"
    )


def test_managed_repository_task_uses_starting_branch_not_target_branch() -> None:
    req = _request(
        workspaceSpec={
            "repository": "https://github.com/MoonLadderStudios/MoonMind.git",
            "startingBranch": "main",
            "targetBranch": "feature/mm-990",
        },
        parameters={
            "title": "Edit repo",
            "omnigent": {"session": {"hostType": "managed"}},
        },
    )

    selection = build_omnigent_selection(req)

    assert (
        selection.session.workspace
        == "https://github.com/MoonLadderStudios/MoonMind.git#main"
    )


def test_external_session_requires_host_id_absolute_path_and_rejects_repo_url() -> None:
    missing = _request(
        parameters={
            "omnigent": {
                "session": {"hostType": "external", "workspace": "/workspace/repo"}
            }
        }
    )
    with pytest.raises(OmnigentAdapterError, match="hostId"):
        build_omnigent_selection(missing)

    relative = _request(
        parameters={
            "omnigent": {
                "session": {
                    "hostType": "external",
                    "hostId": "host_1",
                    "workspace": "workspace/repo",
                }
            }
        }
    )
    with pytest.raises(OmnigentAdapterError, match="absolute host path"):
        build_omnigent_selection(relative)

    repo_url = _request(
        parameters={
            "omnigent": {
                "session": {
                    "hostType": "external",
                    "hostId": "host_1",
                    "workspace": "https://github.com/org/repo.git",
                }
            }
        }
    )
    with pytest.raises(OmnigentAdapterError, match="not a repository URL"):
        build_omnigent_selection(repo_url)


@pytest.mark.asyncio
async def test_target_resolution_order() -> None:
    agents = [{"id": "ag_named", "name": "codex-native-ui"}]
    calls: list[str] = []

    async def list_agents() -> list[dict[str, str]]:
        calls.append("list")
        return agents

    async def upload(bundle_ref: str) -> dict[str, str]:
        calls.append(f"upload:{bundle_ref}")
        return {"id": "ag_bundle"}

    direct = build_omnigent_selection(
        _request(
            parameters={
                "omnigent": {
                    "agent": {"agentId": "ag_direct"},
                    "session": {"allowEmptyWorkspace": True},
                }
            }
        )
    )
    assert (await resolve_omnigent_target(
        direct,
        list_agents=list_agents,
        upload_agent_bundle=upload,
        default_agent=None,
    )).source == "agent_id"
    assert calls == []

    named = build_omnigent_selection(
        _request(
            parameters={
                "omnigent": {
                    "agent": {"agentName": "codex-native-ui"},
                    "session": {"allowEmptyWorkspace": True},
                }
            }
        )
    )
    assert (await resolve_omnigent_target(
        named,
        list_agents=list_agents,
        upload_agent_bundle=upload,
        default_agent=None,
    )).agent_id == "ag_named"

    bundle = build_omnigent_selection(
        _request(
            parameters={
                "omnigent": {
                    "agent": {"bundleRef": "artifact://bundle"},
                    "session": {"allowEmptyWorkspace": True},
                }
            }
        )
    )
    assert (await resolve_omnigent_target(
        bundle,
        list_agents=list_agents,
        upload_agent_bundle=upload,
        default_agent=None,
    )).source == "bundle_ref"

    default = build_omnigent_selection(_request())
    assert (await resolve_omnigent_target(
        default,
        list_agents=list_agents,
        upload_agent_bundle=upload,
        default_agent=OmnigentAgentSelection(agent_name="codex-native-ui"),
    )).source == "default_agent_name"

    calls.clear()
    resolved_default_id = await resolve_omnigent_target(
        default,
        list_agents=list_agents,
        upload_agent_bundle=upload,
        default_agent=OmnigentAgentSelection(agent_id="ag_durable"),
    )
    assert resolved_default_id.agent_id == "ag_durable"
    assert resolved_default_id.source == "default_agent_id"
    assert calls == []

    with pytest.raises(OmnigentAdapterError) as exc:
        await resolve_omnigent_target(
            default,
            list_agents=list_agents,
            upload_agent_bundle=upload,
            default_agent=None,
        )
    assert exc.value.failure_class == "integration_error"


def test_session_create_payload_host_id_rules() -> None:
    managed_req = _request(
        workspaceSpec={
            "repository": "https://github.com/org/repo.git",
            "branch": "main",
        }
    )
    managed_selection = build_omnigent_selection(managed_req)
    payload = build_omnigent_session_create_payload(
        request=managed_req,
        selection=managed_selection,
        target=OmnigentResolvedTarget(agent_id="ag_1", source="agent_id"),
    )

    assert payload["workspace"] == "https://github.com/org/repo.git#main"
    assert payload["host_type"] == "managed"
    assert "host_id" not in payload

    external_req = _request(
        parameters={
            "omnigent": {
                "session": {
                    "hostType": "external",
                    "hostId": "host_1",
                    "workspace": "/workspace/repo",
                }
            }
        }
    )
    external_selection = build_omnigent_selection(external_req)
    payload = build_omnigent_session_create_payload(
        request=external_req,
        selection=external_selection,
        target=OmnigentResolvedTarget(agent_id="ag_1", source="agent_id"),
    )
    assert payload["host_id"] == "host_1"


def test_codex_gh_session_keeps_authored_terminal_arguments() -> None:
    req = _request(
        parameters={
            "requiredCapabilities": ["git", "gh"],
            "omnigent": {
                "agent": {"agentName": "codex-native-ui"},
                "session": {
                    "hostType": "external",
                    "hostId": "host_1",
                    "workspace": "/workspaces/run",
                    "terminalLaunchArgs": ["--no-alt-screen"],
                },
            },
        }
    )
    selection = build_omnigent_selection(req)

    payload = build_omnigent_session_create_payload(
        request=req,
        selection=selection,
        target=OmnigentResolvedTarget(
            agent_id="ag_codex",
            source="agent_id",
        ),
    )

    assert payload["terminal_launch_args"] == ["--no-alt-screen"]


def test_codex_session_without_gh_keeps_authored_shell_policy() -> None:
    req = _request(
        parameters={
            "requiredCapabilities": ["git"],
            "omnigent": {
                "session": {
                    "hostType": "external",
                    "hostId": "host_1",
                    "workspace": "/workspaces/run",
                    "terminalLaunchArgs": ["--no-alt-screen"],
                }
            },
        }
    )
    selection = build_omnigent_selection(req)

    payload = build_omnigent_session_create_payload(
        request=req,
        selection=selection,
        target=OmnigentResolvedTarget(
            agent_id="ag_codex",
            source="agent_name",
            agent_name="codex-native-ui",
        ),
    )

    assert payload["terminal_launch_args"] == ["--no-alt-screen"]


def test_session_create_payload_keeps_id_only_labels() -> None:
    req = _request(
        parameters={
            "omnigent": {
                "session": {
                    "allowEmptyWorkspace": True,
                    "labels": {"moonmind.team": "platform"},
                }
            }
        }
    )
    selection = build_omnigent_selection(req)

    payload = build_omnigent_session_create_payload(
        request=req,
        selection=selection,
        target=OmnigentResolvedTarget(agent_id="ag_1", source="agent_id"),
    )

    assert payload["labels"] == {
        "moonmind.correlation_id": "corr-1",
        "moonmind.idempotency_key": "idem-1",
        "moonmind.team": "platform",
    }


def test_session_create_payload_rejects_secret_like_label_value() -> None:
    """A secret-shaped label value passes the request schema but §16 rejects it."""

    from moonmind.omnigent.bridge_security import OmnigentAuthorizationError

    req = _request(
        parameters={
            "omnigent": {
                "session": {
                    "allowEmptyWorkspace": True,
                    "labels": {
                        "moonmind.note": (
                            "ghp_0123456789abcdefghijABCDEFGHIJ012345"
                        )
                    },
                }
            }
        }
    )
    selection = build_omnigent_selection(req)

    with pytest.raises(OmnigentAuthorizationError) as exc:
        build_omnigent_session_create_payload(
            request=req,
            selection=selection,
            target=OmnigentResolvedTarget(agent_id="ag_1", source="agent_id"),
        )

    assert exc.value.failure_class == "user_error"


def test_session_create_payload_rejects_non_schema_secret_label_key() -> None:
    """§16 rejects credential-shaped label keys the request schema does not flag."""

    from moonmind.omnigent.bridge_security import OmnigentAuthorizationError

    req = _request(
        parameters={
            "omnigent": {
                "session": {
                    "allowEmptyWorkspace": True,
                    "labels": {"session.cookie": "value"},
                }
            }
        }
    )
    selection = build_omnigent_selection(req)

    with pytest.raises(OmnigentAuthorizationError):
        build_omnigent_session_create_payload(
            request=req,
            selection=selection,
            target=OmnigentResolvedTarget(agent_id="ag_1", source="agent_id"),
        )


def test_omnigent_external_adapter_capability_is_streaming_gateway() -> None:
    adapter = OmnigentExternalAdapter()
    cap = adapter.provider_capability

    assert cap.provider_name == "omnigent"
    assert cap.execution_style == "streaming_gateway"
    assert cap.supports_callbacks is False
    assert cap.supports_cancel is False
    assert cap.supports_result_fetch is False


@pytest.mark.asyncio
async def test_omnigent_adapter_accepts_only_canonical_agent_id() -> None:
    adapter = OmnigentExternalAdapter()

    with pytest.raises(RuntimeError, match="integration.omnigent.execute"):
        await adapter.start(_request())

    for alias in (
        "omnigent_session",
        "omnigent_claude",
        "omnigent_codex",
        "omnigent_polly",
    ):
        with pytest.raises(ValueError, match="only supports agent_id"):
            await adapter.start(_request(agentId=alias))


@pytest.mark.asyncio
async def test_omnigent_adapter_rejects_non_external_agent_kind() -> None:
    adapter = OmnigentExternalAdapter()
    request = _request(agentKind="managed")

    with pytest.raises(ValueError, match="only supports external agent_kind"):
        await adapter.start(request)


@pytest.mark.asyncio
async def test_omnigent_unused_polling_hooks_fail_loudly() -> None:
    adapter = OmnigentExternalAdapter()

    with pytest.raises(RuntimeError, match="status polling is unused"):
        await adapter.do_status("run-1")
    with pytest.raises(RuntimeError, match="fetch_result is unused"):
        await adapter.do_fetch_result("run-1")
    with pytest.raises(RuntimeError, match="activity cancellation"):
        await adapter.do_cancel("run-1")


def _tool_access_payload(harness: str, **session: object) -> dict:
    from moonmind.omnigent.bridge_store import WORKFLOW_LAUNCH_DEFAULTS

    req = _request(
        parameters={
            "omnigent": {
                "agent": {"agentId": "ag_1", "harnessOverride": harness},
                "session": {"allowEmptyWorkspace": True, **session},
            }
        }
    )
    return build_omnigent_session_create_payload(
        request=req,
        selection=build_omnigent_selection(req),
        target=OmnigentResolvedTarget(agent_id="ag_1", source="agent_id"),
        launch_defaults=WORKFLOW_LAUNCH_DEFAULTS,
    )


def test_no_tool_access_launches_claude_unable_to_run_any_tool() -> None:
    from moonmind.workflows.adapters.omnigent_agent_adapter import (
        CLAUDE_NO_TOOL_ACCESS_DENIES,
    )

    args = _tool_access_payload("claude-native", toolAccess="none")[
        "terminal_launch_args"
    ]

    # dontAsk refuses every tool that would ask; the deny list covers the
    # ones that never ask and the Omnigent MCP server.
    assert args[:2] == ["--permission-mode", "dontAsk"]
    assert "bypassPermissions" not in args
    assert args[2] == "--disallowedTools"
    denied = args[3].split(",")
    assert args[4:] == []
    essential = {"Agent", "Task", "Bash", "Read", "Write", "Edit", "Glob", "Grep"}
    essential |= {"WebFetch", "WebSearch", "Skill", "ScheduleWakeup", "mcp__omnigent"}
    assert essential <= set(denied)
    assert set(CLAUDE_NO_TOOL_ACCESS_DENIES) <= set(denied)


def test_no_tool_access_keeps_an_authored_dont_ask_and_merges_denials() -> None:
    args = _tool_access_payload(
        "claude-native",
        toolAccess="none",
        terminalLaunchArgs=["--permission-mode=dontAsk", "--disallowedTools", "X"],
    )["terminal_launch_args"]

    assert args[0] == "--permission-mode=dontAsk"
    assert args[1] == "--disallowedTools"
    assert args[2].startswith("X,") and "mcp__omnigent" in args[2]
    assert len(args) == 3


@pytest.mark.parametrize(
    "authored",
    [
        ["--permission-mode", "bypassPermissions"],
        ["--dangerously-skip-permissions"],
        ["--permission-mode", "plan"],
    ],
)
def test_no_tool_access_refuses_a_permission_choice_that_runs_tools(authored) -> None:
    from moonmind.workflows.adapters.omnigent_agent_adapter import (
        OmnigentToolAccessError,
    )

    with pytest.raises(OmnigentToolAccessError) as refused:
        _tool_access_payload(
            "claude-native", toolAccess="none", terminalLaunchArgs=authored
        )

    assert refused.value.code == "omnigent_tool_access_unsupported"
    assert "dontAsk" in str(refused.value)


@pytest.mark.parametrize("harness", ["codex-native", "opencode-native", ""])
def test_no_tool_access_refuses_routes_that_cannot_enforce_it(harness) -> None:
    from moonmind.workflows.adapters.omnigent_agent_adapter import (
        OmnigentToolAccessError,
    )

    with pytest.raises(OmnigentToolAccessError) as refused:
        _tool_access_payload(harness, toolAccess="none")

    assert refused.value.failure_class == "user_error"
    assert "claude-native" in str(refused.value)


def test_tool_access_accepts_only_none() -> None:
    with pytest.raises(OmnigentAdapterError, match="toolAccess must be 'none'"):
        _tool_access_payload("claude-native", toolAccess="read")


def test_sessions_without_tool_access_keep_unattended_defaults() -> None:
    args = _tool_access_payload("claude-native")["terminal_launch_args"]

    assert args == [
        "--permission-mode",
        "bypassPermissions",
        "--disallowedTools",
        "ScheduleWakeup",
    ]
