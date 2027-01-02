import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from moonmind.omnigent.host_services.runtime_scripts import OmnigentRuntimeScriptService
from tests.helpers.provider_egress import minimax_egress  # noqa: F401


@pytest.mark.parametrize("materializer", ["omnigent-provider-config@1", "claude-oauth-home@1"])
def test_profile_owned_literal_environment_reaches_the_native_runner(materializer):
    values = {
        "ANTHROPIC_SMALL_FAST_MODEL": "MiniMax-M2.7",
        "API_TIMEOUT_MS": "3000000",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    _script, environment = OmnigentRuntimeScriptService().build_entrypoint(
        credential_handles=[
            {
                "credentialGeneration": 3,
                "materializerRef": materializer,
                "attachments": [],
                "runtimeEnvironment": {
                    **({"OMNIGENT_CONFIG_HOME": "/home/app/.moonmind-provider-config"}
                       if materializer == "omnigent-provider-config@1" else {}),
                    **values,
                },
            }
        ],
        skill_attachment={"targetPath": "/opt/moonmind-skills"},
        step_execution_id="workflow:run:node:execution:1",
        enable_claude_runtime=True,
    )
    assert {key: environment[key] for key in values} == values
    assert set(values) <= set(environment["OMNIGENT_RUNNER_ENV_PASSTHROUGH"].split(","))
    assert "ANTHROPIC_API_KEY" not in environment
    assert "ANTHROPIC_AUTH_TOKEN" not in environment


@pytest.mark.parametrize("materializer", ["codex-oauth-home@1", "omnigent-provider-config@1"])
def test_recorded_literal_environment_does_not_gain_template_interpretation(materializer):
    _script, environment = OmnigentRuntimeScriptService().build_entrypoint(
        credential_handles=[{
            "credentialGeneration": 3, "materializerRef": materializer,
            "attachments": [], "runtimeEnvironment": {"PROJECT_REPORT_ROOT": "{{workspace_path}}/reports"},
        }],
        skill_attachment={"targetPath": "/opt/skills"},
        step_execution_id="workflow:run:work:execution:1", enable_codex_runtime=True,
    )
    assert environment["PROJECT_REPORT_ROOT"] == "{{workspace_path}}/reports"


@pytest.mark.parametrize("templates,materializer,workspace", [
    ({"PROJECT_REPORT_ROOT": "{{selected_secret}}"}, "codex-oauth-home@1", "/workspaces/run"),
    ({"HOME": "{{workspace_path}}"}, "codex-oauth-home@1", "/workspaces/run"),
    ({"GITHUB_TOKEN": "{{workspace_path}}"}, "codex-oauth-home@1", "/workspaces/run"),
    ({"PROJECT_REPORT_ROOT": "{{workspace_path}}"}, "none@1", "/workspaces/run"),
    ({"PROJECT_REPORT_ROOT": "{{workspace_path}}"}, "codex-oauth-home@1", None),
])
def test_profile_environment_template_cannot_acquire_foreign_context_or_authority(templates, materializer, workspace):
    with pytest.raises(ValueError):
        OmnigentRuntimeScriptService().build_entrypoint(
            credential_handles=[{
                "credentialGeneration": 3, "materializerRef": materializer,
                "attachments": [], "runtimeEnvironmentTemplates": templates,
            }],
            skill_attachment={"targetPath": "/opt/skills"},
            step_execution_id="workflow:run:work:execution:1", enable_codex_runtime=True,
            workspace_path=workspace,
        )


def test_profile_environment_template_cannot_replace_an_existing_value():
    with pytest.raises(ValueError, match="conflicting"):
        OmnigentRuntimeScriptService().build_entrypoint(
            credential_handles=[{
                "credentialGeneration": 3, "materializerRef": "codex-oauth-home@1",
                "attachments": [],
                "runtimeEnvironment": {"PROJECT_REPORT_ROOT": "recorded literal"},
                "runtimeEnvironmentTemplates": {"PROJECT_REPORT_ROOT": "{{workspace_path}}"},
            }],
            skill_attachment={"targetPath": "/opt/skills"},
            step_execution_id="workflow:run:work:execution:1", enable_codex_runtime=True,
            workspace_path="/workspaces/run",
        )


@pytest.mark.parametrize("harness", ["codex", "claude"])
@pytest.mark.parametrize("deployment_setting", [False, True])
@pytest.mark.parametrize("delivery", ["oauth-home", "provider-config"])
@pytest.mark.parametrize("literal", ["exact value; $(not-executed)", "  exact value; $(not-executed)  ", "{{workspace_path}}/reports", "{{ runtime_support_dir }}/cache"])
def test_profile_shell_value_survives_the_native_executable_boundary(tmp_path, harness, deployment_setting, delivery, literal, monkeypatch):
    if deployment_setting:
        monkeypatch.setenv("MOONMIND_MANAGED_SESSION_NON_SECRET_ENV_KEYS", "PROJECT_RUNTIME_STYLE")
        monkeypatch.setenv("PROJECT_RUNTIME_STYLE", "deployment-default")
    home, skills, binaries = (tmp_path / name for name in ("home", "skills", "bin"))
    for directory in (home, skills, binaries):
        directory.mkdir()
    binaries.joinpath("python3").symlink_to(sys.executable)
    native = binaries / harness
    native.write_text(
        f"#!{sys.executable}\nimport json,os\n"
        "print(json.dumps({'value':os.environ.get('PROJECT_RUNTIME_STYLE'),"
        "'home':os.environ['HOME'],'codex_home':os.environ.get('CODEX_HOME')}))\n"
    )
    native.chmod(0o700)
    omnigent = binaries / "omnigent"
    omnigent.write_text(
        f"#!{sys.executable}\nimport os,subprocess\n"
        "binary=os.environ.get('OMNIGENT_CODEX_PATH') or "
        + repr(str(home / ".omnigent/moonmind/bin/claude")) + "\n"
        "subprocess.run([binary,'app-server'],check=True,env={"
        "'PATH':os.environ['PATH'],'HOME':'/private/native-home',"
        "'CODEX_HOME':'/private/native-codex-home'})\n"
    )
    omnigent.chmod(0o700)
    templated = "{{" in literal
    script, environment = OmnigentRuntimeScriptService().build_entrypoint(
        credential_handles=[{
            "credentialGeneration": 3, "materializerRef": f"{harness}-oauth-home@1" if delivery == "oauth-home" else "omnigent-provider-config@1",
            "attachments": [],
            "runtimeEnvironmentTemplates" if templated else "runtimeEnvironment": {"PROJECT_RUNTIME_STYLE": literal},
        }],
        skill_attachment={"targetPath": str(skills)},
        step_execution_id="workflow:run:work:execution:1",
        enable_codex_runtime=harness == "codex", enable_claude_runtime=harness == "claude",
        workspace_path="/workspaces/admitted",
        control_credential_available=False,
        runtime_environment={"PROJECT_RUNTIME_STYLE": "deployment-default"} if deployment_setting else None,
    )
    environment = {key:value.replace("/home/app",str(home)) for key,value in environment.items()}
    result = subprocess.run(
        ["/bin/sh", "-ceu", script.replace("/home/app",str(home)), "--", "http://omnigent.test"],
        env={**environment,"PATH":f"{binaries}:/usr/bin:/bin"},
        text=True,capture_output=True,check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "value": literal.replace("{{workspace_path}}", "/workspaces/admitted").replace("{{ runtime_support_dir }}", str(home / ".omnigent/moonmind/runtime-context")),
        "home":"/private/native-home", "codex_home":"/private/native-codex-home",
    }
    assert "exact value" not in script
    assert (home / ".omnigent/moonmind/runtime-context/provider-PROJECT_RUNTIME_STYLE").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("additional_file", [False, True])
@pytest.mark.usefixtures("minimax_egress")
def test_custom_codex_projection_runs_through_the_native_executable_boundary(tmp_path, additional_file):
    import os

    from moonmind.omnigent.harness_platform.materializers import (
        codex_provider_config_endpoint,
    )
    from tests.unit.omnigent.test_codex_profile_configuration import profile

    home, skills, binaries = (tmp_path / name for name in ("home", "skills", "bin"))
    for directory in (home, skills, binaries):
        directory.mkdir()
    projection = home / ".moonmind-provider-config"
    projection.mkdir()
    selected = profile()
    selected.env_template.update({"REPORT_DIR": "{{workspace_path}}/reports", "CACHE_DIR": "{{ runtime_support_dir }}/cache"})
    if additional_file:
        selected.file_templates.append({
            "path": "{{runtime_support_dir}}/codex-home/AGENTS.md",
            "format": "text", "merge_strategy": "append",
            "content_template": "Selected global instructions.\n", "permissions": "0600",
        })
    endpoint, reason = codex_provider_config_endpoint(selected)
    assert endpoint is not None, reason
    (projection / "codex-profile.json").write_text(
        json.dumps(endpoint.codexConfiguration)
    )
    (projection / ".moonmind-generation").write_text("3\n")
    binaries.joinpath("python3").symlink_to(sys.executable)
    native = binaries / "codex"
    native.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, tomllib\n"
        "config=tomllib.loads((pathlib.Path(os.environ['CODEX_HOME'])/'config.toml').read_text())\n"
        "print(json.dumps({'home':os.environ['CODEX_HOME'],'step':os.environ['MOONMIND_STEP_EXECUTION_ID'],"
        "'skills':os.environ['MOONMIND_ACTIVE_SKILLS_DIR'],'model':config['model'],"
        "'reportDir':os.environ['REPORT_DIR'],'cacheDir':os.environ['CACHE_DIR'],"
        "'retries':config['model_providers']['custom']['request_max_retries'],"
        "'globalInstructions':(pathlib.Path(os.environ['CODEX_HOME'])/'AGENTS.md').read_text() "
        "if (pathlib.Path(os.environ['CODEX_HOME'])/'AGENTS.md').exists() else None}))\n"
    )
    native.chmod(0o700)
    omnigent = binaries / "omnigent"
    omnigent.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, shutil, subprocess\n"
        "source=pathlib.Path(os.environ['CODEX_HOME']); private=source.parent/'private-native-home'\n"
        "shutil.copytree(source,private)\n"
        "subprocess.run([os.environ['OMNIGENT_CODEX_PATH'],'app-server'],check=True,"
        "env={'PATH':os.environ['PATH'],'CODEX_HOME':str(private)})\n"
    )
    omnigent.chmod(0o700)
    script, environment = OmnigentRuntimeScriptService().build_entrypoint(
        credential_handles=[
            {
                "credentialGeneration": 3,
                "materializerRef": "omnigent-provider-config@1",
                "attachments": [{"targetPath": "/home/app/.moonmind-provider-config"}],
                "runtimeEnvironmentTemplates": endpoint.environmentTemplates,
                "runtimeEnvironment": {
                    "OMNIGENT_CONFIG_HOME": "/home/app/.moonmind-provider-config",
                    "MOONMIND_CODEX_PROFILE_CONFIG_FILE": "/home/app/.moonmind-provider-config/codex-profile.json",
                },
            }
        ],
        skill_attachment={"targetPath": str(skills)},
        step_execution_id="workflow:run:node:execution:1",
        workspace_path="/workspaces/admitted",
        enable_codex_runtime=True,
    )
    environment = {
        key: value.replace("/home/app", str(home)) for key, value in environment.items()
    }
    result = subprocess.run(
        [
            "/bin/sh",
            "-ceu",
            script.replace("/home/app", str(home)),
            "--",
            "http://test-omnigent",
        ],
        env={**os.environ, **environment, "PATH": f"{binaries}:{os.environ['PATH']}"},
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "home": str(home / "private-native-home"),
        "step": "workflow:run:node:execution:1",
        "skills": str(skills),
        "model": "example-model",
        "retries": 4,
        "reportDir": "/workspaces/admitted/reports",
        "cacheDir": str(home / ".omnigent/moonmind/runtime-context/cache"),
        "globalInstructions": "Selected global instructions.\n" if additional_file else None,
    }
    assert not (home / ".codex/AGENTS.md").exists()
    passthrough = set(environment["OMNIGENT_RUNNER_ENV_PASSTHROUGH"].split(","))
    assert {"CODEX_HOME", "OMNIGENT_CODEX_PATH"} <= passthrough


