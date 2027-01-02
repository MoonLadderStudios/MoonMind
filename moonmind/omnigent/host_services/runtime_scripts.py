"""Generic host entrypoint construction."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any


def validate_provider_literal_launch_environment(values: dict[str, str]) -> dict[str, str]:
    # Keep the base entrypoint builder importable without application packages.
    from moonmind.provider_profiles.template_renderer import (
        validate_provider_literal_launch_environment as validate,
    )

    return validate(values)


OAUTH_CONFIGURATION_ENV = "MOONMIND_CODEX_PROFILE_CONFIGURATION"

_RUNTIME_BIN_DIR = "/home/app/.omnigent/moonmind/bin"
_RUNTIME_CONTEXT_DIR = "/home/app/.omnigent/moonmind/runtime-context"

# Plugin dependency installs resolve from an image-owned npm cache. OpenCode 2
# uses @opencode/plugin and directory plugins; built-in Omnigent policy plugins
# need no SDK import. Keep the cache for SDK-backed plugins and verify one in
# the release smoke. Seeding it before host start preserves offline startup
# without forwarding npm_config_* through the host/runner/server boundary.
_OPENCODE_PLUGIN_NPM_CACHE_SEED = "/opt/moonmind/opencode-npm-cache"
_OPENCODE_PLUGIN_NPM_CACHE = "/home/app/.omnigent/moonmind/opencode-npm-cache"
_OPENCODE_NPMRC = "/home/app/.npmrc"
_OPENCODE_NPMRC_LINES = (
    f"cache={_OPENCODE_PLUGIN_NPM_CACHE}",
    "prefer-offline=true",
    "audit=false",
    "fund=false",
    "update-notifier=false",
)
_OPENCODE_MISSING_CACHE_MESSAGE = (
    "opencode host image is missing the warm plugin npm cache at "
    + _OPENCODE_PLUGIN_NPM_CACHE_SEED
)

_OPENCODE_RUNTIME_ENV = {
    # MoonMind qualifies the exact pinned image + credential + model before
    # launch. Re-fetching mutable catalog data inside every session duplicates
    # that authority and can block ``opencode serve`` before its loopback API is
    # ready. The compiled catalog remains available to the pinned binary.
    "OPENCODE_DISABLE_MODELS_FETCH": "1",
    # Omnigent supplies its policy bridge as an explicit configured plugin.
    # OpenCode's unrelated built-in auth plugins are not part of this host
    # class and add another unbounded initialization surface.
    "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
    # The host image is digest-pinned; an in-session updater must not mutate or
    # delay that runtime after its deployment qualification has passed.
    "OPENCODE_DISABLE_AUTOUPDATE": "1",
}

_CLAUDE_RUNTIME_ENV = {
    # MoonMind settles a step when the Claude turn ends and then removes the
    # host, so no owner resumes the session when a background subagent or
    # shell finishes. Keep that work in the foreground, matching the direct
    # print-mode launcher's launch-mode restriction.
    "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
}

# Every on-demand host receives these values from the sandbox egress boundary.
# Omnigent deliberately filters the host environment before spawning a runner,
# so their *names* must survive the host -> runner hop for every harness; a
# runner without them resolves provider DNS directly on the restricted network.
# Native harness children (the OpenCode server, the Claude Code TUI) then
# inherit the values from the runner.
_EGRESS_PROXY_ENV_NAMES = frozenset(
    {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)
_GITHUB_RUNTIME_ENV = {
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
    "GIT_CONFIG_VALUE_0": f"!{_RUNTIME_BIN_DIR}/gh auth git-credential",
    "GH_CONFIG_DIR": "/home/app/.config/gh",
    "GH_HOST": "github.com",
    "GH_PROMPT_DISABLED": "1",
    "GH_NO_UPDATE_NOTIFIER": "1",
    "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1",
}
_GITHUB_TOKEN_ENV_UNSET = (
    "unset GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN"
)
_MOONMIND_RUNTIME_ENV_FILES = {
    "MOONMIND_CODEX_REQUIRE_CONTEXT": "codex-require-context",
    "MOONMIND_URL": "moonmind-url",
    "MOONMIND_AGENT_RUN_ID": "agent-run-id",
    "MOONMIND_TASK_WORKFLOW_ID": "task-workflow-id",
    "MOONMIND_STEP_ID": "step-id",
    "MOONMIND_RUNTIME_ID": "runtime-id",
    "MOONMIND_REPOSITORY_CONNECTION_REF": "repository-connection-ref",
    "MOONMIND_EXECUTION_FANOUT_BEARER_TOKEN_FILE": "execution-fanout-file",
    "MOONMIND_CONTAINER_JOBS_BEARER_TOKEN_FILE": "container-jobs-file",
    "MOONMIND_MCP_TOOLS_BEARER_TOKEN_FILE": "mcp-tools-file",
    "MOONMIND_REVIEW_TOOLS_BEARER_TOKEN_FILE": "review-tools-file",
    "MOONMIND_CONTAINER_JOBS_MCP_URL": "container-jobs-mcp-url",
    "MOONMIND_CONTAINER_JOBS_SOURCE_KIND": "container-jobs-source-kind",
    "MOONMIND_CONTAINER_JOBS_SESSION_ID": "container-jobs-session-id",
    "MOONMIND_CONTAINER_JOBS_WORKSPACE_KIND": "container-jobs-workspace-kind",
    "MOONMIND_CONTAINER_JOBS_WORKSPACE_ID": "container-jobs-workspace-id",
    "MOONMIND_CONTAINER_JOBS_WORKSPACE_RELATIVE_PATH": "container-jobs-workspace-relative-path",
    "MOONMIND_PYTHON_TEST_MEMORY_MIB": "python-test-memory-mib",
}


class OmnigentRuntimeScriptService:
    def build_entrypoint(
        self,
        *,
        credential_handles: list[dict[str, Any]],
        skill_attachment: dict[str, Any],
        step_execution_id: str,
        tool_attachments: tuple[dict[str, Any], ...] = (),
        github_credential_attachment: dict[str, Any] | None = None,
        control_attachment: dict[str, Any] | None = None,
        control_credential_available: bool = True,
        scoped_host_credential: bool = False,
        enable_opencode_runtime: bool = False,
        enable_claude_runtime: bool = False,
        enable_codex_runtime: bool = False,
        runtime_environment: dict[str, str] | None = None,
        workspace_path: str | None = None,
    ) -> tuple[str, dict[str, str]]:
        generation_checks: list[str] = []
        for handle in credential_handles:
            for attachment in handle.get("attachments", []):
                if attachment.get("contentDigest") is not None:
                    # Read-only preference files are fenced by their sibling
                    # projection-root marker, not a marker beneath the file.
                    continue
                target = str(attachment.get("targetPath") or "")
                generation = int(handle["credentialGeneration"])
                if target:
                    generation_checks.append(
                        f"{target}/.moonmind-generation:{generation}"
                    )
        environment = {
            "MOONMIND_CREDENTIAL_GENERATION_CHECKS": ",".join(generation_checks),
            "MOONMIND_ACTIVE_SKILLS_DIR": str(skill_attachment["targetPath"]),
            "MOONMIND_STEP_EXECUTION_ID": step_execution_id,
        }
        supplied_runtime_environment = dict(runtime_environment or {})
        require_codex_context = (
            supplied_runtime_environment.get("MOONMIND_CODEX_REQUIRE_CONTEXT") == "1"
        )
        if (
            "MOONMIND_CODEX_REQUIRE_CONTEXT" in supplied_runtime_environment
            and not require_codex_context
        ):
            raise ValueError("invalid native context requirement")
        project_environment = {}
        if set(supplied_runtime_environment) - set(_MOONMIND_RUNTIME_ENV_FILES):
            # Keep the existing standalone verifier's stdlib-only builder path.
            from moonmind.omnigent.host_services.project_environment import (
                approved_project_environment,
            )

            project_environment = approved_project_environment(
                supplied_runtime_environment, reserved=set(_MOONMIND_RUNTIME_ENV_FILES)
            )
        runtime_env_files = {
            **_MOONMIND_RUNTIME_ENV_FILES,
            **{key: f"project-{key}" for key in project_environment},
        }
        for key, value in supplied_runtime_environment.items():
            normalized = str(value or "").strip()
            if not normalized or any(
                character in normalized for character in ("\0", "\r", "\n")
            ):
                raise ValueError(f"invalid MoonMind runtime environment {key}")
            environment[key] = normalized
        staging_dir = "/run/mm-credentials/opencode"
        opencode_data = "/home/app/.local/share/opencode"
        has_opencode_materializer = any(
            str(attachment.get("targetPath") or "").rstrip("/") == staging_dir
            for handle in credential_handles
            for attachment in handle.get("attachments", [])
        )
        opencode_runtime = enable_opencode_runtime or has_opencode_materializer
        tool_bins = [
            str(item["targetPath"]).rstrip("/") + "/bin"
            for item in tool_attachments
            if item.get("targetPath")
        ]
        tool_bins.insert(0, _RUNTIME_BIN_DIR)
        # Always include the Omnigent venv so `docker exec` probes (attestation,
        # version checks) resolve the omnigent binary without a full PATH.
        environment["PATH"] = ":".join(
            [*tool_bins, "/opt/venv/bin", "/usr/local/bin", "/usr/bin", "/bin"]
        )
        allowed_runtime_environment = {
            "OMNIGENT_CONFIG_HOME",
            "MOONMIND_CLAUDE_PROFILE_CONFIG_FILE",
            "MOONMIND_CODEX_PROFILE_CONFIG_FILE",
        }
        claude_configuration = False
        codex_configuration = False
        oauth_configuration = None
        private_environment_keys: set[str] = set()
        provider_environment: dict[str, str] = {}
        for handle in credential_handles:
            selected_environment = dict(handle.get("runtimeEnvironment") or {})
            templates = handle.get("runtimeEnvironmentTemplates")
            if templates:
                if not (
                    handle.get("materializerRef") == "codex-oauth-home@1" and enable_codex_runtime
                    or handle.get("materializerRef") == "claude-oauth-home@1" and enable_claude_runtime
                    or handle.get("materializerRef") == "omnigent-provider-config@1"
                    and (enable_codex_runtime or enable_claude_runtime)
                ):
                    raise ValueError("Profile environment templates require their native materializer")
                if not workspace_path or not workspace_path.startswith("/"):
                    raise ValueError("Profile environment templates require the admitted workspace path")
                from moonmind.provider_profiles.codex_configuration import render_toml
                from moonmind.provider_profiles.template_renderer import (
                    ProfileTemplateRenderer,
                    validate_environment_template_context,
                )

                templates = validate_environment_template_context(validate_provider_literal_launch_environment(templates))
                if set(templates) & set(selected_environment):
                    raise ValueError("conflicting credential environment template")
                selected_environment.update(ProfileTemplateRenderer(toml_serializer=render_toml).render_environment(
                    templates, {"workspace_path": workspace_path, "runtime_support_dir": _RUNTIME_CONTEXT_DIR},
                ))
            serialized = selected_environment.pop(OAUTH_CONFIGURATION_ENV, None)
            if serialized is not None:
                if handle.get("materializerRef") != "codex-oauth-home@1" or not enable_codex_runtime:
                    raise ValueError("private Codex preferences require their enrolled Codex materializer")
                configuration = json.loads(serialized)
                if not isinstance(configuration, dict) or configuration.get("privateHomeOnly") is not True:
                    raise ValueError("OAuth Codex configuration requires private-HOME delivery")
                private_templates = configuration.get("environmentTemplates") or {}
                if private_templates:
                    from moonmind.provider_profiles.template_renderer import (
                        validate_environment_template_context,
                    )

                    validate_environment_template_context(validate_provider_literal_launch_environment(private_templates))
                    if set(private_templates) & (set(selected_environment) | set(templates or {})):
                        raise ValueError("conflicting private Codex environment template")
                    private_environment_keys.update(private_templates)
                # The materializer freezes this validated nonsecret value.
                # The same portable helper validates it again before writes.
                configuration = json.dumps(configuration)
                if oauth_configuration is not None and oauth_configuration != configuration:
                    raise ValueError("conflicting private Codex configurations")
                oauth_configuration = configuration
                provider_environment[OAUTH_CONFIGURATION_ENV] = configuration
                environment[OAUTH_CONFIGURATION_ENV] = configuration
                codex_configuration = True
            literals = {
                key: value
                for key, value in selected_environment.items()
                if key not in allowed_runtime_environment
            }
            if literals:
                if not (
                    handle.get("materializerRef") == "omnigent-provider-config@1"
                    or (
                        handle.get("materializerRef") == "claude-oauth-home@1"
                        and enable_claude_runtime
                    )
                    or (
                        handle.get("materializerRef") == "codex-oauth-home@1"
                        and enable_codex_runtime
                    )
                ):
                    raise ValueError(
                        "provider launch environment requires its credential materializer"
                    )
                literals = validate_provider_literal_launch_environment(literals)
            for key, value in selected_environment.items():
                if key in literals:
                    existing = environment.get(key)
                    if (
                        key in provider_environment and provider_environment[key] != value
                        or existing is not None and existing != value
                        and key not in project_environment
                    ):
                        raise ValueError(
                            f"conflicting credential runtime environment {key}"
                        )
                    provider_environment[key] = value
                    environment[key] = value
                    continue
                if key not in allowed_runtime_environment or not str(value).startswith(
                    "/"
                ):
                    raise ValueError(
                        f"unsupported credential runtime environment {key}"
                    )
                existing = environment.get(key)
                if existing is not None and existing != value:
                    raise ValueError(
                        f"conflicting credential runtime environment {key}"
                    )
                if key == "MOONMIND_CLAUDE_PROFILE_CONFIG_FILE":
                    if (handle.get("materializerRef") != "omnigent-provider-config@1"
                        or not enable_claude_runtime
                        or value != "/home/app/.moonmind-provider-config/claude-profile.json"):
                        raise ValueError("Claude configuration requires its selected materializer projection")
                    claude_configuration = True
                if key == "MOONMIND_CODEX_PROFILE_CONFIG_FILE":
                    if (
                        handle.get("materializerRef") != "omnigent-provider-config@1"
                        or value
                        != "/home/app/.moonmind-provider-config/codex-profile.json"
                    ):
                        raise ValueError(
                            "Codex configuration requires its selected materializer projection"
                        )
                    codex_configuration = True
                environment[key] = str(value)
        codex_homes = [
            attachment["targetPath"] for handle in credential_handles
            if handle.get("materializerRef") == "codex-oauth-home@1"
            for attachment in handle.get("attachments", [])
            if attachment.get("accessMode") == "read-write"
        ]
        codex_source_home = "/home/app/.codex"
        if set(codex_homes) - {codex_source_home}:
            from moonmind.provider_profiles.volume_mounts import validate_provider_enrollment_mount
            if not enable_codex_runtime or len(codex_homes) != 1:
                raise ValueError("custom enrollment requires one selected Codex home")
            codex_source_home = validate_provider_enrollment_mount(codex_homes[0])
            environment["CODEX_HOME"] = codex_source_home
        # Do not put the source selector into profile_environment: upstream
        # launches app-server with a private CODEX_HOME which the wrapper retains.
        claude_homes = [
            attachment["targetPath"]
            for handle in credential_handles
            if handle.get("materializerRef") == "claude-oauth-home@1"
            for attachment in handle.get("attachments", [])
            if attachment.get("accessMode") == "read-write"
        ]
        custom_homes = set(claude_homes) - {"/home/app/.claude"}
        if custom_homes:
            from moonmind.provider_profiles.volume_mounts import (
                validate_claude_enrollment_mount,
            )

            if not enable_claude_runtime or len(claude_homes) != 1:
                raise ValueError("custom enrollment requires one selected Claude home")
            selected_home = validate_claude_enrollment_mount(next(iter(custom_homes)))
            selectors = dict.fromkeys(
                ("CLAUDE_HOME", "CLAUDE_CONFIG_DIR", "CLAUDE_VOLUME_PATH", "MANAGED_AUTH_VOLUME_PATH"),
                selected_home,
            )
            provider_environment.update(selectors)
            environment.update(selectors)
        process_home, process_configuration = None, None
        if any(
            handle.get("claudeProcessHomeConfiguration") is not None
            for handle in credential_handles
        ):
            # Keep the plain script builder portable without the application
            # package; only selected Claude HOME projections need its adapter.
            from moonmind.provider_profiles.claude_configuration import (
                claude_process_home_from_handles,
            )

            process_home, process_configuration = claude_process_home_from_handles(
                credential_handles
            )
        if process_home and any(
            handle.get("claudeProcessHomeConfiguration") is not None
            and handle.get("materializerRef") == "claude-oauth-home@1"
            for handle in credential_handles
        ):
            # Process HOME never relocates the enrollment-owned credential home.
            enrolled_home = next(iter(custom_homes), "/home/app/.claude")
            provider_environment["CLAUDE_CONFIG_DIR"] = enrolled_home
            environment["CLAUDE_CONFIG_DIR"] = enrolled_home
        if oauth_configuration is not None:
            if private_environment_keys & set(provider_environment):
                raise ValueError("conflicting private Codex runtime environment")
            if "MOONMIND_CODEX_PROFILE_CONFIG_FILE" in environment:
                raise ValueError("private Codex configuration conflicts with a provider configuration")
            environment["MOONMIND_CODEX_PROFILE_CONFIG_FILE"] = (
                f"{_RUNTIME_CONTEXT_DIR}/provider-{OAUTH_CONFIGURATION_ENV}"
            )
        if claude_configuration:
            provider_environment["CLAUDE_CONFIG_DIR"] = f"{_RUNTIME_CONTEXT_DIR}/claude-home"
            environment.update(provider_environment)
        profile_environment = dict(provider_environment)
        codex_wrapper = codex_configuration or require_codex_context or (
            enable_codex_runtime and bool(profile_environment)
        )
        if codex_wrapper:
            provider_environment.update(
                {
                    "CODEX_HOME": codex_source_home,
                    "OMNIGENT_CODEX_PATH": f"{_RUNTIME_BIN_DIR}/codex",
                }
            )
            environment.update(provider_environment)
        runtime_env_files.update(
            {key: f"provider-{key}" for key in profile_environment}
        )
        context_environment = {**supplied_runtime_environment, **profile_environment}
        control_path = (
            f"{control_attachment['targetPath']}/{'host-token' if scoped_host_credential else 'api-token'}"
            if control_attachment is not None and control_credential_available
            else ""
        )
        environment["MOONMIND_OMNIGENT_CONTROL_CREDENTIAL_FILE"] = control_path
        if scoped_host_credential and not control_path:
            raise ValueError("scoped host authentication requires its own credential file")
        authentication_script = (
            "unset OMNIGENT_API_TOKEN OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN "
            "OMNIGENT_HOST_TOKEN OMNIGENT_HOST_RUNNER_TOKEN "
            "OMNIGENT_MACHINE_CLIENT_SECRET OMNIGENT_MACHINE_CLIENT_SECRET_HASH "
            "OMNIGENT_ACCOUNTS_COOKIE_SECRET; "
            'test -r "$MOONMIND_OMNIGENT_CONTROL_CREDENTIAL_FILE"; '
            'OMNIGENT_HOST_TOKEN=$(cat "$MOONMIND_OMNIGENT_CONTROL_CREDENTIAL_FILE"); '
            'test -n "$OMNIGENT_HOST_TOKEN"; export OMNIGENT_HOST_TOKEN; '
            if scoped_host_credential
            else (
                'if [ -n "${MOONMIND_OMNIGENT_CONTROL_CREDENTIAL_FILE:-}" ]; then '
                'test -r "$MOONMIND_OMNIGENT_CONTROL_CREDENTIAL_FILE"; '
                'OMNIGENT_API_TOKEN=$(cat "$MOONMIND_OMNIGENT_CONTROL_CREDENTIAL_FILE"); '
                'OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN="$OMNIGENT_API_TOKEN"; '
                "export OMNIGENT_API_TOKEN OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN; fi; "
            )
        )
        # Stage harness credentials from read-only volumes into the writable
        # tmpfs home. OpenCode needs to create repos/, cache/ etc. inside its
        # data directory, which a read-only credential mount would block.
        runtime_context_dir = _RUNTIME_CONTEXT_DIR
        context_wrapper = f"{_RUNTIME_BIN_DIR}/moonmind-context"
        context_profile = f"{runtime_context_dir}/shell-profile"
        opencode_wrapper = f"{_RUNTIME_BIN_DIR}/opencode"
        if opencode_runtime:
            environment["MOONMIND_OPENCODE_RUNTIME"] = "1"
            environment.update(_OPENCODE_RUNTIME_ENV)
        if enable_claude_runtime:
            environment.update(_CLAUDE_RUNTIME_ENV)
        github_host = "github.com"
        if github_credential_attachment is not None:
            if (
                str(github_credential_attachment.get("targetPath") or "")
                != "/run/mm-credentials/github"
            ):
                raise ValueError("GitHub credential attachment target is unsupported")
            # The credential service admits and canonicalizes this non-secret
            # authority before issuing the attachment. This portable builder
            # only renders that metadata; it does not load application config.
            github_host = str(
                github_credential_attachment.get("githubHost") or "github.com"
            )
            environment.update(
                {
                    **_GITHUB_RUNTIME_ENV,
                    "GH_HOST": github_host,
                    "GIT_CONFIG_KEY_0": f"credential.https://{github_host}.helper",
                }
            )
        passthrough_names = {
            "MOONMIND_ACTIVE_SKILLS_DIR",
            "MOONMIND_STEP_EXECUTION_ID",
            *(_OPENCODE_RUNTIME_ENV if opencode_runtime else {}),
            *(_CLAUDE_RUNTIME_ENV if enable_claude_runtime else {}),
            *_EGRESS_PROXY_ENV_NAMES,
            *(_GITHUB_RUNTIME_ENV if github_credential_attachment is not None else {}),
            *supplied_runtime_environment,
            *provider_environment,
            *({"CODEX_HOME"} if codex_source_home != "/home/app/.codex" else set()),
        }
        if passthrough_names:
            environment["OMNIGENT_RUNNER_ENV_PASSTHROUGH"] = ",".join(
                sorted(passthrough_names)
            )
        runtime_context_writes = "".join(
            f"printf '%s\\n' \"${key}\" > {runtime_context_dir}/{filename}; "
            for key, filename in runtime_env_files.items()
            if key in context_environment
        )
        runtime_context_exports = "".join(
            f"'export {key}=$(cat {runtime_context_dir}/{filename})' "
            for key, filename in runtime_env_files.items()
            if key in context_environment
        )
        # Native harnesses filter their child environment after the runner
        # passthrough. Restore the same run-owned, non-secret projection at
        # both login-shell and executable boundaries. File selectors survive;
        # the protected bearer files themselves never enter this projection.
        context_setup = (
            f"mkdir -p {runtime_context_dir} {_RUNTIME_BIN_DIR}; "
            f"printf '%s\\n' \"$MOONMIND_ACTIVE_SKILLS_DIR\" > {runtime_context_dir}/active-skills-dir; "
            f"printf '%s\\n' \"$MOONMIND_STEP_EXECUTION_ID\" > {runtime_context_dir}/step-execution-id; "
            + runtime_context_writes
            + f"printf '%s\\n' "
            f"'export MOONMIND_ACTIVE_SKILLS_DIR=$(cat {runtime_context_dir}/active-skills-dir)' "
            f"'export MOONMIND_STEP_EXECUTION_ID=$(cat {runtime_context_dir}/step-execution-id)' "
            + runtime_context_exports
            + f"'export PATH={':'.join(tool_bins)}:$PATH' "
            + "'if [ -r /home/app/.config/gh/hosts.yml ]; then' "
            + f"'  {_GITHUB_TOKEN_ENV_UNSET}' "
            "'  export GH_CONFIG_DIR=/home/app/.config/gh' "
            + shlex.quote(f"  export GH_HOST={shlex.quote(github_host)}")
            + " "
            "'  export GH_PROMPT_DISABLED=1' "
            "'  export GH_NO_UPDATE_NOTIFIER=1' "
            "'  export GH_NO_EXTENSION_UPDATE_NOTIFIER=1' "
            "'  export GIT_CONFIG_COUNT=1' "
            + shlex.quote(
                f"  export GIT_CONFIG_KEY_0={shlex.quote(f'credential.https://{github_host}.helper')}"
            )
            + " "
            f"'  export GIT_CONFIG_VALUE_0=\"!{_RUNTIME_BIN_DIR}/gh auth git-credential\"' "
            f"'fi' > {context_profile}; "
            f"find {runtime_context_dir} -maxdepth 1 -type f -exec chmod 0600 {{}} +; "
            f"printf '%s\\n' '. {context_profile}' > /home/app/.bash_profile; "
            "cp /home/app/.bash_profile /home/app/.profile; "
            "chmod 0600 /home/app/.bash_profile /home/app/.profile; "
            f"printf '%s\\n' '#!/bin/sh' '. {context_profile}' "
            f"'exec \"$@\"' > {context_wrapper}; chmod 0700 {context_wrapper}; "
        )
        if any(
            tool.get("path") == "bin/moonmind"
            for attachment in tool_attachments
            for tool in attachment.get("tools", [])
        ):
            context_setup += (
                f"printf '%s\\n' '#!/bin/sh' '. {context_profile}' "
                "'exec /opt/moonmind-tools/bin/moonmind \"$@\"' "
                f"> {_RUNTIME_BIN_DIR}/moonmind; chmod 0700 {_RUNTIME_BIN_DIR}/moonmind; "
            )
        codex_setup = f"rm -f {_RUNTIME_BIN_DIR}/codex {runtime_context_dir}/codex-configuration.py {runtime_context_dir}/template_renderer.py; "
        if codex_wrapper:
            source_path = (
                Path(__file__).resolve().parents[2]
                / "provider_profiles"
                / "codex_configuration.py"
            )
            source = source_path.read_text()
            helper = f"{runtime_context_dir}/codex-configuration.py"
            renderer_source = source_path.with_name("template_renderer.py").read_text()
            renderer = f"{runtime_context_dir}/template_renderer.py"
            codex_setup += (
                f'codex_binary=$(command -v codex); test -n "$codex_binary"; '
                f"printf '%s\\n' {shlex.quote(source)} > {helper}; chmod 0700 {helper}; "
                f"printf '%s\\n' {shlex.quote(renderer_source)} > {renderer}; chmod 0600 {renderer}; "
                f'python3 {helper} prepare "${{MOONMIND_CODEX_PROFILE_CONFIG_FILE:--}}" "$codex_binary" {_RUNTIME_BIN_DIR}/codex {context_wrapper} {shlex.quote(codex_source_home)}; '
            )
        process_home_setup = ""
        if process_home:
            if not enable_claude_runtime or not workspace_path:
                raise ValueError("process HOME requires its admitted Claude workspace")
            source_path = Path(__file__).resolve().parents[2] / "provider_profiles" / "claude_configuration.py"
            helper = f"{runtime_context_dir}/claude_configuration.py"
            renderer = f"{runtime_context_dir}/template_renderer.py"
            initialize = (
                "import json,sys; sys.path.insert(0," + repr(runtime_context_dir) + "); "
                "from claude_configuration import materialize_process_home; "
                "materialize_process_home(json.loads(sys.argv[1]),runtime_support_dir="
                + repr(runtime_context_dir) + ",workspace_path=sys.argv[2])"
            )
            probe = (
                "import dataclasses,sys; from omnigent.spec.parser import _parse_os_env; "
                "from omnigent.inner.loader import _parse_os_env_spec; "
                "from omnigent.inner.os_env import process_home_environment; "
                "p=sys.argv[1]; s=_parse_os_env({'process_home':p,'sandbox':{'type':'none'}}); "
                "assert s.process_home == p; "
                "assert _parse_os_env_spec(dataclasses.asdict(s)).process_home == p; "
                "assert process_home_environment({},p)['HOME'] == p"
            )
            process_home_setup = (
                f"printf '%s\\n' {shlex.quote(source_path.read_text())} > {helper}; chmod 0600 {helper}; "
                f"printf '%s\\n' {shlex.quote(source_path.with_name('template_renderer.py').read_text())} > {renderer}; chmod 0600 {renderer}; "
                f"python3 -c {shlex.quote(initialize)} {shlex.quote(json.dumps(process_configuration))} {shlex.quote(workspace_path)}; "
                f"/opt/venv/bin/python -c {shlex.quote(probe)} {shlex.quote(process_home)}; "
            )
        claude_wrapper = f"{_RUNTIME_BIN_DIR}/claude"
        claude_setup = f"rm -f {claude_wrapper}; "
        if claude_configuration:
            source_path = Path(__file__).resolve().parents[2] / "provider_profiles" / "claude_configuration.py"
            helper = f"{runtime_context_dir}/claude_configuration.py"
            renderer = f"{runtime_context_dir}/template_renderer.py"
            initialize = (
                "import json, sys; sys.path.insert(0, " + repr(runtime_context_dir) + "); "
                "from claude_configuration import materialize_configuration; "
                "print(materialize_configuration(json.load(open(sys.argv[1])), "
                "runtime_support_dir=" + repr(runtime_context_dir) + ", workspace_path=sys.argv[2]))"
            )
            if not workspace_path:
                raise ValueError("Claude configuration requires the admitted workspace path")
            claude_setup += (
                f"printf '%s\\n' {shlex.quote(source_path.read_text())} > {helper}; chmod 0600 {helper}; "
                f"printf '%s\\n' {shlex.quote(source_path.with_name('template_renderer.py').read_text())} > {renderer}; chmod 0600 {renderer}; "
                f'CLAUDE_CONFIG_DIR=$(python3 -c {shlex.quote(initialize)} "$MOONMIND_CLAUDE_PROFILE_CONFIG_FILE" {shlex.quote(workspace_path)}); '
                f"export CLAUDE_CONFIG_DIR; printf '%s\\n' \"$CLAUDE_CONFIG_DIR\" > {runtime_context_dir}/provider-CLAUDE_CONFIG_DIR; "
            )
        if enable_claude_runtime and profile_environment:
            claude_setup += (
                'claude_binary=$(command -v claude); test -n "$claude_binary"; '
                f"printf '%s\\n' '#!/bin/sh' 'exec {context_wrapper} '\"\\\"$claude_binary\\\"\"' \"$@\"' "
                f"> {claude_wrapper}; chmod 0700 {claude_wrapper}; "
            )
        script = (
            "set -eu; "
            "unset OPENAI_API_KEY ANTHROPIC_API_KEY OPENCODE_AUTH_CONTENT "
            "OPENCODE_CONFIG OPENCODE_CONFIG_CONTENT; "
            + _GITHUB_TOKEN_ENV_UNSET
            + "; "
            + "oldifs=$IFS; IFS=,; "
            "for check in ${MOONMIND_CREDENTIAL_GENERATION_CHECKS:-}; do "
            "path=${check%:*}; generation=${check##*:}; "
            'test -r "$path"; test "$(cat "$path")" = "$generation"; done; '
            'IFS=$oldifs; test -d "$MOONMIND_ACTIVE_SKILLS_DIR"; '
            + context_setup
            + codex_setup
            + claude_setup
            + process_home_setup
            + 'if [ "${MOONMIND_OPENCODE_RUNTIME:-0}" = 1 ]; then '
            "mkdir -p "
            + opencode_data
            + " "
            + runtime_context_dir
            + " "
            + _RUNTIME_BIN_DIR
            + "; "
            # Fail closed on an image that predates the warm plugin cache: the
            # alternative is the cold registry install this seam exists to
            # remove, and the captured host log names the missing contract.
            "test -d "
            + _OPENCODE_PLUGIN_NPM_CACHE_SEED
            + " || { printf '%s\\n' '"
            + _OPENCODE_MISSING_CACHE_MESSAGE
            + "' >&2; exit 78; }; "
            "rm -rf "
            + _OPENCODE_PLUGIN_NPM_CACHE
            + "; cp -a "
            + _OPENCODE_PLUGIN_NPM_CACHE_SEED
            + " "
            + _OPENCODE_PLUGIN_NPM_CACHE
            + "; "
            "printf '%s\\n' "
            + " ".join(f"'{line}'" for line in _OPENCODE_NPMRC_LINES)
            + " > "
            + _OPENCODE_NPMRC
            + "; chmod 0600 "
            + _OPENCODE_NPMRC
            + "; "
            "if [ -d "
            '"' + staging_dir + '"'
            " ]; then cp "
            '"' + staging_dir + '/auth.json" ' + opencode_data + "/auth.json; "
            "chown 1000:1000 " + opencode_data + "/auth.json; "
            "chmod 0600 " + opencode_data + "/auth.json; fi; "
            "printf '%s\\n' '#!/bin/sh' "
            "'exec "
            + context_wrapper
            + ' /usr/local/bin/opencode "$@"\' > '
            + opencode_wrapper
            + "; "
            "chmod 0700 " + opencode_wrapper + "; fi; "
            "if [ -d /run/mm-credentials/github ]; then "
            "mkdir -p /home/app/.config/gh; "
            # Read the attempt-owned projection in place rather than copying
            # it once at start: an atomic same-owner rewrite of the mounted
            # hosts.yml is then what the running gh sees (#4011).
            "ln -sfn /run/mm-credentials/github/hosts.yml "
            "/home/app/.config/gh/hosts.yml; "
            # gh migrates an unversioned config on every invocation and reads
            # the account name from api.github.com to do it, so one blocked or
            # throttled provider call fails every gh command in the host --
            # including the --version build probe. Declare the schema version
            # this projection already satisfies; gh then resolves the token
            # and the git credential helper without a provider round trip.
            "printf 'version: \"1\"\\n' > /home/app/.config/gh/config.yml; "
            "chmod 0700 /home/app/.config/gh; "
            "chmod 0600 /home/app/.config/gh/config.yml; "
            "mkdir -p " + _RUNTIME_BIN_DIR + "; "
            "printf '%s\\n' '#!/bin/sh' "
            f"'{_GITHUB_TOKEN_ENV_UNSET}' "
            "'export GH_CONFIG_DIR=/home/app/.config/gh' "
            + shlex.quote(f"export GH_HOST={shlex.quote(github_host)}")
            + " "
            "'exec /opt/moonmind-tools/bin/gh \"$@\"' "
            "> " + _RUNTIME_BIN_DIR + "/gh; "
            "chmod 0700 " + _RUNTIME_BIN_DIR + "/gh; fi; "
            + authentication_script
            + 'exec omnigent host --server "$1" --non-interactive'
        )
        return script, environment


__all__ = ["OmnigentRuntimeScriptService"]
