"""Workflow-step Codex sessions launch without approval prompts.

A MoonMind workflow step has no human at the Codex terminal. MoonMind used to
send no Codex permission flags, so steps inherited Codex's own default. The
host bubblewrap sandbox cannot create namespaces, so every first command asks
to run unsandboxed; that default changed from automatic review to asking the
user, and mm:7baa29a9-4ad1-4578-a0be-b27af4042b65-2026-11-19T07:09:16Z waited
six hours on a prompt nobody could answer.

Any authored permission option used to switch the whole default off, so a
sandbox-only choice launched with no approval policy and a choice that asks
launched unchanged (MoonLadderStudios/MoonMind#5750). An authored choice is now
kept only when it cannot wait for a person; an omitted half comes from the
attempt's frozen default.
"""

import pytest

from moonmind.workflows.adapters.omnigent_agent_adapter import (
    OmnigentLaunchPermissionError,
)
from tests.unit.omnigent.test_headless_claude_permission_mode import (
    _bind_generic,
    _launch_args,
    _request,
)

_FULL_ACCESS = ["--sandbox", "danger-full-access", "--ask-for-approval", "never"]
_NEVER_ASK = ["--ask-for-approval", "never"]
_FULL_SANDBOX = ["--sandbox", "danger-full-access"]


def _codex(*authored: str) -> list[str]:
    request = _request({"terminalLaunchArgs": ["--search", *authored]})
    return _launch_args(_bind_generic(request, "codex-native"))


def test_codex_workflow_session_launches_without_approval_prompts():
    assert _launch_args(_bind_generic(_request(), "codex-native")) == _FULL_ACCESS


def test_codex_unattended_mode_is_added_beside_other_launch_args():
    assert _codex() == ["--search", *_FULL_ACCESS]


@pytest.mark.parametrize(
    "explicit",
    [
        ["--ask-for-approval", "never", "--sandbox", "read-only"],
        ["-a", "never", "-s", "workspace-write"],
        ["--ask-for-approval=never", "--sandbox=danger-full-access"],
        ["-anever", "-sread-only"],
        ["-a=never", "-s=workspace-write"],
        ["-c", 'approval_policy="never"', "-c", "sandbox_mode=read-only"],
        ["--config=approval_policy=never", "--config", 'default_permissions="strict"'],
        ["-capproval_policy='never'", "-c=sandbox_mode=workspace-write"],
        ["--dangerously-bypass-approvals-and-sandbox"],
        ["--yolo"],
        # A reviewer is moot once nothing asks for approval.
        ["-a", "never", "-s", "read-only", "-c", 'approvals_reviewer="user"'],
    ],
)
def test_unattended_codex_choice_is_kept_as_authored(explicit):
    assert _codex(*explicit) == ["--search", *explicit]


@pytest.mark.parametrize(
    ("explicit", "added"),
    [
        # The authored narrower sandbox stays; only the approval half is added.
        (["--sandbox", "read-only"], _NEVER_ASK),
        (["-s", "workspace-write"], _NEVER_ASK),
        (["--sandbox=workspace-write"], _NEVER_ASK),
        (["-c", "sandbox_mode=read-only"], _NEVER_ASK),
        (["-c", "default_permissions=strict"], _NEVER_ASK),
        # A never-ask choice gets the default sandbox it left out.
        (["--ask-for-approval", "never"], _FULL_SANDBOX),
        (["-c", 'approval_policy="never"'], _FULL_SANDBOX),
    ],
)
def test_partial_codex_choice_gets_only_the_missing_default(explicit, added):
    assert _codex(*explicit) == ["--search", *explicit, *added]


@pytest.mark.parametrize(
    ("explicit", "named"),
    [
        (["--ask-for-approval", "on-request"], "--ask-for-approval on-request"),
        (
            ["--sandbox", "read-only", "-a", "on-request"],
            "--ask-for-approval on-request",
        ),
        (["-a=untrusted"], "--ask-for-approval untrusted"),
        (["-aon-failure"], "--ask-for-approval on-failure"),
        (["--ask-for-approval=on-request"], "--ask-for-approval on-request"),
        (["--ask-for-approval"], "--ask-for-approval (no value)"),
        (["--config=approval_policy=on-request"], "-c approval_policy=on-request"),
        (["-c", 'approval_policy="untrusted"'], "-c approval_policy=untrusted"),
        # A value Codex may add later is refused, not guessed.
        (["-a", "sometimes"], "--ask-for-approval sometimes"),
        # Both spellings must agree; the stricter one is not silently dropped.
        (
            ["-a", "never", "-c", "approval_policy=on-request"],
            "approval_policy=on-request",
        ),
        (["--full-auto"], "--full-auto"),
        # Automatic review still asks about actions it judges unsafe.
        (["--approve-for-me"], "--approve-for-me"),
        (["--not-so-yolo"], "--not-so-yolo"),
        (["-c", 'approvals_reviewer="user"'], "-c approvals_reviewer=user"),
        (["-c", "approvals_reviewer=auto_review"], "-c approvals_reviewer=auto_review"),
    ],
)
def test_codex_choice_that_can_ask_is_refused(explicit, named):
    with pytest.raises(OmnigentLaunchPermissionError) as refused:
        _codex(*explicit)

    message = str(refused.value)
    assert refused.value.code == "omnigent_launch_permission_prompts"
    assert refused.value.failure_class == "user_error"
    assert named in message
    assert "--ask-for-approval never" in message
    assert "--dangerously-bypass-approvals-and-sandbox" in message


def test_codex_unrelated_config_overrides_still_receive_the_default():
    request = _request({"terminalLaunchArgs": ["-c", 'model_verbosity="low"']})

    assert _launch_args(_bind_generic(request, "codex-native")) == [
        "-c",
        'model_verbosity="low"',
        *_FULL_ACCESS,
    ]


@pytest.mark.parametrize(
    "authored", [["--search"], ["--ask-for-approval", "on-request"]]
)
def test_codex_session_without_saved_defaults_preserves_authored_arguments(authored):
    from moonmind.workflows.adapters.omnigent_agent_adapter import (
        OmnigentResolvedTarget,
        build_omnigent_selection,
        build_omnigent_session_create_payload,
    )

    bound = _bind_generic(_request({"terminalLaunchArgs": authored}), "codex-native")
    payload = build_omnigent_session_create_payload(
        request=bound,
        selection=build_omnigent_selection(bound),
        target=OmnigentResolvedTarget(agent_id="agent-1", source="agent_id"),
        # A row frozen before this default keeps the arguments it recorded.
        launch_defaults={"claude-native": ["--permission-mode", "bypassPermissions"]},
    )

    assert payload["terminal_launch_args"] == authored