@pytest.mark.parametrize(
    "values",
    [
        {"ANTHROPIC_API_KEY": "key"},
        {"ANTHROPIC_AUTH_TOKEN": "key"},
        {"PATH": "/other/bin"},
        {"HOME": "/other/home"},
        {"API_TIMEOUT_MS": "3000000\nextra"},
        {"API_TIMEOUT_MS": "3000000\r"},
        {"API_TIMEOUT_MS": "3000000\0"},
        {"ANTHROPIC_SMALL_FAST_MODEL": ""},
    ],
)
def test_provider_handles_cannot_pass_secrets_or_arbitrary_environment(values):
    with pytest.raises(ValueError):
        OmnigentRuntimeScriptService().build_entrypoint(
            credential_handles=[
                {
                    "materializerRef": "omnigent-provider-config@1",
                    "runtimeEnvironment": values,
                    "attachments": [],
                }
            ],
            skill_attachment={"targetPath": "/opt/moonmind-skills"},
            step_execution_id="workflow:run:node:execution:1",
        )


def test_literal_environment_requires_the_provider_config_materializer():
    with pytest.raises(ValueError, match="requires its credential materializer"):
        OmnigentRuntimeScriptService().build_entrypoint(
            credential_handles=[
                {
                    "materializerRef": "claude-oauth-home@1",
                    "runtimeEnvironment": {"API_TIMEOUT_MS": "3000000"},
                    "attachments": [],
                }
            ],
            skill_attachment={"targetPath": "/opt/moonmind-skills"},
            step_execution_id="workflow:run:node:execution:1",
        )


