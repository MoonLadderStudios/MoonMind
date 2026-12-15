"""Retained container probes for behavior Omnigent's API does not serve MoonMind.

Exact-host attestation prefers the supported tunnel endpoint
``GET /v1/hosts/{id}/harnesses/{harness}/model-options``. Four facts it
needs have no supported upstream surface yet, so this module is the one place
that runs upstream helpers inside the admitted host image:

- the OpenCode catalog: the tunnel answers ``opencode-native`` as an
  unsupported harness, so a temporary v2 server supplies sanitized model IDs;
- whether Claude Code serves a canonical ``claude-`` id that no catalog row
  spells exactly: the tunnel returns rows but no served verdict;
- the runner environment: Omnigent exposes no command that executes under the
  environment ``HostConnect`` gives a runner.
- Codex's configured default when it is hidden from the visible catalogue.

Each probe returns one structured result to its caller and fails typed when
the expected helper is absent (``OMNIGENT_HARNESS_BUILD_MISMATCH``), so a
changed upstream layout is reported as the missing behavior it is.

One probe runs in the server container instead: the harness catalog, which
Omnigent refuses to the machine token MoonMind calls it with in login mode.

Removal: delete the matching probe when the host tunnel serves an
``opencode-native`` catalog, returns a served verdict for a requested model,
offers runner-environment execution, or includes the configured Codex default
independently of picker visibility. Delete the server probe when Omnigent
serves ``/v1/harnesses`` to a machine token. The pre-0.13 module locations in
the layout selectors can go once no admitted host runs Omnigent older than
0.13.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from moonmind.omnigent.codex_login import CODEX_CONFIGURATION_READ_PROBE
from moonmind.omnigent.harness_platform.failures import (
    HarnessPlatformError,
    HarnessPlatformFailure,
)
from moonmind.omnigent.host_services.docker_backend import DockerCommandBackend
from moonmind.workflows.temporal.runtime.command_runner import run_runtime_command

# Select the layout before importing: a broken helper or dependency in the
# selected layout must fail attestation, never fall back to another layout.
_OPENCODE_APP_SERVER_IMPORT = (
    "import importlib, importlib.util; "
    "opencode_app_server = importlib.import_module("
    "'omnigent.harnesses.opencode_native.app_server' "
    "if importlib.util.find_spec('omnigent.harnesses') is not None "
    "else 'omnigent.opencode_native_app_server'); "
)
_CLAUDE_NATIVE_IMPORT = (
    "import importlib, importlib.util; "
    "claude_native = importlib.import_module("
    "'omnigent.harnesses.claude_native.main' "
    "if importlib.util.find_spec('omnigent.harnesses') is not None "
    "and importlib.util.find_spec('omnigent.harnesses.claude_native') is not None "
    "else 'omnigent.claude_native'); "
)
# Reserved exit status meaning "the attestation helper itself is unavailable in
# the host image". The wrapper pairs it with the marker line below; only that
# pair is remapped, so a probed command that happens to exit 97 keeps its own
# authoritative contract status.
_PROBE_SUBSTRATE_UNAVAILABLE_EXIT_CODE = 97
_PROBE_SUBSTRATE_UNAVAILABLE_MARKER = "moonmind-attestation-substrate-unavailable"


def runner_env_statement(runner_id: str) -> str:
    """Return Python statements binding ``env`` to the stock runner environment.

    ``HostConnect._handle_launch`` builds this environment immediately before
    it starts a runner, so a probe run under it sees what a session will see.
    """

    return (
        "import os; "
        "from omnigent.host.connect import _build_runner_env; "
        "env = _build_runner_env(os.environ, "
        "server_url=os.environ.get('OMNIGENT_SERVER_URL', ''), "
        f"runner_id={runner_id!r}, binding_token={runner_id!r}, "
        "workspace='/workspaces/run', parent_pid=os.getpid()); "
    )


def substrate_guarded_probe(body: str) -> str:
    """Wrap one line of in-host probe statements so helper drift fails typed.

    A missing module, renamed helper, or changed helper signature exits with
    the reserved status and a marker line naming the exception. The probed
    command's own exit status still propagates unchanged.
    """

    return (
        "import sys\n"
        "try:\n"
        f"    {body}\n"
        "except (ImportError, AttributeError, TypeError) as exc:\n"
        f"    sys.stderr.write({_PROBE_SUBSTRATE_UNAVAILABLE_MARKER!r} + ': ' "
        "+ type(exc).__name__ + ': ' + str(exc) + '\\n')\n"
        f"    raise SystemExit({_PROBE_SUBSTRATE_UNAVAILABLE_EXIT_CODE})\n"
    )


def raise_if_probe_substrate_unavailable(
    code: int, stderr: str, *, boundary: str
) -> None:
    """Translate the reserved probe status into an actionable build mismatch."""

    if code != _PROBE_SUBSTRATE_UNAVAILABLE_EXIT_CODE:
        return
    marker_line = next(
        (
            line
            for line in stderr.splitlines()
            if line.startswith(_PROBE_SUBSTRATE_UNAVAILABLE_MARKER)
        ),
        None,
    )
    if marker_line is None:
        # The reserved status without the wrapper's marker is the probed
        # command's own exit status: authoritative contract evidence, not a
        # substrate fault.
        return
    detail = marker_line[len(_PROBE_SUBSTRATE_UNAVAILABLE_MARKER) :].lstrip(": ")
    detail = detail.strip()[:200]
    message = f"{boundary} attestation helper is unavailable in the exact host image"
    if detail:
        message = f"{message}: {detail}"
    raise HarnessPlatformError(
        message, code=HarnessPlatformFailure.OMNIGENT_HARNESS_BUILD_MISMATCH
    )


def _catalog_unavailable(message: str) -> HarnessPlatformError:
    # A failed read is an unavailable observation, never proof of absence.
    return HarnessPlatformError(
        message,
        code=HarnessPlatformFailure.OMNIGENT_HARNESS_CATALOG_UNAVAILABLE,
        transient=True,
    )


# The function behind ``GET /v1/harnesses``, called in the server's own
# environment so installed plugins and configured agents match its answer.
_SERVER_CATALOG_PROBE = (
    "import json; from omnigent.harness_plugins import harness_catalog; "
    "print(json.dumps({'data': harness_catalog()}))"
)
_SERVER_CATALOG_LIMIT_BYTES = 4 * 1024 * 1024


async def read_server_harness_catalog(
    *,
    container_name: str | None,
    run_command: Callable[..., Awaitable[tuple[int, bytes, bytes]]] = (
        run_runtime_command
    ),
) -> dict[str, Any]:
    """Read the running server's ``GET /v1/harnesses`` rows without a token.

    The result is not redacted; the caller applies the same redaction it
    applies to the HTTP response.
    """

    if not container_name:
        raise _catalog_unavailable(
            "the harness catalog needs exactly one running Omnigent server "
            "container in this deployment; for an external server set "
            "OMNIGENT_API_TOKEN"
        )
    try:
        # Byte-exact stdout: the runner's text redaction could rewrite a row.
        code, stdout, stderr = await run_command(
            [
                "docker",
                "exec",
                container_name,
                "/opt/venv/bin/python",
                "-c",
                _SERVER_CATALOG_PROBE,
            ],
            timeout_seconds=60.0,
            binary_stdout_limit_bytes=_SERVER_CATALOG_LIMIT_BYTES,
        )
    except (OSError, RuntimeError, TimeoutError) as exc:
        raise _catalog_unavailable(
            f"Omnigent server harness catalog read failed: {type(exc).__name__}"
        ) from exc
    if code != 0:
        lines = stderr.decode("utf-8", errors="replace").strip().splitlines()
        detail = lines[-1][:200] if lines else f"exit {code}"
        raise _catalog_unavailable(
            f"Omnigent server harness catalog read failed: {detail}"
        )
    try:
        payload = json.loads(stdout)
    except ValueError as exc:
        raise _catalog_unavailable(
            "Omnigent server harness catalog read returned invalid JSON"
        ) from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise _catalog_unavailable(
            "Omnigent server harness catalog read returned an invalid catalog"
        )
    return payload


async def read_codex_native_default(
    *, backend: DockerCommandBackend, container_name: str, source_home: str = "/home/app/.codex",
) -> str | None:
    """Read a hidden default through the native owner and public CLI protocol.

    This only runs when the host's visible catalogue names no default. It
    sends no turn, does not request token refresh, and emits no config bodies.
    """
    code, stdout, _stderr = await backend.run(
        ["docker", "exec", container_name, "/opt/venv/bin/python", "-c",
         CODEX_CONFIGURATION_READ_PROBE, source_home],
        timeout_seconds=30.0, check=False,
    )
    try:
        result = json.loads(stdout) if code == 0 else {}
    except (ValueError, TypeError):
        result = {}
    if isinstance(result, dict) and result.get("status") == "unsupported":
        raise HarnessPlatformError(
            "Codex native model-default observation is unavailable in the exact host",
            code=HarnessPlatformFailure.OMNIGENT_HARNESS_BUILD_MISMATCH,
        )
    if isinstance(result, dict) and result.get("status") == "ready":
        model = result.get("model")
        if isinstance(model, str) and model.strip() and not any(c in model for c in "\r\n\0"):
            return model
    raise _catalog_unavailable("Codex native model-default observation could not be read")


async def read_opencode_model_options(
    *,
    backend: DockerCommandBackend,
    container_name: str,
    provider_id: str,
    runtime_version: str = "",
) -> dict[str, Any]:
    """Read selected-provider IDs from an isolated OpenCode v2 server.

    This catalog observation is not credential validation. Enrollment owns
    the provider-side authenticated check. Only the selected materialized key
    is imported into the probe; the original host credential file is unchanged.
    """
    version = re.search(r"(?<![0-9])([0-9]+)\.[0-9]+\.[0-9]+\b", runtime_version)
    if version is None or version.group(1) not in {"1", "2"}:
        raise _catalog_unavailable("exact host OpenCode runtime version is unavailable")
    if version.group(1) == "1":
        # Existing admitted immutable v1 images retain their own helper. This
        # path can retire after no retained v1 host/session can be resumed.
        # Never use it as fallback after a v2 API or credential failure.
        probe = substrate_guarded_probe(
            "import json; "
            + _OPENCODE_APP_SERVER_IMPORT
            + "print(json.dumps({'models': "
            "opencode_app_server.list_opencode_cli_model_options()}))"
        )
        code, stdout, stderr = await backend.run(
            ["docker", "exec", container_name, "/opt/venv/bin/python", "-c", probe],
            timeout_seconds=45.0,
            check=False,
        )
        raise_if_probe_substrate_unavailable(
            code, stderr, boundary="OpenCode model catalog"
        )
        if code != 0:
            raise _catalog_unavailable("retained OpenCode v1 catalog probe failed")
        try:
            payload = json.loads(stdout)
        except (TypeError, json.JSONDecodeError) as exc:
            raise _catalog_unavailable(
                "retained OpenCode v1 catalog returned invalid JSON"
            ) from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
            raise _catalog_unavailable(
                "retained OpenCode v1 catalog returned invalid catalog"
            )
        return payload

    from moonmind.omnigent.opencode_runtime_validation import (
        opencode_catalog_probe_argv,
    )

    probe = opencode_catalog_probe_argv(
        provider_id=provider_id,
        credential_target=(
            None if provider_id == "opencode" else "/home/app/.local/share/opencode"
        ),
        verify_credentials=False,
    )
    code, stdout, _stderr = await backend.run(
        ["docker", "exec", container_name, *probe],
        timeout_seconds=110.0,
        check=False,
    )
    if code != 0:
        raise _catalog_unavailable("exact host OpenCode model catalog probe failed")
    try:
        models = json.loads(stdout)
    except (TypeError, json.JSONDecodeError) as exc:
        raise _catalog_unavailable(
            "exact host OpenCode model catalog probe returned invalid JSON"
        ) from exc
    if (
        not isinstance(models, list)
        or not models
        or any(
            not isinstance(model, str) or not model.startswith(provider_id + "/")
            for model in models
        )
    ):
        raise _catalog_unavailable(
            "exact host OpenCode model catalog probe returned an invalid catalog"
        )
    return {"models": models}


async def claude_serves_model(
    *,
    backend: DockerCommandBackend,
    container_name: str,
    rows: list[dict[str, Any]],
    selected_model: str,
) -> bool:
    """Ask the exact host's Claude harness whether it serves ``selected_model``."""

    probe = substrate_guarded_probe(
        "import json, sys; "
        + _CLAUDE_NATIVE_IMPORT
        + "rows = json.loads(sys.argv[1]); "
        "config = claude_native.resolve_native_claude_config(spec=None); "
        "print('served' if claude_native.claude_catalog_serves_model("
        "rows, sys.argv[2], config) else 'unserved')"
    )
    code, stdout, stderr = await backend.run(
        [
            "docker",
            "exec",
            container_name,
            "/opt/venv/bin/python",
            "-c",
            probe,
            json.dumps(rows),
            selected_model,
        ],
        timeout_seconds=45.0,
        check=False,
    )
    raise_if_probe_substrate_unavailable(code, stderr, boundary="Claude model catalog")
    if code != 0:
        raise _catalog_unavailable("exact host Claude model catalog probe failed")
    return stdout.strip() == "served"


