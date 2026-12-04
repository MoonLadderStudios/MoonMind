"""Changed-service Compose apply path owned by the controller (REQ-03, REQ-05).

Semantic default, under bounded timeouts::

    docker compose pull --policy always [<services>]
    docker compose up -d --pull never --no-build [<services>]

All images needed for the requested update are staged before apply, so a
registry loss after staging does not block the apply and a pull failure
leaves existing containers untouched. Installed infrastructure image/config
selections are preserved unless an infrastructure change is intentional: the
controller never injects application-release churn into unchanged services
and keeps required ``init-db`` gating inside Compose.

Full ``down`` and force-recreate are explicit repair operations only, never
automatic escalation. No volume/image pruning. On failure the controller
surfaces the exit status and a redacted log tail.

Pre-apply validation checks target configuration, authorization, persistent
storage, and preservation of access settings. Old API/worker health is
diagnostic input, never admission to repair. Post-apply verification covers
the applicable service, ordinary-dispatch, and operator-access checks;
failed or unavailable mandatory checks stay explicit while the controller
remains usable.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol

from redact import redact_text, tail_text

PULL_TIMEOUT_SECONDS = 600
UP_TIMEOUT_SECONDS = 900
SERVICE_READINESS_POLL_SECONDS = 5
# Storage preparation can move an entire retained installation. Other commands
# keep their existing per-call budgets; the copy gets four hours plus cleanup.
MAX_COMMAND_TIMEOUT_SECONDS = 4 * 60 * 60 + 900
SERVICE_OBSERVATION_FORMAT = (
    '{"Service":{{json .Service}},"State":{{json .State}},'
    '"Health":{{json .Health}},"ExitCode":{{json .ExitCode}},"Labels":{'
    '"com.docker.compose.oneoff":{{json (.Label "com.docker.compose.oneoff")}}}}'
)

PULL_FLAGS = ("pull", "--policy", "always")
UP_FLAGS = (
    "up",
    "-d",
    "--pull",
    "never",
    "--no-build",
)

class CommandError(RuntimeError):
    """A Compose/CLI command failed; carries exit status and output."""

    def __init__(self, command: str, exit_status: int, output: str = "") -> None:
        super().__init__(f"{command} failed (exit {exit_status})")
        self.command = command
        self.exit_status = exit_status
        self.output = output


class StageError(CommandError):
    """Image staging failed; no container was recreated."""


class ApplyError(CommandError):
    """Service apply failed; carries the redacted log tail."""


class SelfReplacementError(RuntimeError):
    """The controller was asked to replace itself; host-owned only."""


class Runner(Protocol):
    def run(self, args: Sequence[str], timeout_seconds: int) -> Mapping[str, Any]:
        """Run a command; return a mapping with at least ``exit``/``output``.

        ``output`` is a bounded, redacted diagnostic. A runner may also
        return ``stdout``: the complete standard output for parsing.
        """


def command_stdout(result: Mapping[str, Any]) -> str:
    """Complete standard output for parsing; never the bounded diagnostic tail."""
    return str(result.get("stdout", result.get("output")) or "")


# Global options whose value is a separate argument. A value is often a host
# path, so it must be skipped, never read as the subcommand.
_DOCKER_VALUE_OPTIONS = frozenset({
    "-c", "--config", "--context", "-H", "--host", "-l", "--log-level",
    "--tlscacert", "--tlscert", "--tlskey",
})
_COMPOSE_VALUE_OPTIONS = frozenset({
    "--ansi", "--env-file", "-f", "--file", "--parallel", "--profile", "--progress",
    "-p", "--project-directory", "--project-name", "--workdir",
})


def _first_word(argv: Sequence[str], start: int, value_options: frozenset[str]) -> int:
    """Index of the first non-option argument at or after ``start``."""
    index = start
    while index < len(argv) and argv[index].startswith("-"):
        index += 2 if argv[index] in value_options else 1
    return index


def assert_safe_command(args: Sequence[str]) -> None:
    """Reject teardown/prune/force-recreate commands outright.

    Verbs count only in subcommand position. Checkout paths, project and
    service names are arguments, so a deployment under ``/home/armin`` or with
    a ``perminit`` service stays updatable.
    """
    argv = [str(part) for part in args]
    if any(part.partition("=")[0] == "--force-recreate" for part in argv):
        raise ValueError("Refusing `--force-recreate`: explicit repair only, never automatic.")
    if not argv:
        return
    compose_at = 1 if os.path.basename(argv[0]) == "docker-compose" else None
    if compose_at is None:
        index = _first_word(argv, 1, _DOCKER_VALUE_OPTIONS)
        command, subcommand = (argv[index:index + 2] + ["", ""])[:2]
        if (
            command == "rmi"
            or "prune" in (command, subcommand)
            or (command in ("image", "volume") and subcommand in ("rm", "remove"))
        ):
            raise ValueError(
                f"Refusing `docker {' '.join(argv[index:index + 2])}`: "
                "destructive cleanup is never automatic."
            )
        if command == "compose":
            compose_at = index + 1
    if compose_at is not None:
        index = _first_word(argv, compose_at, _COMPOSE_VALUE_OPTIONS)
        if argv[index:index + 1] == ["down"]:
            raise ValueError("Refusing `compose down`: explicit repair only, never automatic.")


def compose_base(
    *,
    project: str,
    project_dir: str,
    compose_files: Sequence[str],
    env_file: str | None = None,
    env_files: Sequence[str] | None = None,
) -> tuple[str, ...]:
    base: list[str] = [
        "docker",
        "compose",
        "--project-name",
        project,
        "--project-directory",
        project_dir,
    ]
    # Compose resolves a relative `-f` against the process working directory,
    # and the controller does not run from the checkout.
    for compose_file in compose_files:
        base.extend(["-f", os.path.join(project_dir, compose_file)])
    # Layered env files in order: Compose applies them left to right, so the
    # deployment-owned `.env` stays first and the controller-owned image
    # overlay overrides only the release selection. Passing only the overlay
    # would replace Compose's implicit `.env` loading and render the stack
    # with defaulted credentials, bindings, and infrastructure versions.
    selected = list(env_files) if env_files else ([env_file] if env_file else [])
    for item in selected:
        base.extend(["--env-file", item])
    return tuple(base)


def pull_command(base: Sequence[str], services: Sequence[str]) -> tuple[str, ...]:
    command = (*base, *PULL_FLAGS, *services)
    assert_safe_command(command)
    return command


def up_command(base: Sequence[str], services: Sequence[str]) -> tuple[str, ...]:
    command = (*base, *UP_FLAGS, *services)
    assert_safe_command(command)
    return command


def run_command(
    runner: Runner, args: Sequence[str], *, timeout_seconds: int
) -> Mapping[str, Any]:
    assert_safe_command(args)
    if not 0 < timeout_seconds <= MAX_COMMAND_TIMEOUT_SECONDS:
        raise ValueError(f"Refusing unbounded command timeout: {timeout_seconds!r}")
    return runner.run(tuple(args), timeout_seconds)


def stage_images(
    runner: Runner,
    base: Sequence[str],
    images: Sequence[str],
    *,
    services: Sequence[str] = (),
) -> dict:
    """Pull every image needed for the update before any apply.

    A staging failure raises :class:`StageError` and no ``up`` is attempted,
    so existing containers are left untouched.
    """
    targets = tuple(services) if services else tuple(images)
    try:
        result = run_command(
            runner, pull_command(base, targets), timeout_seconds=PULL_TIMEOUT_SECONDS
        )
    except CommandError as exc:
        raise StageError(
            "pull", exc.exit_status, redact_text(tail_text(exc.output))
        ) from exc
    if int(result.get("exit", 0)) != 0:
        raise StageError(
            "pull",
            int(result.get("exit", 1)),
            redact_text(tail_text(str(result.get("output", "")))),
        )
    return {"staged": list(images)}


def apply_services(
    runner: Runner, base: Sequence[str], services: Sequence[str]
) -> dict:
    """Recreate changed services; surface exit status + redacted log tail."""
    try:
        result = run_command(
            runner, up_command(base, services), timeout_seconds=UP_TIMEOUT_SECONDS
        )
    except CommandError as exc:
        raise ApplyError(
            "up", exc.exit_status, redact_text(tail_text(exc.output))
        ) from exc
    if int(result.get("exit", 0)) != 0:
        raise ApplyError(
            "up",
            int(result.get("exit", 1)),
            redact_text(tail_text(str(result.get("output", "")))),
        )
    return {"recreated": list(services)}


def ensure_journal_storage(runner: Runner, base: Sequence[str], services: Sequence[str]) -> None:
    """Start selected journal storage without replacing an installed substrate."""
    storage = tuple(service for service in ("postgres", "minio") if service in services)
    if not storage:
        return
    result = run_command(runner, (
        *base, "up", "-d", "--no-deps", "--no-recreate", "--pull", "never",
        "--no-build", "--wait", *storage,
    ), timeout_seconds=UP_TIMEOUT_SECONDS)
    if int(result.get("exit", 0)) != 0:
        raise ApplyError("journal-storage", int(result.get("exit", 1)),
                         redact_text(tail_text(str(result.get("output", "")))))


def require_independent_controller(
    runner: Runner,
    base: Sequence[str],
    services: Sequence[str],
    own_service: str,
) -> set[str]:
    """Reject dependency paths that would recreate the update owner.

    Keep application dependencies (notably init-db) under Compose; disabling
    all dependency handling would remove their completion/health gating.
    """
    # Include inactive-profile services in ownership metadata; this does not start them.
    result = run_command(runner, (*base, "--profile", "*", "config", "--format", "json"), timeout_seconds=60)
    if int(result.get("exit", 0)) != 0:
        raise StageError(
            "controller-dependencies", int(result.get("exit", 1)),
            redact_text(str(result.get("output", ""))),
        )
    try:
        definitions = json.loads(command_stdout(result))["services"]
        if not isinstance(definitions, dict):
            raise TypeError("services must be an object")
    except (ValueError, KeyError, TypeError) as exc:
        raise StageError(
            "controller-dependencies", 1, "Cannot inspect effective Compose dependencies"
        ) from exc
    visited = set()
    pending = list(services)
    while pending:
        name = pending.pop()
        if name == own_service:
            raise SelfReplacementError(
                f"Application services must not depend on controller service {own_service!r}; "
                "controller replacement is handled separately."
            )
        if name in visited:
            continue
        visited.add(name)
        definition = definitions.get(name) or {}
        pending.extend(definition.get("depends_on") or ())
        for key in ("network_mode", "ipc", "pid"):
            value = str(definition.get(key) or "")
            if value.startswith("service:"):
                pending.append(value.partition(":")[2])
        for value in definition.get("links") or ():
            pending.append(str(value).partition(":")[0])
        for value in definition.get("volumes_from") or ():
            if not str(value).startswith("container:"):
                pending.append(str(value).partition(":")[0])

    return set(definitions)


def remove_retired_services(
    runner: Runner, *, project: str, configured_services: set[str], own_service: str
) -> None:
    """Remove retired app containers, never the controller or lifecycle jobs.

    Compose's --remove-orphans can delete a co-owned controller on rollback to
    a release predating that service. Inspect full project membership ourselves,
    and remove only positively identified ordinary Compose service containers.
    No volumes are removed. IDs, not reusable names, bind inspection to removal.
    """
    def checked(args: Sequence[str], timeout: int = 60) -> Mapping[str, Any]:
        try:
            result = run_command(runner, args, timeout_seconds=timeout)
        except CommandError as exc:
            raise ApplyError("orphan-cleanup", exc.exit_status, redact_text(tail_text(exc.output))) from exc
        if int(result.get("exit", 0)) != 0:
            raise ApplyError("orphan-cleanup", int(result.get("exit", 1)),
                             redact_text(tail_text(str(result.get("output", "")))))
        return result

    result = checked(("docker", "ps", "--all", "--no-trunc", "--filter",
                      f"label=com.docker.compose.project={project}", "--format", "{{.ID}}"))
    ids = command_stdout(result).split()
    if any(not re.fullmatch(r"[0-9a-f]{64}", item) for item in ids):
        raise ApplyError("orphan-cleanup", 1, "Cannot inspect project container IDs")
    for container_id in ids:
        result = checked(("docker", "inspect", "--format", "{{json .Config.Labels}}", container_id))
        try:
            labels = json.loads(command_stdout(result))
            if not isinstance(labels, dict):
                raise ValueError("labels must be an object")
        except (ValueError, TypeError) as exc:
            raise ApplyError("orphan-cleanup", 1, "Cannot inspect container ownership") from exc
        service = labels.get("com.docker.compose.service")
        if (
            labels.get("com.docker.compose.project") != project
            or not service
            or service in configured_services
            or service in {own_service, "controller"}
            or str(labels.get("com.docker.compose.oneoff", "")).lower() != "false"
            or not labels.get("com.docker.compose.config-hash")
            or any(key.startswith("moonmind.controller.") for key in labels)
        ):
            continue
        checked(("docker", "stop", "--time", "30", container_id), timeout=60)
        checked(("docker", "rm", container_id))


def apply(
    runner: Runner,
    *,
    project: str,
    project_dir: str,
    compose_files: Sequence[str],
    services: Sequence[str],
    images: Sequence[str],
    env_file: str | None = None,
    env_files: Sequence[str] | None = None,
    own_service: str | None = None,
    before_compose: Callable[[], Any] | None = None,
) -> dict:
    """Stage all images, then apply. Never replaces the controller itself."""
    targets = [s for s in services if s]
    if own_service and own_service in targets:
        raise SelfReplacementError(
            f"Refusing to replace controller service {own_service!r} through "
            "the controller; controller update is host-owned."
        )
    if not targets:
        raise ValueError("Refusing an apply with no selected services.")
    selected_env = list(env_files) if env_files else ([env_file] if env_file else [])
    base = compose_base(
        project=project,
        project_dir=project_dir,
        compose_files=compose_files,
        env_files=selected_env or None,
    )
    if own_service:
        configured_services = require_independent_controller(runner, base, targets, own_service)
    staged = stage_images(runner, base, tuple(images), services=tuple(targets))
    if before_compose is not None:
        before_compose()
    if own_service:
        remove_retired_services(runner, project=project, configured_services=configured_services,
                                own_service=own_service)
    applied = apply_services(runner, base, tuple(targets))
    return {"staged": staged["staged"], "recreated": applied["recreated"]}


def observe_services(
    runner: Runner,
    base: Sequence[str],
    services: Sequence[str],
    *,
    timeout_seconds: int = 60,
) -> dict:
    """Observe which selected services are up after an apply.

    Read-only: runs ``docker compose ps --all`` and reports a selected
    service as up when a service container is ``running`` with a healthy
    or absent healthcheck, or ``exited`` with exit code 0. Docker restarts
    ``always``/``unless-stopped``
    containers instead of leaving them exited, so a clean exit is a
    run-to-completion service (``init-db``) that finished; a non-zero exit
    stays a failure. One-off ``compose run`` containers are not service
    evidence. An unparsable or failed observation raises
    :class:`CommandError` so the caller records an explicit verification
    gap instead of success.
    """
    import json as _json

    targets = [s for s in services if s]
    if not targets:
        raise ValueError("Refusing a service observation with no services.")
    # Verbose Compose JSON includes labels, commands, ports and paths. Even
    # three services can exceed the runner's diagnostic tail and lose the
    # first row. Select the complete readiness inputs before that boundary.
    command = (*base, "ps", "--all", "--format", SERVICE_OBSERVATION_FORMAT, *targets)
    result = run_command(runner, command, timeout_seconds=timeout_seconds)
    if int(result.get("exit", 0)) != 0:
        raise CommandError(
            "ps",
            int(result.get("exit", 1)),
            redact_text(tail_text(str(result.get("output", "")))),
        )
    raw = command_stdout(result).strip()
    records: list = []
    if raw.startswith("["):
        try:
            parsed = _json.loads(raw)
            records = list(parsed) if isinstance(parsed, list) else []
        except ValueError:
            records = []
    else:
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = _json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                records.append(item)
    running: set[str] = set()
    completed: set[str] = set()
    unready: set[str] = set()
    health: dict[str, str] = {}
    for item in records:
        service = str(item.get("Service") or "")
        if service not in targets or _is_one_off(item):
            continue
        state = str(item.get("State") or "").lower()
        if state == "running":
            current_health = str(item.get("Health") or "").lower()
            if current_health not in ("", "healthy"):
                unready.add(service)
                health[service] = current_health
            else:
                running.add(service)
                if service not in unready:
                    health[service] = current_health
        elif state == "exited" and str(item.get("ExitCode")) == "0":
            completed.add(service)
        else:
            unready.add(service)
            health.pop(service, None)
    completed -= running | unready
    observed = {
        name: (name in running or name in completed) and name not in unready
        for name in targets
    }
    return {"services": observed, "completed": sorted(completed), "health": health}


def wait_for_services(
    runner: Runner,
    base: Sequence[str],
    services: Sequence[str],
    *,
    timeout_seconds: float,
) -> dict:
    """Observe startup without replaying apply when Docker reports unhealthy.

    Compose's ``--wait`` exits as soon as a healthcheck turns unhealthy,
    even when the process is still starting. The controller owns this bounded
    wait instead. The caller supplies the *remaining* durable budget on resume.
    At exhaustion return the final states, or raise the final observation
    error; neither unknown nor unhealthy evidence becomes success.
    """
    deadline = time.monotonic() + max(0, timeout_seconds)
    while True:
        remaining = max(0, deadline - time.monotonic())
        try:
            observed = observe_services(
                runner,
                base,
                services,
                timeout_seconds=max(1, min(60, int(remaining))),
            )
        except Exception:
            if time.monotonic() >= deadline:
                raise
        else:
            if all(observed["services"].values()) or time.monotonic() >= deadline:
                return observed
        time.sleep(
            min(SERVICE_READINESS_POLL_SECONDS, max(0, deadline - time.monotonic()))
        )


def _is_one_off(item: Mapping[str, Any]) -> bool:
    """True for a ``compose run`` container (Labels is a string or mapping)."""
    labels = item.get("Labels")
    if isinstance(labels, Mapping):
        value = labels.get("com.docker.compose.oneoff", "")
    else:
        value = ""
        for pair in str(labels or "").split(","):
            key, _, raw = pair.partition("=")
            if key.strip() == "com.docker.compose.oneoff":
                value = raw
    return str(value).strip().lower() == "true"


def pre_apply_checks(
    *,
    config_valid: bool,
    storage_ok: bool,
    access_preserved: bool,
    authorized: bool = True,
    old_service_health: Mapping[str, str] | None = None,
) -> dict:
    """Validate before apply. Old health is diagnostic, never admission."""
    problems = []
    if not config_valid:
        problems.append("target configuration is invalid")
    if not authorized:
        problems.append("request is not authorized for this stack")
    if not storage_ok:
        problems.append("persistent storage is unavailable")
    if not access_preserved:
        problems.append("access settings would not be preserved")
    return {
        "admitted": not problems,
        "problems": problems,
        "oldHealth": {
            "status": "diagnostic",
            "services": dict(old_service_health or {}),
            "note": (
                "Old API/worker health is diagnostic input, not a "
                "prerequisite to repair."
            ),
        },
    }


def post_apply_checks(
    *,
    services_running: Mapping[str, bool],
    dispatch_ok: bool | None,
    operator_access: Mapping[str, str] | None = None,
    completed_services: Sequence[str] = (),
    service_health: Mapping[str, str] | None = None,
) -> dict:
    """Verify after apply. Failed/unavailable mandatory checks stay explicit."""
    checks = []
    completed = set(completed_services)
    for service, running in services_running.items():
        health = (service_health or {}).get(service, "")
        if not running and health:
            detail = f"health check {health} after apply"
        elif not running:
            detail = "not running (or exited non-zero) after apply"
        elif service in completed:
            detail = "completed (exit 0)"
        else:
            detail = "running"
        checks.append(
            {
                "name": f"service:{service}",
                "status": "passed" if running else "failed",
                "detail": detail,
            }
        )
    if dispatch_ok is None:
        checks.append(
            {"name": "dispatch", "status": "unavailable", "detail": "not observable"}
        )
    else:
        checks.append(
            {
                "name": "dispatch",
                "status": "passed" if dispatch_ok else "failed",
                "detail": "ordinary dispatch works" if dispatch_ok else "dispatch failed",
            }
        )
    for url, outcome in (operator_access or {}).items():
        checks.append(
            {
                "name": f"operator-access:{url}",
                "status": "passed" if outcome == "ok" else "failed",
                "detail": outcome,
            }
        )
    failed = [c for c in checks if c["status"] != "passed"]
    return {
        "checks": checks,
        "complete": not failed,
        # The controller stays usable even when mandatory checks fail; the
        # gaps remain explicit instead of becoming silent success.
        "controllerUsable": True,
    }


def subprocess_runner() -> Runner:
    """Production runner backed by bounded subprocess execution."""

    class _SubprocessRunner:
        def run(self, args: Sequence[str], timeout_seconds: int) -> Mapping[str, Any]:
            assert_safe_command(args)
            try:
                completed = subprocess.run(
                    list(args),
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                )
            except subprocess.TimeoutExpired as exc:
                raise CommandError(
                    str(args[2]) if len(args) > 2 else str(args),
                    124,
                    redact_text(tail_text(
                        f"{tail_text(exc.stdout)}\n{tail_text(exc.stderr)}"
                    )),
                ) from exc
            output = redact_text(
                tail_text(f"{completed.stdout or ''}\n{completed.stderr or ''}".strip())
            )
            if completed.returncode != 0:
                name = str(args[2]) if len(args) > 2 else str(args[0])
                raise CommandError(name, completed.returncode, output)
            # Structured observations (inspect/ps rows) grow with the project;
            # parsing the diagnostic tail would lose the leading rows.
            return {"exit": 0, "output": output, "stdout": completed.stdout or ""}

    return _SubprocessRunner()


__all__ = [
    "ApplyError",
    "CommandError",
    "MAX_COMMAND_TIMEOUT_SECONDS",
    "PULL_FLAGS",
    "PULL_TIMEOUT_SECONDS",
    "UP_FLAGS",
    "UP_TIMEOUT_SECONDS",
    "Runner",
    "SelfReplacementError",
    "StageError",
    "apply",
    "apply_services",
    "assert_safe_command",
    "compose_base",
    "observe_services",
    "post_apply_checks",
    "pre_apply_checks",
    "pull_command",
    "run_command",
    "stage_images",
    "subprocess_runner",
    "up_command",
]