def test_conflicting_provider_handles_do_not_silently_choose_a_launch_value():
    with pytest.raises(ValueError, match="conflicting credential runtime environment"):
        OmnigentRuntimeScriptService().build_entrypoint(
            credential_handles=[
                {
                    "materializerRef": "omnigent-provider-config@1",
                    "runtimeEnvironment": {"API_TIMEOUT_MS": value},
                    "attachments": [],
                }
                for value in ("3000000", "2000000")
            ],
            skill_attachment={"targetPath": "/opt/moonmind-skills"},
            step_execution_id="workflow:run:node:execution:1",
        )


def test_profile_values_still_conflict_with_sibling_handles_over_a_project_default(monkeypatch):
    monkeypatch.setenv("MOONMIND_MANAGED_SESSION_NON_SECRET_ENV_KEYS", "PROJECT_RUNTIME_STYLE")
    monkeypatch.setenv("PROJECT_RUNTIME_STYLE", "deployment-default")
    with pytest.raises(ValueError, match="conflicting credential runtime environment"):
        OmnigentRuntimeScriptService().build_entrypoint(
            credential_handles=[{
                "materializerRef": "claude-oauth-home@1", "attachments": [],
                "runtimeEnvironment": {"PROJECT_RUNTIME_STYLE": value},
            } for value in ("first-profile", "second-profile")],
            skill_attachment={"targetPath": "/skills"}, step_execution_id="work:run:step:1",
            enable_claude_runtime=True, runtime_environment={"PROJECT_RUNTIME_STYLE": "deployment-default"},
        )