async def run_runner_command(
    *,
    backend: DockerCommandBackend,
    container_name: str,
    argv: list[str],
    timeout_seconds: float = 30.0,
) -> tuple[int, str, str]:
    """Execute a probe through the stock host's runner environment builder."""

    runner_probe = substrate_guarded_probe(
        "import subprocess, sys; "
        + runner_env_statement("moonmind-attestation")
        + "result = subprocess.run(sys.argv[1:], env=env, text=True, "
        "capture_output=True); "
        "sys.stdout.write(result.stdout); sys.stderr.write(result.stderr); "
        "raise SystemExit(result.returncode)"
    )
    code, stdout, stderr = await backend.run(
        [
            "docker",
            "exec",
            container_name,
            "/opt/venv/bin/python",
            "-c",
            runner_probe,
            *argv,
        ],
        timeout_seconds=timeout_seconds,
        check=False,
    )
    raise_if_probe_substrate_unavailable(code, stderr, boundary="runner environment")
    return code, stdout, stderr


async def run_opencode_shell_command(
    *,
    backend: DockerCommandBackend,
    container_name: str,
    argv: list[str],
    timeout_seconds: float = 30.0,
) -> tuple[int, str, str]:
    """Execute through the runner, OpenCode filter, and MoonMind context shim."""

    filtered_child_probe = substrate_guarded_probe(
        "import subprocess, sys; from pathlib import Path; "
        + _OPENCODE_APP_SERVER_IMPORT
        + "env = opencode_app_server.filtered_server_env("
        "bridge_dir=Path('/tmp/moonmind-opencode-attestation'), "
        "auth_secret='moonmind-attestation'); "
        "result = subprocess.run("
        "['/home/app/.omnigent/moonmind/bin/moonmind-context', "
        "*sys.argv[1:]], "
        "env=env, text=True, capture_output=True); "
        "sys.stdout.write(result.stdout); sys.stderr.write(result.stderr); "
        "raise SystemExit(result.returncode)"
    )
    opencode_probe = substrate_guarded_probe(
        "import subprocess, sys; "
        + runner_env_statement("moonmind-attestation")
        + f"child = {filtered_child_probe!r}; "
        "result = subprocess.run([sys.executable, '-c', child, *sys.argv[1:]], "
        "env=env, text=True, "
        "capture_output=True); sys.stdout.write(result.stdout); "
        "sys.stderr.write(result.stderr); raise SystemExit(result.returncode)"
    )
    code, stdout, stderr = await backend.run(
        [
            "docker",
            "exec",
            container_name,
            "/opt/venv/bin/python",
            "-c",
            opencode_probe,
            *argv,
        ],
        timeout_seconds=timeout_seconds,
        check=False,
    )
    raise_if_probe_substrate_unavailable(
        code, stderr, boundary="OpenCode shell environment"
    )
    return code, stdout, stderr