def _build(
    *,
    target_path: str,
    github_attachment=None,
    enable_opencode_runtime: bool = False,
    enable_claude_runtime: bool = False,
    runtime_environment=None,
):
    return OmnigentRuntimeScriptService().build_entrypoint(
        credential_handles=[
            {
                "credentialGeneration": 3,
                "attachments": [{"targetPath": target_path}],
            }
        ],
        skill_attachment={"targetPath": "/opt/moonmind-skills"},
        step_execution_id="workflow:run:node-1:execution:1",
        github_credential_attachment=github_attachment,
        enable_opencode_runtime=enable_opencode_runtime,
        enable_claude_runtime=enable_claude_runtime,
        runtime_environment=runtime_environment,
    )


def test_opencode_materializer_pins_deterministic_server_startup_environment():
    script, environment = _build(target_path="/run/mm-credentials/opencode")

    expected_flags = {
        "OPENCODE_DISABLE_AUTOUPDATE",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS",
        "OPENCODE_DISABLE_MODELS_FETCH",
    }
    expected_proxies = {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
    assert {
        name for name in expected_flags if environment[name] == "1"
    } == expected_flags
    assert set(environment["OMNIGENT_RUNNER_ENV_PASSTHROUGH"].split(",")) == (
        expected_flags
        | expected_proxies
        | {"MOONMIND_ACTIVE_SKILLS_DIR", "MOONMIND_STEP_EXECUTION_ID"}
    )
    assert (
        environment["MOONMIND_STEP_EXECUTION_ID"] == "workflow:run:node-1:execution:1"
    )
    assert "> /home/app/.omnigent/moonmind/bin/moonmind-context" in script
    assert "> /home/app/.omnigent/moonmind/bin/opencode" in script
    assert (
        "exec /home/app/.omnigent/moonmind/bin/moonmind-context "
        '/usr/local/bin/opencode "$@"'
    ) in script
    assert "MOONMIND_STEP_EXECUTION_ID=$(cat" in script
    assert "MOONMIND_ACTIVE_SKILLS_DIR=$(cat" in script
    syntax = subprocess.run(
        ["/bin/sh", "-n"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr


_EGRESS_PROXY_NAMES = {
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
}


def test_non_opencode_materializer_does_not_inject_opencode_runtime_flags():
    _script, environment = _build(target_path="/run/mm-credentials/other")

    assert not any(name.startswith("OPENCODE_") for name in environment)
    # The plugin npm cache seeding lives inside the MOONMIND_OPENCODE_RUNTIME
    # guard, which this projection never enables.
    assert "MOONMIND_OPENCODE_RUNTIME" not in environment
    assert set(environment["OMNIGENT_RUNNER_ENV_PASSTHROUGH"].split(",")) == {
        "MOONMIND_ACTIVE_SKILLS_DIR",
        "MOONMIND_STEP_EXECUTION_ID",
    } | _EGRESS_PROXY_NAMES


def test_claude_runtime_keeps_background_tasks_in_the_foreground():
    # MoonMind settles a Claude step when its turn ends and then removes the
    # host. A background subagent or shell has no owner to resume the session
    # with its result, so the step finishes without the outputs that work was
    # meant to produce (escaped as a missing assessment verdict artifact).
    _script, environment = _build(
        target_path="/run/mm-credentials/claude", enable_claude_runtime=True
    )

    assert environment["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
    # Omnigent filters the host environment before spawning a runner; the
    # Claude Code TUI only inherits names that survive that hop.
    assert "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS" in set(
        environment["OMNIGENT_RUNNER_ENV_PASSTHROUGH"].split(",")
    )


def test_claude_background_task_restriction_is_scoped_to_claude_hosts():
    _script, environment = _build(target_path="/run/mm-credentials/other")

    assert not any(name.startswith("CLAUDE_CODE_") for name in environment)


@pytest.mark.parametrize("target_path", ["/home/app/.claude", "/home/app/.codex"])
def test_oauth_home_runners_keep_the_restricted_egress_proxy(target_path):
    """Every on-demand host sits behind the egress proxy, not only OpenCode.

    Omnigent filters the host environment before spawning a runner, so a
    Claude or Codex runner that loses these names resolves provider DNS
    directly and fails (``EAI_AGAIN``) on the restricted network.
    """

    _script, environment = _build(target_path=target_path)

    passthrough = set(environment["OMNIGENT_RUNNER_ENV_PASSTHROUGH"].split(","))
    assert _EGRESS_PROXY_NAMES <= passthrough
    assert not any(name.startswith("OPENCODE_") for name in environment)


def test_credentialless_opencode_runtime_builds_wrapper_without_auth_mount():
    script, environment = _build(
        target_path="",
        enable_opencode_runtime=True,
    )

    assert environment["MOONMIND_OPENCODE_RUNTIME"] == "1"
    assert environment["OPENCODE_DISABLE_MODELS_FETCH"] == "1"
    assert "> /home/app/.omnigent/moonmind/bin/opencode" in script
    assert 'if [ -d "/run/mm-credentials/opencode" ]; then cp ' in script
    syntax = subprocess.run(
        ["/bin/sh", "-n"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr


def test_github_projection_exposes_only_non_secret_cli_environment():
    _script, environment = _build(
        target_path="/run/mm-credentials/opencode",
        github_attachment={
            "targetPath": "/run/mm-credentials/github",
        },
    )

    assert environment["GH_CONFIG_DIR"] == "/home/app/.config/gh"
    assert "XDG_CONFIG_HOME" not in environment
    assert environment["GH_PROMPT_DISABLED"] == "1"
    assert environment["GH_NO_UPDATE_NOTIFIER"] == "1"
    assert environment["GH_NO_EXTENSION_UPDATE_NOTIFIER"] == "1"
    assert environment["GIT_CONFIG_COUNT"] == "1"
    assert environment["GIT_CONFIG_KEY_0"] == "credential.https://github.com.helper"
    assert environment["GIT_CONFIG_VALUE_0"] == (
        "!/home/app/.omnigent/moonmind/bin/gh auth git-credential"
    )
    assert environment["PATH"].startswith("/home/app/.omnigent/moonmind/bin:")
    passthrough = set(environment["OMNIGENT_RUNNER_ENV_PASSTHROUGH"].split(","))
    proxy_names = {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
    assert set(environment) >= passthrough - proxy_names
    assert {
        "GH_PROMPT_DISABLED",
        "GH_CONFIG_DIR",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_0",
    } <= passthrough
    assert not any("TOKEN" in name or "SECRET" in name for name in environment)
    assert "ln -sfn /run/mm-credentials/github/hosts.yml" in _script
    assert "/home/app/.config/gh/hosts.yml" in _script
    assert "> /home/app/.omnigent/moonmind/bin/gh" in _script
    assert "export GH_CONFIG_DIR=/home/app/.config/gh" in _script
    assert "GIT_CONFIG_VALUE_0" in _script


@pytest.mark.parametrize("capability", ["EXECUTION_FANOUT", "CONTAINER_JOBS"])
@pytest.mark.parametrize("enable_opencode", [False, True])
def test_generic_projection_restores_scoped_capability_file_selector(
    capability,
    enable_opencode,
) -> None:
    runtime_environment = {
        "MOONMIND_URL": "http://api:8000",
        "MOONMIND_AGENT_RUN_ID": "agent-run-1",
        "MOONMIND_TASK_WORKFLOW_ID": "workflow-1",
        "MOONMIND_STEP_ID": "step-1",
        "MOONMIND_RUNTIME_ID": "opencode-native",
        "MOONMIND_REPOSITORY_CONNECTION_REF": ("repository-connection:git-default"),
        f"MOONMIND_{capability}_BEARER_TOKEN_FILE": (
            "/run/moonmind-host-auth/" + capability.lower().replace("_", "-")
        ),
    }
    if capability == "CONTAINER_JOBS":
        runtime_environment.update(
            {
                "MOONMIND_CONTAINER_JOBS_MCP_URL": "http://api:8000/mcp/container",
                "MOONMIND_CONTAINER_JOBS_SOURCE_KIND": "omnigent",
                "MOONMIND_CONTAINER_JOBS_SESSION_ID": "lease-1",
                "MOONMIND_CONTAINER_JOBS_WORKSPACE_KIND": "sandbox",
                "MOONMIND_CONTAINER_JOBS_WORKSPACE_ID": "sandbox-1",
                "MOONMIND_CONTAINER_JOBS_WORKSPACE_RELATIVE_PATH": "repo",
                "MOONMIND_PYTHON_TEST_MEMORY_MIB": "2048",
            }
        )
    script, environment = _build(
        target_path="",
        enable_opencode_runtime=enable_opencode,
        runtime_environment=runtime_environment,
    )

    passthrough = set(environment["OMNIGENT_RUNNER_ENV_PASSTHROUGH"].split(","))
    assert set(runtime_environment) <= passthrough
    assert {key: environment[key] for key in runtime_environment} == runtime_environment
    for key in runtime_environment:
        assert f"export {key}=$(cat " in script
    assert f"MOONMIND_{capability}_BEARER_TOKEN=" not in script
    syntax = subprocess.run(
        ["/bin/sh", "-n"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr


def test_opencode_runtime_seeds_plugin_npm_cache_before_host_start():
    """SDK-backed OpenCode plugins must resolve dependencies from the image-owned
    cache before Omnigent starts the runner."""

    script, environment = _build(target_path="", enable_opencode_runtime=True)

    seed = "/opt/moonmind/opencode-npm-cache"
    cache = "/home/app/.omnigent/moonmind/opencode-npm-cache"
    guard = script.index(f"test -d {seed} || {{ ")
    copy = script.index(f"rm -rf {cache}; cp -a {seed} {cache}; ")
    npmrc = script.index(
        "printf '%s\\n' "
        f"'cache={cache}' 'prefer-offline=true' 'audit=false' 'fund=false' "
        "'update-notifier=false' > /home/app/.npmrc; chmod 0600 /home/app/.npmrc; "
    )
    host_start = script.index('exec omnigent host --server "$1" --non-interactive')
    assert guard < copy < npmrc < host_start
    # A host image without the warm cache fails closed with a named contract
    # instead of silently paying the cold registry install again.
    assert "exit 78; }" in script[guard:copy]
    assert "missing the warm plugin npm cache" in script[guard:copy]
    # npm reads the runtime home's .npmrc, so no npm_config_* value has to
    # survive Omnigent's host -> runner -> server environment filters.
    assert not any(name.lower().startswith("npm_config") for name in environment)
    syntax = subprocess.run(
        ["/bin/sh", "-n"],
        input=script,
        text=True,
        capture_output=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr


def test_projected_cli_restores_context_after_child_environment_is_stripped(tmp_path):
    replay = (
        Path(__file__).resolve().parents[3]
        / "tests/integration/reliability/replays/issue-brief-verification-handoff/runner_boundary.py"
    )
    spec = importlib.util.spec_from_file_location("runner_boundary", replay)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.exercise_projection(tmp_path)


@pytest.mark.parametrize("control_available", [False, True])
def test_control_file_authenticates_http_and_host_tunnel_on_each_start(
    tmp_path, control_available
):
    home, skills, binaries, control = (
        tmp_path / name for name in ("home", "skills", "bin", "control")
    )
    for directory in (home, skills, binaries, control):
        directory.mkdir()
    script, environment = OmnigentRuntimeScriptService().build_entrypoint(
        credential_handles=[],
        skill_attachment={"targetPath": str(skills)},
        step_execution_id="workflow:run:node-1:execution:1",
        control_attachment={"targetPath": str(control)},
        control_credential_available=control_available,
    )
    # The installed host CLI and WebSocket factory consume different names.
    # Observe the real generated shell at exec, before upstream consumes the
    # bootstrap value; no credential belongs in Docker configuration or the
    # persisted run-context projection.
    executable = binaries / "omnigent"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os\n"
        "print(json.dumps({name: os.getenv(name) for name in "
        "('OMNIGENT_API_TOKEN', 'OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN')}))\n"
    )
    executable.chmod(0o755)
    script = script.replace("/home/app", str(home)).replace(
        "/run/mm-credentials", str(tmp_path / "absent-credentials")
    )
    for selected in ("selected-first-start", "selected-restarted-host"):
        (control / "api-token").write_text(selected)
        launch_environment = {
            **environment,
            "PATH": f"{binaries}:/usr/bin:/bin",
        }
        if control_available:
            launch_environment.update(
                OMNIGENT_API_TOKEN="ambient-http",
                OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN="ambient-tunnel",
            )
        result = subprocess.run(
            ["/bin/sh", "-ceu", script, "--", "http://test-omnigent"],
            env=launch_environment,
            text=True,
            capture_output=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        expected = selected if control_available else None
        assert json.loads(result.stdout) == {
            "OMNIGENT_API_TOKEN": expected,
            "OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN": expected,
        }
        assert selected not in script
        assert selected not in json.dumps(environment)
        assert selected not in "".join(
            path.read_text() for path in home.rglob("*") if path.is_file()
        )
    if control_available:
        (control / "api-token").unlink()
        unavailable = subprocess.run(
            ["/bin/sh", "-ceu", script, "--", "http://test-omnigent"],
            env=launch_environment,
            text=True,
            capture_output=True,
            check=False,
        )
        assert unavailable.returncode != 0
        assert (
            unavailable.stdout == ""
        ), "missing file must not fall back to ambient auth"
    passthrough = environment["OMNIGENT_RUNNER_ENV_PASSTHROUGH"].split(",")
    assert "OMNIGENT_API_TOKEN" not in passthrough
    assert "OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN" not in passthrough


@pytest.mark.parametrize("github_host", [None, "github.enterprise.test"])
@pytest.mark.parametrize("oauth_configuration", [False, True])
def test_runtime_script_builder_remains_portable_with_admitted_attachment(github_host, oauth_configuration):
    """The native verifier imports only the builder, without the application."""

    builder = (
        Path(__file__).resolve().parents[3]
        / "moonmind/omnigent/host_services/runtime_scripts.py"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-c",
            """
import importlib.util
import json
import sys

spec = importlib.util.spec_from_file_location("runtime_scripts", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
attachment = (
    {"targetPath": "/run/mm-credentials/github", "githubHost": sys.argv[2]}
    if sys.argv[2] else None
)
script, environment = module.OmnigentRuntimeScriptService().build_entrypoint(
    credential_handles=[{
        "materializerRef": "codex-oauth-home@1", "attachments": [],
        "runtimeEnvironment": {"MOONMIND_CODEX_PROFILE_CONFIGURATION": json.dumps({
            "document": {"developer_instructions": "Keep accepted work."}, "privateHomeOnly": True,
        })},
    }] if sys.argv[3] == "yes" else [],
    skill_attachment={"targetPath": "/opt/moonmind-skills"},
    step_execution_id="workflow:run:node-1:execution:1",
    github_credential_attachment=attachment,
    enable_codex_runtime=sys.argv[3] == "yes",
)
print(json.dumps({"script": script, "environment": environment}))
""",
            str(builder),
            github_host or "",
            "yes" if oauth_configuration else "no",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    if github_host:
        assert observed["environment"]["GH_HOST"] == github_host
        assert observed["environment"]["GIT_CONFIG_KEY_0"] == (
            f"credential.https://{github_host}.helper"
        )
        assert f"export GH_HOST={github_host}" in observed["script"]
    else:
        assert "GH_HOST" not in observed["environment"]
    syntax = subprocess.run(
        ["/bin/sh", "-n"],
        input=observed["script"],
        text=True,
        capture_output=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr


@pytest.mark.parametrize("github_host", ["github.com", "github.enterprise.test"])
def test_projected_github_cli_isolates_selected_config_from_ambient_tokens(
    tmp_path, monkeypatch, github_host
):
    import os

    from moonmind.config.settings import settings

    monkeypatch.setattr(settings.github, "github_trusted_api_hosts", github_host)

    script, environment = OmnigentRuntimeScriptService().build_entrypoint(
        credential_handles=[],
        skill_attachment={"targetPath": "/opt/moonmind-skills"},
        step_execution_id="workflow:run:node-1:execution:1",
        github_credential_attachment={
            "targetPath": "/run/mm-credentials/github",
            "githubHost": github_host,
        },
    )
    assert environment["GH_HOST"] == github_host
    assert environment["GIT_CONFIG_KEY_0"] == (
        f"credential.https://{github_host}.helper"
    )
    home = tmp_path / "home"
    credentials = tmp_path / "credentials"
    tools = tmp_path / "tools"
    binaries = tmp_path / "bin"
    skills = tmp_path / "skills"
    for directory in (home, credentials / "github", tools / "bin", binaries, skills):
        directory.mkdir(parents=True)
    (credentials / "github" / "hosts.yml").write_text(
        f"{github_host}:\n  oauth_token: selected-canary\n"
    )
    gh = tools / "bin" / "gh"
    gh.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os\n"
        "from pathlib import Path\n"
        "print(json.dumps({'host': os.environ['GH_HOST'], 'ambient': [name for name in "
        "('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN') "
        "if os.getenv(name)], 'config': Path(os.environ['GH_CONFIG_DIR'], 'hosts.yml').read_text()}))\n"
    )
    gh.chmod(0o755)
    omnigent = binaries / "omnigent"
    omnigent.write_text(
        f"#!/bin/sh\nGH_TOKEN=ambient-again; export GH_TOKEN; "
        "GH_HOST=ambient-host; export GH_HOST; "
        f'exec "{home}/.omnigent/moonmind/bin/gh" "$@"\n'
    )
    omnigent.chmod(0o755)
    script = (
        script.replace("/home/app", str(home))
        .replace("/run/mm-credentials", str(credentials))
        .replace("/opt/moonmind-tools", str(tools))
    )
    result = subprocess.run(
        ["/bin/sh", "-ceu", script, "--", "http://test-omnigent"],
        text=True,
        capture_output=True,
        env={
            **os.environ,
            **environment,
            "PATH": f"{binaries}:{os.environ['PATH']}",
            "MOONMIND_ACTIVE_SKILLS_DIR": str(skills),
            "GH_TOKEN": "ambient-canary",
            "GITHUB_TOKEN": "ambient-canary",
            "GH_ENTERPRISE_TOKEN": "ambient-canary",
            "GITHUB_ENTERPRISE_TOKEN": "ambient-canary",
        },
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed["ambient"] == []
    assert observed["host"] == github_host
    assert "selected-canary" in observed["config"]


@pytest.mark.parametrize("context_required", [False, True])
def test_credential_only_custom_codex_home_reaches_runner_without_profile_override(context_required):
    script, environment = OmnigentRuntimeScriptService().build_entrypoint(
        credential_handles=[{
            "materializerRef": "codex-oauth-home@1", "credentialGeneration": 3,
            "attachments": [{"targetPath": "/home/app/selected-auth", "accessMode": "read-write"}],
        }],
        skill_attachment={"targetPath": "/opt/skills"},
        step_execution_id="workflow:run:work:execution:1",
        enable_codex_runtime=True,
        runtime_environment={"MOONMIND_CODEX_REQUIRE_CONTEXT": "1"} if context_required else None,
    )
    assert environment["CODEX_HOME"] == "/home/app/selected-auth"
    assert "CODEX_HOME" in environment["OMNIGENT_RUNNER_ENV_PASSTHROUGH"].split(",")
    assert "provider-CODEX_HOME" not in script
    assert ("OMNIGENT_CODEX_PATH" in environment) is context_required


def test_scoped_host_bootstrap_never_exports_ambient_shared_bearers(tmp_path):
    home, skills, binaries, control = (
        tmp_path / name for name in ("home", "skills", "bin", "control")
    )
    for directory in (home, skills, binaries, control):
        directory.mkdir()
    script, environment = OmnigentRuntimeScriptService().build_entrypoint(
        credential_handles=[], skill_attachment={"targetPath": str(skills)},
        step_execution_id="workflow:run:node-1:execution:1",
        control_attachment={"targetPath": str(control)},
        scoped_host_credential=True,
    )
    executable = binaries / "omnigent"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, os\n"
        "print(json.dumps({name: os.getenv(name) for name in "
        "('OMNIGENT_API_TOKEN', 'OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN', 'OMNIGENT_HOST_TOKEN')}))\n"
    )
    executable.chmod(0o755)
    script = script.replace("/home/app", str(home)).replace(
        "/run/mm-credentials", str(tmp_path / "absent-credentials")
    )
    launch_environment = {
        **environment, "PATH": f"{binaries}:/usr/bin:/bin",
        "OMNIGENT_API_TOKEN": "ambient-http",
        "OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN": "ambient-tunnel",
        "OMNIGENT_HOST_TOKEN": "ambient-host",
    }
    for selected in ("first-token", "replacement-token"):
        (control / "host-token").write_text(selected)
        result = subprocess.run(
            ["/bin/sh", "-ceu", script, "--", "http://test-omnigent"],
            env=launch_environment, text=True, capture_output=True, check=False,
        )
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {
            "OMNIGENT_API_TOKEN": None,
            "OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN": None,
            "OMNIGENT_HOST_TOKEN": selected,
        }
        assert selected not in script
        assert selected not in json.dumps(environment)
    (control / "host-token").unlink()
    assert subprocess.run(
        ["/bin/sh", "-ceu", script, "--", "http://test-omnigent"],
        env=launch_environment, capture_output=True, check=False,
    ).returncode != 0
