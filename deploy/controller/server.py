"""One small authenticated local endpoint for the controller (REQ-02).

Stdlib-only (WSGI). A single bearer secret owned by the deployment (read
from a deployment-owned file, never from an application service) guards every
route; without it the endpoint answers 401. No agents receive sockets or
unrestricted controller access.

On startup :func:`resume_open_operations` converges only unfinished work
toward the same target under the stack lock: a lost result never repeats a
completed apply. A Compose client child dies with this process, which also
releases the kernel lock; a release one-off can outlive it, so an apply first
observes that its operation's one-offs have exited.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import os
import re
import socketserver
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit
from wsgiref.simple_server import WSGIServer, make_server

import engine
import lock as lock_mod
import mounts
import operator_access as operator_access_mod
import record as record_mod
import resource_activation as resource_activation_mod
from redact import redact_mapping, redact_text

logger = logging.getLogger(__name__)

LEGACY_CONTROL_SERVICE = "temporal-worker-deployment-control"
LEGACY_PROBE_TIMEOUT_SECONDS = 30
# How long a restarted controller lets the previous owner's one-off finish.
ONEOFF_EXIT_WAIT_SECONDS = 180
ONEOFF_EXIT_POLL_SECONDS = 2
# How long restart recovery waits for a stack another owner holds, such as a
# bootstrap restore that keeps it until the controller it started is up.
STACK_LOCK_WAIT_SECONDS = 180
# Readiness has its own durable budget after detached Compose apply. Restart
# recovery derives the remainder from installed.confirmedAt, never a fresh wait.
SERVICE_READINESS_TIMEOUT_SECONDS = 900
OMNIGENT_OPERATION_LABEL = "moonmind.controller.omnigent.operation"
OMNIGENT_RESULT_PREFIX = "MOONMIND_OMNIGENT_RESULT="
OMNIGENT_STEP_TIMEOUT_SECONDS = 900
# Behavior submitters require before trusting an answer. ``request-identity``:
# a completed operation answers only its own identity, so a new request for a
# mutable tag such as ``latest`` applies again instead of returning an earlier
# success. ``unversioned-routing-cutover``: an installation that still routes
# through a Temporal Worker Deployment is moved to ordinary workers once.
# ``controller-handoff``: the controller the requested release ships applies
# it (see :func:`hand_off_to_requested_controller`), so later releases need no
# new requirement here.
CONTROLLER_CAPABILITIES = (
    "active-journal-transition",
    "request-identity",
    "unversioned-routing-cutover",
    "controller-handoff",
    "storage-transfer-budget",
    "journal-consumer-topology",
    "compose-owned-controller",
    "resource-activation",
)
# Full Docker inspection includes mounts, network state, and environment
# secrets. Project only journal ownership; rows are parsed from the runner's
# complete stdout, never its bounded diagnostic tail.
JOURNAL_CONSUMER_LABEL = "moonmind.journal-consumer"
# Remove this fallback once releases creating unlabeled consumers are unsupported.
JOURNAL_CONSUMER_SERVICES = ("temporal-worker-agent-runtime", "temporal-worker-artifacts")
JOURNAL_CONSUMER_INSPECT_FORMAT = (
    '{{$journal := "null"}}{{range $key, $value := .Config.Labels}}'
    '{{if eq $key "moonmind.journal-consumer"}}{{$journal = json $value}}{{end}}{{end}}'
    '{{$fleet := ""}}{{range .Config.Env}}'
    '{{if or (eq . "TEMPORAL_WORKER_FLEET=agent_runtime") '
    '(eq . "TEMPORAL_WORKER_FLEET=artifacts")}}{{$fleet = .}}{{end}}{{end}}'
    '{"Image":{{json .Image}},"Config":{"Labels":{'
    '"com.docker.compose.project":{{json (index .Config.Labels "com.docker.compose.project")}},'
    '"com.docker.compose.service":{{json (index .Config.Labels "com.docker.compose.service")}},'
    '"com.docker.compose.oneoff":{{json (index .Config.Labels "com.docker.compose.oneoff")}},'
    '"moonmind.journal-consumer":{{$journal}}},'
    '"Env":[{{json $fleet}}]}}'
)
# Temporal workers by the fleet variable every worker service sets, with the
# image they actually run. Environment values are never projected.
TEMPORAL_WORKER_INSPECT_FORMAT = (
    '{{$worker := false}}{{range .Config.Env}}'
    '{{if eq (index (split . "=") 0) "TEMPORAL_WORKER_FLEET"}}{{$worker = true}}{{end}}{{end}}'
    '{"Image":{{json .Image}},"Worker":{{json $worker}},'
    '"Service":{{json (index .Config.Labels "com.docker.compose.service")}},'
    '"OneOff":{{json (index .Config.Labels "com.docker.compose.oneoff")}}}'
)
ROUTING_CUTOVER_CHECK = "temporal-unversioned-cutover"
# Temporal or the new pollers can be briefly unavailable right after Compose
# recreates the fleet. A terminal operation is not resumed, so transient
# outcomes are retried before the operation is left partially verified.
ROUTING_CUTOVER_ATTEMPTS = 4
ROUTING_CUTOVER_RETRY_SECONDS = 15
# One-offs whose release helper may predate the step: the selected image
# answers ``unsupported`` instead of failing when it lacks the function.
CAPABILITY_STEPS = {
    "controller-handoff": ("controller_handoff_cli", "handoff"),
    "journal-prepare": ("controller_journal_cli", "journal-prepare"),
    "journal-quiesce": ("controller_journal_cli", "journal-quiesce"),
    "storage-prepare": ("controller_storage_cli", "storage-prepare"),
    "storage-observe": ("controller_storage_cli", "storage-observe"),
    "routing-cutover-probe": ("controller_routing_cutover_cli", "probe"),
    "routing-cutover-apply": ("controller_routing_cutover_cli", "apply"),
}
# The deployment checkout bootstrap mounts read-only at its host path.
TARGET_REPO_ENV = "MOONMIND_CONTROLLER_TARGET_REPO"
# The MoonMind Compose project bootstrap recorded in the controller identity
# (--target-project, COMPOSE_PROJECT_NAME, or the checkout name).
TARGET_PROJECT_ENV = "MOONMIND_CONTROLLER_TARGET_PROJECT"
TARGET_CONFIG_TIMEOUT_SECONDS = 120
# The Docker transport substrate is never recreated through an update, the
# same exclusion the host entrypoint applies to its explicit target.
DEFAULT_EXCLUDED_SERVICES = ("controller", "docker-proxy", "sandbox-egress-proxy")
# The retired shell installer kept its controller's record and kernel lock in
# this fixed named volume; this controller's state is a bind mount instead.
RETIRED_CONTROLLER_VOLUME = "moonmind-controller-state"
RETIRED_CONTROLLER_STATE_DIR = "/var/lib/moonmind-controller"
# Runs on the retired controller's image (python:3.14-slim) with its state
# volume mounted read-only at argv[1]. It is idle only when its record is
# finished or absent and no writer holds its kernel lock; an unreadable record
# is never treated as finished.
RETIRED_CONTROLLER_IDLE_CHECK = """
import fcntl, glob, json, os, sys
root = sys.argv[1]
try:
    with open(os.path.join(root, "operation.json"), encoding="utf-8") as stream:
        record = json.load(stream)
except FileNotFoundError:
    record = None
except (OSError, ValueError):
    print("unreadable"); sys.exit()
if record is not None:
    if not isinstance(record, dict):
        print("unreadable"); sys.exit()
    installed = record.get("installed") or {}
    if not (record.get("status") == "installed" and installed.get("image")
            == (record.get("desired") or {}).get("targetImage")):
        print("unfinished"); sys.exit()
for path in glob.glob(os.path.join(root, "locks", "*.lock")):
    with open(path, "rb") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("locked"); sys.exit()
print("idle")
"""

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_MAX_IMAGE_CHARS = 1024
DEFAULT_LIST_LIMIT = 10
MAX_LIST_LIMIT = 50


class ThreadingWSGIServer(socketserver.ThreadingMixIn, WSGIServer):
    """Serve status and log reads while a submission applies.

    A submission holds its request thread for the whole apply, so a
    single-threaded server would leave every observer (and a client that
    lost its acknowledgment) blocked until the apply ends.
    """

    daemon_threads = True


def make_http_server(host: str, port: int, app) -> WSGIServer:
    """Build the production HTTP server for the controller endpoint."""
    return make_server(host, port, app, server_class=ThreadingWSGIServer)


class LegacyWriterUnknown(RuntimeError):
    """Docker state could not be read, so legacy ownership is unverified."""


def parse_legacy_mutation_ps(
    output: str, *, controller_operations: dict[str, str] | None = None
) -> bool:
    """Return True when `docker ps` output shows an active legacy mutation.

    The steady-state ``temporal-worker-deployment-control`` service runs
    continuously with ``restart: unless-stopped``, so mere container
    existence is not evidence of an active writer. Only a running one-off
    updater container (``com.docker.compose.oneoff=true``) for the legacy
    control service counts as an owned mutation in progress. A controller
    helper is excluded only with its recorded operation and target project.
    """
    for line in (output or "").splitlines():
        fields = line.strip().split("\t")
        name, oneoff = (fields + ["", ""])[:2]
        if not name or oneoff.strip().lower() not in ("true", "1", "yes"):
            continue
        if len(fields) >= 4:
            project, operation_id = fields[2:4]
            if (
                operation_id
                and (controller_operations or {}).get(operation_id) == project
            ):
                continue
        return True
    return False


def default_legacy_writer_probe() -> bool:
    """Return True when a legacy application-owned mutation is in progress.

    Cutover rule (REQ-07): the controller only takes over after the old
    writer is positively stopped or reconciled. The probe lists running
    containers carrying the legacy control-service label and reports an
    active writer only for one-off updater containers, never for the
    always-on service container. Historical legacy logs are kept; obsolete
    controllers are never restarted automatically and a live lock inode is
    never deleted by this probe (it only observes).
    """
    import subprocess

    try:
        completed = subprocess.run(
            [
                "docker",
                "ps",
                "--filter",
                f"label=com.docker.compose.service={LEGACY_CONTROL_SERVICE}",
                "--format",
                '{{.Names}}\t{{.Label "com.docker.compose.oneoff"}}'
                '\t{{.Label "com.docker.compose.project"}}'
                f'\t{{{{.Label "{OMNIGENT_OPERATION_LABEL}"}}}}',
            ],
            capture_output=True,
            text=True,
            timeout=LEGACY_PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise LegacyWriterUnknown(f"cannot inspect Docker state: {exc}") from exc
    if completed.returncode != 0:
        raise LegacyWriterUnknown(f"docker ps failed (exit {completed.returncode})")
    store = record_mod.OperationStore(
        os.environ.get("MOONMIND_CONTROLLER_STATE_DIR", "/var/lib/moonmind-controller")
    )
    # A label from an old operation is not authority. Only a current
    # release step protected by the controller's kernel lock is excluded;
    # orphaned, failed and superseded one-offs remain competing writers.
    operations = {
        operation["operationId"]: str(
            (operation.get("target") or {}).get("project") or ""
        )
        for operation in (*store.list_open(), *store.list_terminal())
        if operation.get("omnigentStep") in (
            "controller-handoff", "select", "migrate", "journal-prepare", "journal-quiesce", "storage-prepare", "storage-observe",
        )
        and operation.get("status") in (*record_mod.OPEN_STATUSES, "succeeded")
        and lock_mod.StackLock(store.state_dir, operation["stack"]).probe()
    }
    return parse_legacy_mutation_ps(completed.stdout, controller_operations=operations)


def _observed_stdout(runner, args) -> str:
    """Complete stdout of a read-only Docker observation; any failure raises."""
    result = engine.run_command(
        runner, args, timeout_seconds=LEGACY_PROBE_TIMEOUT_SECONDS
    )
    if int(result.get("exit", 0)) != 0:
        raise engine.CommandError(str(args[1]), int(result.get("exit", 1)))
    return engine.command_stdout(result)


def reconcile_retired_shell_controller(runner=None) -> bool:
    """Retire an idle controller from the removed shell installer.

    That controller kept its own record and lock, so it shares no exclusion
    with this one. Return True while it may still write. It is frozen before
    its state is read, so no request it accepts can start work between the
    idle answer and the stop; an idle one is killed while frozen (the signal
    lands before it runs again) and is not removed: its container logs, state
    volume and secret stay for the operator. Unfinished or unreadable work
    thaws it and defers this controller; an operator who abandons that work
    stops it.
    """
    runner = runner or engine.subprocess_runner()
    try:
        listed = _observed_stdout(runner, (
            "docker", "ps", "--quiet", "--filter", f"volume={RETIRED_CONTROLLER_VOLUME}",
        ))
        for container in listed.split():
            _observed_stdout(runner, ("docker", "pause", container))
            try:
                image = _observed_stdout(runner, (
                    "docker", "inspect", "--format", "{{.Image}}", container,
                )).strip()
                state = _observed_stdout(runner, (
                    "docker", "run", "--rm", "--network", "none", "--volume",
                    f"{RETIRED_CONTROLLER_VOLUME}:{RETIRED_CONTROLLER_STATE_DIR}:ro",
                    "--entrypoint", "python", image,
                    "-c", RETIRED_CONTROLLER_IDLE_CHECK, RETIRED_CONTROLLER_STATE_DIR,
                )).strip()
                if state == "idle":
                    _observed_stdout(runner, ("docker", "kill", container))
                    continue
            except Exception:
                with contextlib.suppress(engine.CommandError, OSError):
                    _observed_stdout(runner, ("docker", "unpause", container))
                raise
            _observed_stdout(runner, ("docker", "unpause", container))
            return True
    except (engine.CommandError, OSError) as exc:
        raise LegacyWriterUnknown(
            f"cannot reconcile the retired shell-installed controller: {exc}"
        ) from exc
    return False


def default_writer_probe() -> bool:
    """Every writer outside this controller that can still mutate the stack."""
    return reconcile_retired_shell_controller() or default_legacy_writer_probe()


def _read_secret(secret: str | None, secret_file: str | None) -> str:
    if secret:
        return secret
    if secret_file:
        with open(secret_file, encoding="utf-8") as stream:
            value = stream.read().strip()
        if not value:
            raise ValueError(f"Controller secret file is empty: {secret_file}")
        return value
    raise ValueError("Controller secret is required (secret or secret file).")


def _authorized(environ: dict, secret: str) -> bool:
    header = environ.get("HTTP_AUTHORIZATION", "")
    scheme, _, presented = header.partition(" ")
    if scheme.lower() != "bearer" or not presented:
        return False
    return hmac.compare_digest(presented.strip(), secret)


def _json_response(start_response, status: str, payload: Any) -> list:
    body = json.dumps(payload, sort_keys=True).encode("utf-8")
    start_response(status, [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
    return [body]


def _redact_strings(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _redact_strings(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_strings(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def _public_operation(operation: dict) -> dict:
    """Redact sensitive keys and credential material inside free-form text."""
    return _redact_strings(redact_mapping(operation))


def converge_on_restart(
    store: record_mod.OperationStore,
    applier: Callable[[dict], Any],
    *,
    stack: str | None = None,
    legacy_writer_probe: Callable[[], bool] | None = None,
) -> dict:
    """Resume unfinished work after a controller restart.

    Completed applies are never repeated; installed open operations finish
    their verification. When a legacy writer may still be active, work is
    deferred with an explicit reason instead of being taken over.

    Stale open targets are reconciled before anything runs: only the newest
    open operation per stack survives, and an open operation older than a
    confirmed installation for the same stack is superseded instead of
    replayed, so a restart can never recreate a stale image over a newer
    confirmed one.
    """
    converged: list[str] = []
    deferred: list[dict] = []
    skipped: list[str] = []
    superseded: list[str] = []
    survivors = _reconcile_open_operations(store, stack=stack)
    superseded.extend(
        operation["operationId"]
        for operation in survivors["superseded"]
    )
    for operation in survivors["open"]:
        if legacy_writer_probe is not None:
            try:
                if legacy_writer_probe():
                    deferred.append(
                        {
                            "operationId": operation["operationId"],
                            "reason": (
                                "legacy application-owned writer may still be active; "
                                "stop or reconcile it before cutover"
                            ),
                        }
                    )
                    continue
            except LegacyWriterUnknown as exc:
                deferred.append(
                    {"operationId": operation["operationId"], "reason": str(exc)}
                )
                continue
        applier(operation)
        converged.append(operation["operationId"])
    return {
        "converged": converged,
        "deferred": deferred,
        "skippedInstalled": skipped,
        "superseded": superseded,
    }


def resume_open_operations(
    store: record_mod.OperationStore,
    applier: Callable[[dict], Any],
    *,
    legacy_writer_probe: Callable[[], bool] | None = None,
    runner=None,
) -> dict:
    """Converge unfinished work once a previous owner's one-offs have exited.

    A handoff's one-off is still finishing when the controller it started
    comes up; resuming first would mistake it for a competing writer. Each
    resumed operation holds its stack lock, so a submission that arrives
    meanwhile reattaches or is refused as usual. A busy stack is waited for,
    bounded: a bootstrap restore holds it until this controller is up, and
    work a submission finished meanwhile is not repeated.
    """
    runner = runner or engine.subprocess_runner()
    deadline = time.monotonic() + ONEOFF_EXIT_WAIT_SECONDS
    for operation in store.list_open():
        while time.monotonic() < deadline:
            try:
                listed = engine.run_command(runner, (
                    "docker", "ps", "--quiet",
                    "--filter", f"label=com.docker.compose.project={_operation_project(operation)}",
                    "--filter",
                    f"label={OMNIGENT_OPERATION_LABEL}={operation['operationId']}",
                ), timeout_seconds=LEGACY_PROBE_TIMEOUT_SECONDS)
            except (engine.CommandError, OSError):
                break
            if not engine.command_stdout(listed).strip():
                break
            time.sleep(ONEOFF_EXIT_POLL_SECONDS)

    def resume(operation: dict) -> None:
        lock_deadline = time.monotonic() + STACK_LOCK_WAIT_SECONDS
        try:
            while True:
                try:
                    with lock_mod.StackLock(store.state_dir, operation["stack"]).acquire():
                        # A submission may have finished it before this owner held the stack.
                        current = store.load(operation["operationId"])
                        if current.get("status") in record_mod.OPEN_STATUSES:
                            _apply_recording_failure(store, operation["operationId"], applier)
                    return
                except lock_mod.LockBusyError:
                    if time.monotonic() >= lock_deadline:
                        # The owner kept the stack; it reattached to or replaced this work.
                        print(
                            f"restart recovery left {operation['operationId']} to the "
                            f"owner of stack {operation['stack']!r}",
                            flush=True,
                        )
                        return
                    time.sleep(ONEOFF_EXIT_POLL_SECONDS)
        except Exception as exc:  # noqa: BLE001 - keep the error on the record
            store.record_attempt_error(
                operation["operationId"],
                error=redact_text(f"restart recovery failed: {exc}"),
            )

    return converge_on_restart(store, resume, legacy_writer_probe=legacy_writer_probe)


def _reconcile_open_operations(
    store: record_mod.OperationStore, *, stack: str | None = None
) -> dict:
    """Supersede stale open operations; return surviving opens + superseded."""
    opens = store.list_open(stack=stack)
    by_stack: dict[str, list[dict]] = {}
    for operation in opens:
        by_stack.setdefault(str(operation.get("stack")), []).append(operation)
    confirmed: dict[str, dict] = {}
    for terminal in store.list_terminal(stack=stack):
        installed = terminal.get("installed") or {}
        if not installed.get("image"):
            continue
        confirmed[str(terminal.get("stack"))] = terminal
    surviving: list[dict] = []
    superseded: list[dict] = []
    for stack_name in sorted(by_stack):
        candidates = sorted(
            by_stack[stack_name],
            key=lambda op: (
                str(op.get("createdAt") or ""),
                store.record_mtime_ns(op["operationId"]),
            ),
        )
        # Only the newest open operation per stack keeps restart intent;
        # older opens are obsolete even before comparing with installations.
        for operation in candidates[:-1]:
            superseded.append(
                store.supersede(
                    operation["operationId"],
                    reason=(
                        "superseded by newer open operation "
                        f"{candidates[-1]['operationId']} for stack "
                        f"{stack_name!r}; restart recovery never replays "
                        "stale open targets"
                    ),
                )
            )
        newest = candidates[-1]
        terminal = confirmed.get(stack_name)
        if terminal is not None:
            installed_image = (terminal.get("installed") or {}).get("image")
            if (
                newest.get("desired", {}).get("image") != installed_image
                and str(newest.get("createdAt") or "")
                < str(
                    (terminal.get("installed") or {}).get("confirmedAt") or ""
                )
            ):
                superseded.append(
                    store.supersede(
                        newest["operationId"],
                        reason=(
                            "superseded by confirmed installation "
                            f"{installed_image!r} for stack {stack_name!r}; "
                            "restart recovery never recreates a stale image "
                            "over confirmed intent"
                        ),
                    )
                )
                continue
        surviving.append(store.load(newest["operationId"]))
    return {"open": surviving, "superseded": superseded}


def check_legacy_cutover(
    legacy_writer_probe: Callable[[], bool] | None,
) -> str | None:
    """Return a deferral reason when the legacy writer still owns the stack.

    The reason is a constant string: Docker inspection failures never reach
    the HTTP response, so error detail cannot leak through this 409 body.
    """
    if legacy_writer_probe is None:
        return None
    try:
        if legacy_writer_probe():
            return (
                "a legacy writer (an application-owned updater or a controller "
                "from the retired shell installer) may still be active; stop or "
                "reconcile it before the controller takes over (REQ-07)"
            )
    except LegacyWriterUnknown:
        return (
            "legacy writer ownership is unverified; reconcile Docker state "
            "before the controller takes over (REQ-07)"
        )
    return None


def _validate_submission(body: dict) -> str | None:
    """Reject privileged-endpoint submissions outside the safe shape.

    The controller holds a direct Docker socket, so caller-supplied Compose
    targets are validated before persistence: names are restricted to a safe
    alphabet, compose files must be relative basenames inside the project
    directory, and the desired image must be a bounded single token.
    Deployment-owned image/policy allowlists remain the operator's
    configuration; this check keeps the endpoint from accepting
    path-escaping or malformed targets.
    """
    target = body.get("target") if isinstance(body.get("target"), dict) else {}
    project = target.get("project", body.get("stack"))
    if not _SAFE_NAME_RE.match(str(project or "")):
        return f"refusing unsafe project name: {project!r}"
    project_dir = target.get("projectDir", "")
    if project_dir and not os.path.isdir(str(project_dir)):
        return f"refusing unknown project directory: {project_dir!r}"
    for compose_file in target.get("composeFiles", ()) or ():
        name = str(compose_file or "")
        parts = name.split("/")
        if (
            not name
            or name.startswith("/")
            or ".." in parts
            or not all(_SAFE_NAME_RE.match(part) for part in parts)
        ):
            return f"refusing unsafe compose file: {compose_file!r}"
    for service in target.get("services", ()) or ():
        if not _SAFE_NAME_RE.match(str(service or "")):
            return f"refusing unsafe service name: {service!r}"
    image = body.get("desiredImage") or ""
    if (
        not isinstance(image, str)
        or not image
        or len(image) > _MAX_IMAGE_CHARS
        or any(char.isspace() for char in image)
    ):
        return "desiredImage must be a single bounded image reference"
    operation_id = body.get("operationId")
    if operation_id is not None:
        try:
            record_mod.check_operation_id(operation_id)
        except ValueError:
            return "operationId must be a bounded safe identifier"
    return None


def _compose_files_for_repo(repo: str, env: dict) -> list:
    """Resolve the deployment-owned Compose file set inside the checkout."""
    selection = str(env.get("COMPOSE_FILE") or "").strip()
    if selection:
        files = [part.strip() for part in re.split(r"[;:]", selection) if part.strip()]
    else:
        files = ["docker-compose.yaml"]
        for name in ("docker-compose.override.yaml", "docker-compose.override.yml"):
            if os.path.isfile(os.path.join(repo, name)):
                files.append(name)
                break
    for name in files:
        parts = name.split("/")
        if (
            name.startswith("/")
            or ".." in parts
            or not all(_SAFE_NAME_RE.match(part) for part in parts)
            or not os.path.isfile(os.path.join(repo, name))
        ):
            raise ValueError(f"unusable compose file in the deployment checkout: {name!r}")
    return files


def default_target(
    stack: str, *, repo: str, recorded_project: str = "", runner=None
) -> dict:
    """Derive the Compose target from the mounted deployment checkout.

    Callers without host knowledge (Settings Operations) submit only the
    stack and image; the controller reads what the deployment already
    determines: the Compose project bootstrap recorded for the deployment
    (else ``COMPOSE_PROJECT_NAME``), ``COMPOSE_FILE`` from the
    deployment-owned ``.env`` (else ``docker-compose.yaml`` plus its
    override), and the services Compose renders for that selection, minus
    the Docker transport substrate.
    """
    if not repo or not os.path.isdir(repo):
        raise ValueError("no deployment checkout is mounted for the controller")
    env_path = os.path.join(repo, ".env")
    env = read_env_file(env_path)
    files = _compose_files_for_repo(repo, env)
    project = str(
        recorded_project or env.get("COMPOSE_PROJECT_NAME") or stack
    ).strip()
    if not _SAFE_NAME_RE.match(project):
        raise ValueError(f"unsafe Compose project name: {project!r}")
    env_files = [env_path] if os.path.isfile(env_path) else None
    base = engine.compose_base(
        project=project,
        project_dir=repo,
        compose_files=files,
        env_files=env_files,
    )
    try:
        result = engine.run_command(
            runner or engine.subprocess_runner(),
            (*base, "config", "--services"),
            timeout_seconds=TARGET_CONFIG_TIMEOUT_SECONDS,
        )
    except engine.CommandError as exc:
        raise ValueError(
            f"compose config failed (exit {exc.exit_status}): "
            + redact_text(str(exc.output or ""))[-500:]
        ) from None
    except OSError as exc:
        raise ValueError(f"compose is unavailable to the controller: {exc}") from None
    if int(result.get("exit", 0)) != 0:
        raise ValueError(
            "compose config failed: "
            + redact_text(str(result.get("output", "")))[-500:]
        )
    services = [
        name
        for name in engine.command_stdout(result).split()
        if name not in DEFAULT_EXCLUDED_SERVICES
    ]
    if not services:
        raise ValueError("the deployment checkout renders no services to update")
    target = {
        "project": project,
        "projectDir": repo,
        "composeFiles": files,
        "services": services,
        "serviceSelection": "all",
    }
    if env_files:
        target["envFile"] = env_path
    return target


def production_target_resolver(stack: str) -> dict:
    return default_target(
        stack,
        repo=os.environ.get(TARGET_REPO_ENV, ""),
        recorded_project=os.environ.get(TARGET_PROJECT_ENV, ""),
    )


def _apply_with_bounded_retries(
    store: record_mod.OperationStore,
    operation_id: str,
    run_apply: Callable[[dict], Any],
) -> dict:
    """Run the apply loop until success or the bounded attempt budget ends.

    Staging/apply failures are recorded per attempt by the applier. The
    controller itself drives retries up to ``MAX_AUTO_ATTEMPTS`` per attempt
    group so a transient first failure reaches a terminal ``failed`` (or a
    later ``succeeded``) instead of staying indefinitely open after one
    recorded error. Unexpected exceptions are never retried here.
    """
    attempts = 0
    while True:
        operation = store.load(operation_id)
        if operation.get("status") == "failed" or operation.get(
            "autoAttemptsExhausted"
        ):
            return operation
        try:
            run_apply(operation)
            return store.load(operation_id)
        except (engine.StageError, engine.ApplyError):
            attempts += 1
            operation = store.load(operation_id)
            if (
                operation.get("status") == "failed"
                or attempts >= record_mod.MAX_AUTO_ATTEMPTS
            ):
                raise


def _apply_recording_failure(
    store: record_mod.OperationStore,
    operation_id: str,
    run_apply: Callable[[dict], Any],
) -> dict:
    """Apply within the bounded budget; a recorded failure is a result.

    Exhausted staging/apply attempts leave a terminal ``failed`` record with
    every attempt error, so the caller receives that operation (not an
    internal error) and can offer an explicit Retry. Unexpected exceptions
    still propagate.
    """
    try:
        return _apply_with_bounded_retries(store, operation_id, run_apply)
    except (engine.StageError, engine.ApplyError):
        operation = store.load(operation_id)
        if operation.get("status") != "failed":
            raise
        return operation


def build_app(
    *,
    store: record_mod.OperationStore,
    secret: str | None = None,
    secret_file: str | None = None,
    applier: Callable[[dict], Any] | None = None,
    legacy_writer_probe: Callable[[], bool] | None = None,
    target_resolver: Callable[[str], dict] | None = None,
    resource_factory=None,
):
    """Build the WSGI application. The secret is deployment-owned.

    ``target_resolver`` derives the Compose target for a submission that
    names none (see :func:`default_target`).
    """
    bearer = _read_secret(secret, secret_file)
    run_apply = applier or (lambda operation: production_apply(store, operation))
    submission_guard = threading.Lock()

    def app(environ, start_response):
        if not _authorized(environ, bearer):
            return _json_response(start_response, "401 Unauthorized", {"error": "unauthorized"})
        method = environ.get("REQUEST_METHOD", "GET")
        path = urlsplit(environ.get("PATH_INFO", "") or "").path.rstrip("/") or "/"
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        raw = environ["wsgi.input"].read(length) if length > 0 else b""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            return _json_response(start_response, "400 Bad Request", {"error": "invalid JSON body"})
        if not isinstance(body, dict):
            return _json_response(start_response, "400 Bad Request", {"error": "JSON object required"})

        if method == "POST" and path in ("/v1/runtime-resources/plan", "/v1/runtime-resources/apply"):
            return _resource_activation(start_response, body, apply=path.endswith("/apply"))
        if method == "POST" and path == "/v1/operations":
            return _submit(start_response, body)
        if method == "GET" and path == "/v1/operations":
            return _list(start_response, environ.get("QUERY_STRING", ""))
        if path.startswith("/v1/operations/"):
            rest = path[len("/v1/operations/") :]
            operation_id, _, action = rest.partition("/")
            if not operation_id or "/" in action:
                return _json_response(start_response, "404 Not Found", {"error": "unknown route"})
            if method == "GET" and action == "":
                return _status(start_response, operation_id)
            if method == "POST" and action == "retry":
                return _retry(start_response, operation_id)
            if method == "GET" and action == "logs":
                return _logs(start_response, operation_id)
            return _json_response(start_response, "404 Not Found", {"error": "unknown route"})
        if method == "GET" and path == "/v1/healthz":
            return _json_response(start_response, "200 OK", {
                "status": "ok", "capabilities": list(CONTROLLER_CAPABILITIES),
            })
        return _json_response(start_response, "404 Not Found", {"error": "unknown route"})

    def _resource_activation(start_response, body, *, apply):
        try:
            request = resource_activation_mod.validate_request(body)
            stack = body["stack"]
            requested_id = body.get("operationId")
            if apply:
                record_mod.check_operation_id(requested_id)
            with submission_guard:
                if requested_id:
                    try:
                        prior = store.load(requested_id)
                    except KeyError:
                        prior = None
                    if prior is not None:
                        if prior.get("stack") != stack or prior.get("target", {}).get("resourceActivation", {}).get("request") != request:
                            return _json_response(start_response, "409 Conflict", {"error": "operation id names a different request"})
                        return _json_response(start_response, "202 Accepted", _public_operation(prior))
                if unresolved_resource_activation(store, stack):
                    return _json_response(start_response, "409 Conflict", {"error": "previous resource activation is unverified; retry that operation"})
                # A dry run does not create a lock or operation record. Apply
                # rechecks the complete plan under the same existing stack lock.
                if store.list_open(stack=stack) or lock_mod.StackLock(store.state_dir, stack).probe():
                    return _json_response(start_response, "409 Conflict", {"error": "stack is owned by another writer"})
                with contextlib.ExitStack() as held:
                    if apply:
                        held.enter_context(lock_mod.StackLock(store.state_dir, stack).acquire())
                        if store.list_open(stack=stack):
                            return _json_response(start_response, "409 Conflict", {"error": "stack is owned by another writer"})
                    if check_legacy_cutover(legacy_writer_probe):
                        return _json_response(start_response, "409 Conflict", {"error": "legacy writer ownership is unverified"})
                    baseline, activation = (resource_factory or production_resource_activation)(store, stack, request)
                    admitted = resource_activation_mod.plan(activation)
                    if not apply:
                        return _json_response(start_response, "200 OK", {
                            "stack": stack, "currentDigest": request["currentDigest"],
                            "targetDigest": request["targetDigest"], "image": admitted["image"],
                            "sourceRef": admitted["sourceRef"], "services": admitted["services"],
                        })
                    target = {**baseline["target"], "resourceActivation": {
                        "request": request, "admitted": admitted,
                        "baselineOperationId": baseline["operationId"],
                    }}
                    operation = store.begin(stack=stack, desired_image=baseline["installed"]["image"],
                        source_revision="", reason="Scoped runtime resources activation", target=target,
                        operation_id=requested_id)
                    _apply_resource_activation(store, operation, activation=activation)
            return _json_response(start_response, "202 Accepted", _public_operation(store.load(requested_id)))
        except lock_mod.LockBusyError:
            return _json_response(start_response, "409 Conflict", {"error": "stack is owned by another writer"})
        except resource_activation_mod.ActivationRefused:
            return _json_response(start_response, "409 Conflict", {"error": "resource activation preflight refused"})
        except (ValueError, TypeError, KeyError):
            return _json_response(start_response, "400 Bad Request", {"error": "invalid resource activation request"})
        except Exception:  # noqa: BLE001 - never reflect sensitive probe output
            return _json_response(start_response, "409 Conflict", {"error": "resource activation preflight unavailable"})

    def _submit(start_response, body):
        stack = body.get("stack")
        desired_image = body.get("desiredImage")
        source_revision = body.get("sourceRevision", "")
        if not stack or not desired_image:
            return _json_response(
                start_response, "400 Bad Request", {"error": "stack and desiredImage are required"}
            )
        rejection = _validate_submission(body)
        if rejection is not None:
            return _json_response(
                start_response, "400 Bad Request", {"error": rejection}
            )
        requested_id = body.get("operationId")
        try:
            with contextlib.ExitStack() as held:
                # Decide ownership under one guard so two concurrent
                # submissions cannot both start an operation for the stack.
                with submission_guard:
                    decision = _submission_decision(
                        stack, desired_image, requested_id
                    )
                    if decision is not None:
                        status_line, payload = decision
                        return _json_response(start_response, status_line, payload)
                    if unresolved_resource_activation(store, stack) or any(open_op.get("target", {}).get("resourceActivation") for open_op in store.list_open(stack=stack)):
                        return _json_response(start_response, "409 Conflict", {"error": "resource activation is unresolved"})
                    cutover_block = check_legacy_cutover(legacy_writer_probe)
                    if cutover_block is not None:
                        return _json_response(start_response, "409 Conflict", {"error": cutover_block})
                    target = body.get("target") if isinstance(body.get("target"), dict) else None
                    reattachable = any(
                        (op.get("desired") or {}).get("image") == desired_image
                        for op in store.list_open(stack=stack)
                    )
                    if target is None and target_resolver is not None and not reattachable:
                        try:
                            target = target_resolver(stack)
                        except ValueError as exc:
                            logger.warning(
                                "Deployment target could not be derived: %s",
                                redact_text(str(exc)),
                            )
                            return _json_response(
                                start_response,
                                "400 Bad Request",
                                {
                                    "error": "deployment target could not be derived; inspect controller logs"
                                },
                            )
                    # Own the stack before recording intent: a refused
                    # submission leaves no open record for restart recovery.
                    held.enter_context(
                        lock_mod.StackLock(store.state_dir, stack).acquire()
                    )
                    operation = store.begin(
                        stack=stack,
                        desired_image=desired_image,
                        source_revision=source_revision,
                        reason=body.get("reason", ""),
                        target=target,
                        operation_id=requested_id,
                    )
                    needs_apply = operation.get("status") in record_mod.OPEN_STATUSES
                if needs_apply:
                    operation = _apply_recording_failure(
                        store, operation["operationId"], run_apply
                    )
        except lock_mod.LockBusyError:
            # Never expose lock-owner internals: a constant conflict body.
            return _json_response(start_response, "409 Conflict", {"error": "stack is owned by another writer"})
        except Exception:  # noqa: BLE001 - never expose exception detail
            return _json_response(start_response, "500 Internal Server Error", {"error": "internal error"})
        return _json_response(start_response, "202 Accepted", _public_operation(operation))

    def _submission_decision(stack, desired_image, requested_id):
        """Reattach or refuse without starting another writer.

        Returns ``None`` when the submission may start (or resume) its
        operation, otherwise the ``(status line, body)`` to answer with. A
        caller's own identity always reattaches to its record; a duplicate
        for the target the stack is already applying reattaches to that
        operation; a changed target is refused while another writer owns
        the stack, naming the operation that owns it.
        """
        if requested_id is not None:
            try:
                existing = store.load(requested_id)
            except KeyError:
                existing = None
            if existing is not None:
                if existing.get("target", {}).get("resourceActivation") or existing.get("stack") != stack or (
                    existing.get("desired") or {}
                ).get("image") != desired_image:
                    return "409 Conflict", {"error": "operation id names a different request"}
                if existing.get("status") not in record_mod.OPEN_STATUSES:
                    return "202 Accepted", _public_operation(existing)
        busy = lock_mod.StackLock(store.state_dir, stack).probe()
        if not busy:
            # Nobody is applying: a recorded open operation resumes.
            return None
        opens = store.list_open(stack=stack)
        for operation in opens:
            if not (operation.get("target") or {}).get("resourceActivation") and (operation.get("desired") or {}).get("image") == desired_image:
                return "202 Accepted", _public_operation(operation)
        active = max(
            opens,
            key=lambda op: (str(op.get("createdAt") or ""), op["operationId"]),
            default=None,
        )
        return "409 Conflict", {
            "error": "stack is owned by another writer",
            "activeOperationId": active["operationId"] if active else None,
        }

    def _list(start_response, query_string):
        query = parse_qs(query_string or "")
        stack = (query.get("stack") or [""])[0] or None
        try:
            limit = int((query.get("limit") or [DEFAULT_LIST_LIMIT])[0])
        except ValueError:
            return _json_response(start_response, "400 Bad Request", {"error": "limit must be an integer"})
        limit = max(1, min(limit, MAX_LIST_LIMIT))
        operations = [*store.list_open(stack=stack), *store.list_terminal(stack=stack)]
        operations.sort(
            key=lambda op: (
                str(op.get("createdAt") or ""),
                store.record_mtime_ns(op["operationId"]),
            ),
            reverse=True,
        )
        return _json_response(
            start_response,
            "200 OK",
            {"operations": [_public_operation(op) for op in operations[:limit]]},
        )

    def _status(start_response, operation_id):
        try:
            return _json_response(start_response, "200 OK", _public_operation(store.load(operation_id)))
        except KeyError:
            return _json_response(start_response, "404 Not Found", {"error": "unknown operation"})

    def _retry(start_response, operation_id):
        try:
            with contextlib.ExitStack() as held:
                with submission_guard:
                    try:
                        operation = store.load(operation_id)
                    except KeyError:
                        return _json_response(start_response, "404 Not Found", {"error": "unknown operation"})
                    # Hold the stack before touching the record, so a Retry
                    # can never rewrite an operation another writer applies.
                    held.enter_context(
                        lock_mod.StackLock(store.state_dir, operation["stack"]).acquire()
                    )
                    try:
                        store.begin_retry(operation_id)
                    except RuntimeError:
                        # Constant body: refusal reasons (status, budget) never reach the response.
                        return _json_response(start_response, "409 Conflict", {"error": "operation cannot be retried in its current state"})
                operation = _apply_recording_failure(
                    store, operation_id, run_apply
                )
        except lock_mod.LockBusyError:
            return _json_response(start_response, "409 Conflict", {"error": "stack is owned by another writer"})
        except Exception:  # noqa: BLE001 - never expose exception detail
            return _json_response(start_response, "500 Internal Server Error", {"error": "internal error"})
        return _json_response(start_response, "202 Accepted", _public_operation(operation))

    def _logs(start_response, operation_id):
        try:
            operation = store.load(operation_id)
        except KeyError:
            return _json_response(start_response, "404 Not Found", {"error": "unknown operation"})
        logs = {
            "operationId": operation_id,
            "status": operation.get("status"),
            "errorSummary": operation.get("errorSummary", ""),
            "attempts": operation.get("attempts", []),
            "verification": operation.get("verification", []),
            "reportingFailures": operation.get("reportingFailures", []),
        }
        return _json_response(start_response, "200 OK", _public_operation(logs))

    return app


def _env_files_for_apply(target: dict, overlay: str) -> list:
    """Layer deployment config under the controller-owned image overlay.

    The deployment-owned `.env` (explicit ``target.envFile`` or
    ``<projectDir>/.env`` when present) stays first so Compose keeps
    operator authentication, bindings, and infrastructure versions; the
    release-owned ``.env.deploy`` follows it, and the generated image
    overlay comes last and overrides only the MoonMind release selection.
    """
    files: list[str] = []
    explicit = (target or {}).get("envFile")
    if explicit:
        files.append(str(explicit))
    else:
        project_dir = (target or {}).get("projectDir", "")
        candidate = os.path.join(str(project_dir), ".env") if project_dir else ""
        if candidate and os.path.isfile(candidate):
            files.append(candidate)
    release_env = _release_env_for_target(target)
    if release_env and os.path.isfile(release_env):
        files.append(release_env)
    files.append(overlay)
    return list(dict.fromkeys(files))


def write_image_overlay(state_dir: str, operation_id: str, image: str) -> str:
    """Persist the controller-owned image selection as a Compose env overlay.

    Only the controller-owned ``MOONMIND_IMAGE`` field is written. The
    operator's ``.env``, overrides, and infrastructure version selections are
    never modified, so unchanged Postgres/Temporal/MinIO definitions see no
    application-release churn.
    """
    overlay_dir = os.path.join(state_dir, "image-overlays")
    os.makedirs(overlay_dir, exist_ok=True)
    record_mod.check_operation_id(operation_id)
    path = os.path.join(overlay_dir, f"{operation_id}.env")
    tmp_path = f"{path}.{os.getpid()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as stream:
        stream.write(f"MOONMIND_IMAGE={image}\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp_path, path)
    return path


def selected_image(operation: dict) -> str:
    return operation.get("resolvedImage") or operation["desired"]["image"]


# Compose silently ignores a profile no service declares, and retired-service
# cleanup stops a removed service's container mid-work. A release that drops a
# profile therefore refuses while it is still configured or running. Each entry
# names the profile's services and the operator's migration guidance.
_STATIC_HOST_RETIREMENT = (
    "Static-connected Omnigent hosts were removed; Codex and Claude Code OAuth "
    "run on on-demand hosts. Credential volumes (codex_auth_volume, "
    "claude_auth_volume) and all other volumes are kept; nothing is deleted. "
    "Let active static-connected runs finish (or cancel them) first."
)
RETIRED_COMPOSE_PROFILES = {
    "omnigent-host": (("omnigent-host",), _STATIC_HOST_RETIREMENT),
    "omnigent-host-codex": (
        ("omnigent-host-codex", "omnigent-host-codex-init"),
        _STATIC_HOST_RETIREMENT,
    ),
    "omnigent-host-claude": (
        ("omnigent-host-claude", "omnigent-host-claude-init"),
        _STATIC_HOST_RETIREMENT,
    ),
}
RETIRED_CONTAINER_FORMAT = (
    '{"service":{{json (.Label "com.docker.compose.service")}},'
    '"name":{{json .Names}}}'
)


def require_retired_profiles_migrated(exported, *, runner, project, env_files):
    """Refuse a release dropping a profile that is still configured or running.

    COMPOSE_PROFILES follows Compose precedence: the controller environment,
    else the last env file setting it. A release that still declares a profile
    (such as a rollback) keeps it. Stopped containers do not block: ordinary
    retired-service cleanup removes them and keeps their volumes.
    """
    services = exported["services"]
    declared = {
        str(profile)
        for definition in services.values()
        if isinstance(definition, dict)
        for profile in definition.get("profiles") or ()
    }
    retired = {
        profile: entry
        for profile, entry in RETIRED_COMPOSE_PROFILES.items()
        if profile not in declared
    }
    if not retired:
        return
    source, value = "the controller environment", os.environ.get("COMPOSE_PROFILES")
    if value is None:
        value = ""
        for path in env_files:
            if "COMPOSE_PROFILES" in (values := read_env_file(path)):
                source, value = path, values["COMPOSE_PROFILES"]
    configured = [
        name
        for name in dict.fromkeys(part.strip() for part in value.split(","))
        if name in retired
    ]
    owners = {
        service: profile
        for profile, (names, _) in retired.items()
        for service in names
        if service not in services
    }
    result = engine.run_command(
        runner,
        (
            "docker",
            "ps",
            "--no-trunc",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--format",
            RETIRED_CONTAINER_FORMAT,
        ),
        timeout_seconds=60,
    )
    if int(result.get("exit", 0)):
        raise engine.StageError(
            "release-configuration",
            int(result["exit"]),
            str(result.get("output") or "Cannot inspect running project containers"),
        )
    rows = engine.command_stdout(result).splitlines()
    running = [
        (row["service"], row["name"])
        for row in (json.loads(line) for line in rows if line.strip())
        if row.get("service") in owners
    ]
    if not configured and not running:
        return
    problems, steps = [], []
    if configured:
        names = ", ".join(configured)
        plural = "s" if len(configured) > 1 else ""
        problems.append(
            f"COMPOSE_PROFILES in {source} enables retired profile{plural} "
            f"{names}, which this release no longer provides."
        )
        steps.append(f"remove {names} from COMPOSE_PROFILES in {source}")
    if running:
        problems.extend(
            f"Retired service {service} is still running (container {name})."
            for service, name in running
        )
        containers = [name for _, name in running]
        steps.append(
            f"stop {', '.join(containers)} (docker stop {' '.join(containers)})"
        )
    guidance = dict.fromkeys(
        retired[profile][1]
        for profile in (*configured, *(owners[service] for service, _ in running))
    )
    *steps, last = [*steps, "retry the update"]
    then = f"Then {', '.join(steps)}{',' if len(steps) > 1 else ''} and {last}."
    raise engine.StageError(
        "release-configuration", 1, " ".join([*problems, *guidance, then])
    )


def application_services(target: dict) -> tuple:
    """The services an application apply recreates and verifies.

    Controllers predating the Compose-owned controller bound an "all"
    selection to every rendered service, the controller included. The bound
    target stays as recorded, since release helpers match it as the
    operation's identity, but "all" never selects an excluded service.
    """
    services = tuple(target.get("services") or ())
    if target.get("serviceSelection") == "all":
        return tuple(name for name in services if name not in DEFAULT_EXCLUDED_SERVICES)
    return services


def prepare_release_configuration(store, operation, *, runner, overlay):
    """Use the chosen image's base, retaining operator overrides and settings.

    The checkout can advance before latest publishes. Its base must never
    introduce a storage transition that the chosen release cannot perform.
    The saved configuration also survives controller handoff and retries.
    """
    if operation.get("releaseConfiguration"):
        retained = Path(operation["target"]["composeFiles"][0])
        if not retained.is_absolute():
            retained = Path(operation["target"]["projectDir"]) / retained
        if not retained.is_file():
            raise engine.StageError(
                "release-configuration", 1, "Saved release configuration is missing"
            )
        # A controller predating the gate may have bound this configuration
        # before handing off, so check again before anything is applied.
        try:
            exported = json.loads(retained.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise engine.StageError(
                "release-configuration", 1, "Saved release configuration is unreadable"
            ) from exc
        require_retired_profiles_migrated(
            exported,
            runner=runner,
            project=operation["target"].get("project", operation["stack"]),
            env_files=_env_files_for_apply(operation["target"], overlay),
        )
        return operation
    target = operation.get("target") or {}
    files = target.get("composeFiles") or []
    if not files or files[0] != "docker-compose.yaml":
        return operation

    def checked(args, timeout=60):
        result = engine.run_command(runner, args, timeout_seconds=timeout)
        if int(result.get("exit", 0)):
            raise engine.StageError(
                "release-configuration",
                int(result["exit"]),
                str(result.get("output") or "Release configuration unavailable"),
            )
        return engine.command_stdout(result)

    try:
        image = operation["desired"]["image"]
        checked(("docker", "pull", image), engine.PULL_TIMEOUT_SECONDS)
        (observed,) = json.loads(checked(("docker", "image", "inspect", image)))

        def repository(reference):
            name = reference.partition("@")[0]
            if ":" in name.rsplit("/", 1)[-1]:
                name = name.rsplit(":", 1)[0]
            name = name.removeprefix("docker.io/").removeprefix("index.docker.io/")
            return "library/" + name if "/" not in name else name

        resolved = next((ref for ref in observed.get("RepoDigests", ()) if repository(ref) == repository(image)), None)
        if not resolved:
            raise ValueError(
                "Selected release has no pullable immutable image reference"
            )
        exported = json.loads(
            checked(
                (
                    "docker",
                    "run",
                    "--rm",
                    "--pull",
                    "never",
                    "--network",
                    "none",
                    "--entrypoint",
                    "python",
                    observed["Id"],
                    "-c",
                    "import json,pathlib,yaml; print(json.dumps(yaml.safe_load(pathlib.Path('/app/release/docker-compose.yaml').read_text())))",
                )
            )
        )
        if not isinstance(exported, dict) or not isinstance(
            exported.get("services"), dict
        ):
            raise ValueError("Selected release has no valid base Compose configuration")
        require_retired_profiles_migrated(
            exported,
            runner=runner,
            project=target.get("project", operation["stack"]),
            env_files=_env_files_for_apply(target, overlay),
        )
        path = (
            store.state_dir
            / "image-overlays"
            / (
                record_mod.check_operation_id(operation["operationId"])
                + "-compose.json"
            )
        )
        record_mod._atomic_write_json(path, exported)
        # The default state bind is also visible through the checkout mount.
        # Its relative spelling lets retained release helpers read this same
        # file without needing the new controller-state path adapter.
        relative = Path("deploy/state/controller/image-overlays") / path.name
        checkout_copy = Path(target["projectDir"]) / relative
        compose_file = str(path)
        if checkout_copy.is_file() and checkout_copy.read_bytes() == path.read_bytes():
            compose_file = str(relative)
        effective = {
            **target,
            "composeFiles": [compose_file, *files[1:]],
            "releaseComposeFile": path.name,
        }
        write_image_overlay(str(store.state_dir), operation["operationId"], resolved)
        base = engine.compose_base(
            project=target.get("project", operation["stack"]),
            project_dir=target["projectDir"],
            compose_files=effective["composeFiles"],
            env_files=_env_files_for_apply(target, overlay),
        )
        effective["services"] = [
            name
            for name in checked((*base, "config", "--services")).split()
            if name not in DEFAULT_EXCLUDED_SERVICES
            and (
                target.get("serviceSelection") == "all"
                or name in target.get("services", ())
            )
        ]
        if not effective["services"]:
            raise ValueError("Selected release configuration renders no services")
        return store.bind_release_configuration(
            operation["operationId"], target=effective, image=resolved
        )
    except engine.StageError:
        raise
    except (engine.CommandError, OSError, ValueError, KeyError, TypeError) as exc:
        raise engine.StageError(
            "release-configuration", 1, redact_text(str(exc))
        ) from exc


OPERATOR_URL_TIMEOUT_SECONDS = 30

# Deployment env keys whose non-empty presence means the installation
# configures an Omnigent release channel that an ordinary MoonMind update
# must also converge (mirrors the legacy `migrate_omnigent` success path).
OMNIGENT_CHANNEL_KEYS = ("OMNIGENT_IMAGE", "OMNIGENT_IMAGE_TAG")


def operator_urls_for_target(target: dict, *, runner, base) -> list[str]:
    """Use explicit origins or the effective Compose environment and bindings."""
    if target.get("operatorUrls"):
        return list(target["operatorUrls"])
    rendered = engine.run_command(
        runner,
        (*base, "config", "--format", "json"),
        timeout_seconds=TARGET_CONFIG_TIMEOUT_SECONDS,
    )
    # Rendered Compose contains secrets. Never attach its bytes to diagnostics.
    try:
        if int(rendered.get("exit", 0)):
            raise ValueError()
        api = json.loads(engine.command_stdout(rendered))["services"]["api"]
        public = (
            api.get("environment", {}).get("MOONMIND_PUBLIC_BASE_URL") or ""
        ).strip()
        if public:
            return [public.rstrip("/")]
        origins = []
        for binding in api.get("ports", ()):
            if int(binding.get("target", 0)) != 8000 or not binding.get("published"):
                continue
            host = binding.get("host_ip") or ""
            if not host or host == "0.0.0.0":
                host = "127.0.0.1"
            elif host == "::":
                host = "::1"
            if ":" in host:
                host = f"[{host}]"
            origins.append(f"http://{host}:{binding['published']}")
        if origins:
            return list(dict.fromkeys(origins))
    except (ValueError, KeyError, TypeError):
        # Suppress parse details because rendered Compose can contain secrets;
        # report only the generic configuration error below.
        pass
    raise RuntimeError(
        "the effective Compose configuration does not identify an operator origin"
    )


def _check_operator_origin(url, *, runner, image):
    # The managed controller has its own network namespace. A short-lived,
    # unprivileged host-network probe reaches the published host loopback,
    # rather than mistaking the controller's localhost for the operator route.
    if os.environ.get("MOONMIND_CONTROLLER_MANAGED") == "1" and urlsplit(
        url
    ).hostname in {"localhost", "127.0.0.1", "::1"}:
        result = engine.run_command(
            runner,
            (
                "docker",
                "run",
                "--rm",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--network=host",
                "--entrypoint",
                "python",
                image,
                "-c",
                Path(operator_access_mod.__file__).read_text(),
                url,
            ),
            timeout_seconds=OPERATOR_URL_TIMEOUT_SECONDS + 15,
        )
        if int(result.get("exit", 0)) or engine.command_stdout(result).strip() != "ok":
            raise RuntimeError(
                redact_text(
                    str(result.get("output") or "operator route probe unavailable")
                )
            )
        return "ok"
    return operator_access_mod.check_operator_url(url)


CONVERSION_SERVICE = "api"
CONVERSION_RESULT_PREFIX = "MOONMIND_SINGLE_USER_CONVERSION="
CONVERSION_PROBE_TIMEOUT_SECONDS = 60
# The Compose healthcheck's in-container route: it needs no operator URL and
# reaches the API that ran the conversion on its own startup.
CONVERSION_PROBE_SCRIPT = (
    "import json, urllib.error, urllib.request\n"
    "try:\n"
    "    body = urllib.request.urlopen('http://localhost:8000/healthz', timeout=30).read()\n"
    "except urllib.error.HTTPError as exc:\n"
    "    body = exc.read()\n"
    "status = json.loads(body).get('singleUserConversion')\n"
    f"print({CONVERSION_RESULT_PREFIX!r} + json.dumps(status))\n"
)


def single_user_conversion_check(runner, base, *, api_running: bool) -> dict:
    """Record the installed API's guarded conversion disposition.

    The API owns conversion and runs it on startup; the controller only
    carries the outcome into the deployment result. A refusal keeps source
    data, the serving release, and access protection, but the update has not
    installed the account-free product, so it is not reported as success.
    """
    name = "single-user-conversion"
    if not api_running:
        return {
            "name": name,
            "status": "unavailable",
            "detail": "the API is not running after apply; conversion disposition unknown",
        }
    try:
        result = engine.run_command(
            runner,
            (*base, "exec", "-T", CONVERSION_SERVICE, "python", "-c", CONVERSION_PROBE_SCRIPT),
            timeout_seconds=CONVERSION_PROBE_TIMEOUT_SECONDS,
        )
        status = None
        reported = False
        for line in engine.command_stdout(result).splitlines():
            if line.startswith(CONVERSION_RESULT_PREFIX):
                status = json.loads(line[len(CONVERSION_RESULT_PREFIX):])
                reported = True
        if int(result.get("exit", 0)) != 0 or not reported:
            raise RuntimeError(
                f"exit {result.get('exit', 0)}: "
                + redact_text(str(result.get("output", "")))[-300:]
            )
    except Exception as exc:
        return {
            "name": name,
            "status": "unavailable",
            "detail": redact_text(f"could not read the API conversion status: {exc}"),
        }
    if not isinstance(status, dict):
        return {
            "name": name,
            "status": "unavailable",
            "detail": "the installed API did not report a single-user conversion disposition",
        }
    if status.get("deferred"):
        return {
            "name": name,
            "status": "unavailable",
            "detail": (
                f"conversion deferred ({status.get('reason') or 'unknown'}); "
                "the API retries on its next start"
            ),
        }
    disposition = str(status.get("disposition") or "unknown")
    if status.get("published"):
        detail = f"{disposition} published"
        if status.get("reconciledAfter"):
            detail += (
                f"; reconciled committed conversion after {status['reconciledAfter']}"
            )
        return {"name": name, "status": "passed", "detail": detail}
    return {
        "name": name,
        "status": "failed",
        "detail": (
            f"conversion refused ({disposition}: {status.get('reasonCode') or 'unknown'}, "
            f"persons={int(status.get('personCount') or 0)}); source data, serving "
            "release and access protection preserved; account-free access stays "
            "closed until resolved (detail in the API startup log)"
        ),
    }


def read_env_file(path: str) -> dict:
    """Parse a dotenv file into a mapping without interpolation."""
    values: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as stream:
            content = stream.read()
    except OSError:
        return values
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key or not key.replace("_", "").isalnum():
            continue
        value = value.strip().strip("'\"").strip()
        values[key] = value
    return values


def _release_env_for_target(target: dict) -> str:
    """Map the deployment service's desired-state mount to the checkout."""
    project_dir = str((target or {}).get("projectDir") or "")
    if not project_dir:
        return ""
    operator_env = str(target.get("envFile") or os.path.join(project_dir, ".env"))
    configured = (
        read_env_file(operator_env).get("MOONMIND_DEPLOYMENT_DESIRED_STATE_ENV_FILE")
        or "/workspace/deployment_state/.env.deploy"
    )
    for mounted, local in (
        ("/workspace/deployment_state/", os.path.join(project_dir, "deploy", "state")),
        ("/workspace/host_project/", project_dir),
    ):
        if configured.startswith(mounted):
            return os.path.join(local, configured[len(mounted) :])
    return (
        configured
        if os.path.isabs(configured)
        else os.path.join(project_dir, configured)
    )


def omnigent_channels_for_target(target: dict) -> list:
    """Return the configured Omnigent channel keys for a deployment target."""
    explicit = (target or {}).get("envFile")
    candidates = [str(explicit)] if explicit else []
    project_dir = (target or {}).get("projectDir", "")
    if project_dir:
        candidates.append(os.path.join(str(project_dir), ".env"))
    seen: dict[str, str] = {}
    for candidate in candidates:
        for key, value in read_env_file(candidate).items():
            seen.setdefault(key, value)
    channels = [
        key for key in OMNIGENT_CHANNEL_KEYS if str(seen.get(key) or "").strip()
    ]
    # Compose supplies the documented defaults even with no .env. A rendered
    # Omnigent service therefore requires the same release convergence.
    if not channels and "omnigent" in (target.get("services") or ()):
        return list(OMNIGENT_CHANNEL_KEYS)
    return channels


def _omnigent_step_error(phase: str, exit_status: int, output: str) -> engine.CommandError:
    """Lead with the helper's final line, which states why the step failed.

    Bounded summaries keep the head of the error; the output before that line
    is Compose and traceback context.
    """
    output = redact_text(output)
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    reason = lines[-1] if lines else "no output"
    return engine.CommandError(
        f"omnigent-{phase}", exit_status, f"{reason}\n{output[-2000:]}"
    )


def _controller_state_bind(store, runner) -> dict:
    """Use the daemon's observed state bind when launching release helpers."""
    source = str(store.state_dir.resolve())
    if os.environ.get("MOONMIND_CONTROLLER_MANAGED") == "1":
        observed = engine.run_command(
            runner,
            (
                "docker",
                "inspect",
                "--format",
                "{{json .Mounts}}",
                os.environ["HOSTNAME"],
            ),
            timeout_seconds=LEGACY_PROBE_TIMEOUT_SECONDS,
        )
        if int(observed.get("exit", 0)):
            raise ValueError("Controller state mount could not be observed")
        candidates = []
        for mount in json.loads(engine.command_stdout(observed)):
            destination = Path(mount["Destination"])
            if mount.get("Type") == "bind" and store.state_dir.is_relative_to(
                destination
            ):
                candidates.append((destination, mount["Source"]))
        if not candidates:
            raise ValueError("Controller state has no observed host bind")
        destination, host_source = max(candidates, key=lambda pair: len(pair[0].parts))
        host = Path(mounts.daemon_visible_host_path(host_source))
        source = str(host / store.state_dir.relative_to(destination))
    return {
        "type": "bind",
        "source": source,
        "target": "/workspace/deployment_state/controller",
        "bind": {"create_host_path": False},
    }


def run_omnigent_step(
    store: record_mod.OperationStore,
    operation: dict,
    *,
    runner,
    overlay: str,
    phase: str,
    selected_revision: int | None = None,
    helper_image: str | None = None,
    required_capability: str | tuple[str, ...] | None = None,
) -> dict:
    """Delegate one release step to the selected image, never a full updater.

    The controller retains stack ownership while the existing app-side
    release helpers resolve images or converge catalog/policy state. A
    one-off runs without dependencies and cannot enter the legacy updater.
    """
    target = operation.get("target") or {}
    operation_id = record_mod.check_operation_id(operation["operationId"])
    project = target.get("project", operation.get("stack"))
    # A timed-out compose client can leave its one-off alive. Observe that
    # exact operation/project before any retry launches another process.
    active = engine.run_command(
        runner,
        (
            "docker",
            "ps",
            "--filter",
            f"label={OMNIGENT_OPERATION_LABEL}={operation_id}",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--format",
            "{{.ID}}",
        ),
        timeout_seconds=LEGACY_PROBE_TIMEOUT_SECONDS,
    )
    if int(active.get("exit", 0)) != 0 or str(active.get("output") or "").strip():
        raise LegacyWriterUnknown(
            "Omnigent release step is still running or its ownership is unverified"
        )
    helper_config = os.path.join(
        str(store.state_dir), "image-overlays", f"{operation_id}-omnigent.json"
    )
    volumes = ["/var/run/docker.sock:/var/run/docker.sock:ro"]
    helper_environment = {
        "DOCKER_HOST": "unix:///var/run/docker.sock",
        "SYSTEM_DOCKER_HOST": "unix:///var/run/docker.sock",
    }
    if target.get("releaseComposeFile"):
        volumes.append(_controller_state_bind(store, runner))
        helper_environment["MOONMIND_CONTROLLER_STATE_DIR"] = volumes[-1]["target"]
    record_mod._atomic_write_json(
        Path(helper_config),
        {
            "services": {
                LEGACY_CONTROL_SERVICE: {
                    "image": helper_image or selected_image(operation),
                    "user": "0:0",
                    "environment": helper_environment,
                    "volumes": volumes,
                }
            }
        },
    )
    base = engine.compose_base(
        project=target.get("project", operation.get("stack")),
        project_dir=target.get("projectDir", ""),
        compose_files=(
            *target.get("composeFiles", ("docker-compose.yaml",)),
            helper_config,
        ),
        env_files=_env_files_for_apply(target, overlay),
    )
    request = {
        "operationId": operation_id,
        # Retained controllers use this submitted identity for the same job.
        "moonmindImage": operation["desired"]["image"],
        "resolvedMoonmindImage": selected_image(operation),
        "target": target,
        "controllerCapabilities": list(CONTROLLER_CAPABILITIES),
    }
    if selected_revision is not None:
        request["selectedRevision"] = selected_revision
    command = (
        "-m", "moonmind.workflows.skills.deployment_release",
        f"--omnigent-{phase}", json.dumps(request, sort_keys=True),
    )
    if phase in CAPABILITY_STEPS:
        # The installed source is retained for rollback to a target predating
        # this helper. Capability absence is distinct from an execution error;
        # only absence permits falling back to the staged target.
        function, argument = CAPABILITY_STEPS[phase]
        command = (
            "-c",
            (
                "import asyncio,importlib.util,json,os,sys,traceback\n"
                "try:\n"
                "    r=__import__('moonmind.workflows.skills.deployment_release', "
                f"fromlist=['{function}']) if importlib.util.find_spec('moonmind') else None\n"
                f"    f=getattr(r,'{function}',None)\n"
                + "".join(
                    f"    if not getattr(r, {attribute!r}, False): f=None\n"
                    for capability, attribute in (
                        ("journal-consumer-topology", "JOURNAL_CONSUMER_TOPOLOGY_SUPPORTED"),
                        ("compose-owned-controller", "COMPOSE_OWNED_CONTROLLER_SUPPORTED"),
                    )
                    if capability in (
                        (required_capability,) if isinstance(required_capability, str)
                        else (required_capability or ())
                    )
                )
                + "    code=asyncio.run(f(sys.argv[1],json.loads(sys.argv[2]))) "
                "if f else (print('MOONMIND_OMNIGENT_RESULT='+json.dumps({'status':'unsupported'})) or 0)\n"
                "except BaseException:\n"
                "    traceback.print_exc()\n"
                "    code=1\n"
                # asyncio.run has awaited coroutine, task and executor cleanup.
                # Native interpreter finalizers must not strand this completed
                # one-off and make the next step's ownership probe fail.
                "try:\n"
                "    sys.stdout.flush()\n"
                "    sys.stderr.flush()\n"
                "finally:\n"
                "    os._exit(code)\n"
            ),
            argument,
            json.dumps(request, sort_keys=True),
        )
    store.record_omnigent_step(operation_id, phase)
    try:
        result = engine.run_command(
            runner,
            (
                *base,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                "--pull",
                "always" if phase in ("controller-handoff", "select") else "never",
                # Layer progress would fill the bounded diagnostic tail.
                "--quiet-pull",
                "--label",
                f"{OMNIGENT_OPERATION_LABEL}={operation_id}",
                "--entrypoint",
                "python",
                LEGACY_CONTROL_SERVICE,
                *command,
            ),
            timeout_seconds=(
                engine.MAX_COMMAND_TIMEOUT_SECONDS
                if phase == "storage-prepare"
                else OMNIGENT_STEP_TIMEOUT_SECONDS
            ),
        )
    except engine.CommandError as exc:
        raise _omnigent_step_error(phase, exc.exit_status, exc.output) from exc
    finally:
        store.record_omnigent_step(operation_id, None)
    output = str(result.get("output") or "")
    if int(result.get("exit", 0)) != 0:
        raise _omnigent_step_error(phase, int(result.get("exit", 1)), output)
    for line in reversed(output.splitlines()):
        if line.startswith(OMNIGENT_RESULT_PREFIX):
            receipt = json.loads(line[len(OMNIGENT_RESULT_PREFIX) :])
            if isinstance(receipt, dict):
                return receipt
    raise ValueError(f"Omnigent {phase} returned no release receipt")


def prepare_controller_storage(store, operation, *, runner, overlay, observe=False):
    """Use the existing release owner for a verified storage-volume transition."""
    if "minio" not in (operation.get("target") or {}).get("services", ()):
        return {"status": "skipped"}
    current = store.load(operation["operationId"])
    journals = current.get("journalTransition") or {}
    previous = current.get("storageTransition") or {}
    try:
        installed_controller = json.loads((store.state_dir / "controller-image.json").read_text())
    except (OSError, ValueError, AttributeError):
        installed_controller = {}
    # The installed controller's data owner also handles rollback: an older
    # target helper must not restore serial copying and discard resumability.
    candidates = list(
        dict.fromkeys(
            filter(
                None,
                [
                    (
                        installed_controller.get("pinned")
                        if installed_controller.get("verified")
                        else None
                    ),
                    selected_image(operation),
                    previous.get("helperImage"),
                    journals.get("helperImage"),
                    *journals.get("sourceImages", ()),
                ],
            )
        )
    )
    for helper_image in candidates:
        receipt = run_omnigent_step(
            store, operation, runner=runner, overlay=overlay,
            phase="storage-observe" if observe else "storage-prepare", helper_image=helper_image,
        )
        if receipt.get("status") == "unsupported":
            continue
        if receipt.get("status") not in ("skipped", "prepared"):
            raise ValueError("storage cutover returned no verified receipt")
        store.record_storage_transition(operation["operationId"], {
            "helperImage": helper_image, "observation" if observe else "receipt": receipt,
        })
        return receipt
    raise ValueError("No available release helper can verify storage cutover")


def _journal_consumer(service, config):
    """Use the declared ownership label, with an unlabeled-release fallback."""
    label = (config.get("labels") or {}).get(JOURNAL_CONSUMER_LABEL)
    if label is not None:
        return label == "true"
    return service in JOURNAL_CONSUMER_SERVICES or (
        (config.get("environment") or {}).get("TEMPORAL_WORKER_FLEET")
        in ("agent_runtime", "artifacts")
    )


def observe_journal_transition(store, operation, *, runner, overlay):
    """Persist installed provenance separately from the target recovery set.

    The target inventory is the complete rendered Compose model, not just the
    requested subset. A rename may remove installed service names, but it may
    not omit a target consumer or an installed consumer still in that model.
    """
    operation_id = operation["operationId"]
    target = operation.get("target") or {}
    state = store.load(operation_id).get("journalTransition") or {}
    if "targetConsumerServices" in state:
        return state
    base = engine.compose_base(
        project=target.get("project", operation.get("stack")),
        project_dir=target.get("projectDir", ""),
        compose_files=tuple(target.get("composeFiles", ("docker-compose.yaml",))),
        env_files=_env_files_for_apply(target, overlay),
    )
    rendered = engine.run_command(
        runner,
        (*base, "config", "--format", "json"),
        timeout_seconds=TARGET_CONFIG_TIMEOUT_SECONDS,
    )
    # The full model includes secrets; neither bytes nor parse errors belong
    # in operation diagnostics.
    try:
        definitions = json.loads(engine.command_stdout(rendered))["services"]
        if int(rendered.get("exit", 0)) or not isinstance(definitions, dict):
            raise ValueError()
        target_consumers = {
            name
            for name, definition in definitions.items()
            if _journal_consumer(name, definition)
        }
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ValueError(
            "Target journal consumer configuration is unavailable"
        ) from None
    listed = engine.run_command(
        runner,
        (
            "docker",
            "ps",
            "--all",
            "--quiet",
            "--filter",
            f"label=com.docker.compose.project={target.get('project', operation.get('stack'))}",
        ),
        timeout_seconds=30,
    )
    if int(listed.get("exit", 0)) != 0:
        raise engine.ApplyError(
            "journal-consumer-observation", 1, "Docker consumers unavailable"
        )
    identifiers = engine.command_stdout(listed).split()
    rows = []
    if identifiers:
        inspected = engine.run_command(
            runner,
            (
                "docker",
                "inspect",
                "--format",
                JOURNAL_CONSUMER_INSPECT_FORMAT,
                *identifiers,
            ),
            timeout_seconds=30,
        )
        if int(inspected.get("exit", 0)) != 0:
            raise engine.ApplyError(
                "journal-consumer-observation", 1, "Docker consumer images unavailable"
            )
        rows = [
            json.loads(line) for line in engine.command_stdout(inspected).splitlines()
        ]
        if len(rows) != len(identifiers) or any(
            not isinstance(row, dict) for row in rows
        ):
            raise ValueError("Journal consumer inventory is incomplete")
    images, installed = list(state.get("sourceImages") or ()), set()
    persistent = set()
    labeled = any(
        JOURNAL_CONSUMER_LABEL in (item.get("labels") or {})
        for item in definitions.values()
    )
    for row in rows:
        config = row.get("Config") or {}
        labels = config.get("Labels") or {}
        environment = dict(
            item.split("=", 1) for item in config.get("Env", ()) if "=" in item
        )
        service = labels.get("com.docker.compose.service")
        labeled = labeled or labels.get(JOURNAL_CONSUMER_LABEL) is not None
        if not _journal_consumer(
            service, {"labels": labels, "environment": environment}
        ):
            continue
        if labels.get("com.docker.compose.project") != target.get(
            "project", operation.get("stack")
        ):
            raise ValueError("Journal consumer inventory escaped the selected project")
        if not row.get("Image") or not service:
            raise ValueError("Installed journal consumer image is unavailable")
        images.append(row["Image"])
        installed.add(service)
        if str(labels.get("com.docker.compose.oneoff", "")).lower() != "true":
            persistent.add(service)
    selected = set(target.get("services") or ())
    if not selected.intersection(target_consumers | installed) and not (
        installed - definitions.keys()
    ):
        return {}
    if target_consumers - selected or (installed & definitions.keys()) - selected:
        raise ValueError(
            "Journal writers and sweepers must be selected together for recreation"
        )
    if installed and not target_consumers:
        raise ValueError(
            "Selected release has no target journal consumers for recovery"
        )
    # A service may remain selected while relinquishing journal ownership.
    # Its installed container was fenced, so recover its other responsibilities
    # too. Removed services and source one-offs are never restarted this way.
    recovery_services = target_consumers | (persistent & definitions.keys())
    state = {
        **state,
        "sourceImages": list(dict.fromkeys(images)),
        "installedConsumerServices": sorted(installed),
        "targetConsumerServices": sorted(target_consumers),
        "recoveryServices": sorted(recovery_services),
        # Older controllers understand this field during post-install handoff.
        "consumerServices": sorted(recovery_services),
        "requiresTopologySupport": labeled or installed != target_consumers,
    }
    store.record_journal_transition(operation_id, state)
    return state


def prepare_controller_journals(store, operation, *, runner, overlay, compact=True):
    """Prepare active data using installed-image provenance, under stack ownership."""
    operation_id = operation["operationId"]
    target = operation.get("target") or {}
    state = observe_journal_transition(store, operation, runner=runner, overlay=overlay)
    if not state:
        return {"status": "skipped"}
    if compact:
        base = engine.compose_base(
            project=target.get("project", operation.get("stack")),
            project_dir=target.get("projectDir", ""),
            compose_files=tuple(target.get("composeFiles", ("docker-compose.yaml",))),
            env_files=_env_files_for_apply(target, overlay),
        )
        engine.ensure_journal_storage(runner, base, tuple(target.get("services") or ()))
    # Bootstrap already records the concrete privileged image it verified.
    # Keeping this provenance usable also covers a second rollback after all
    # installed workers have returned to a release predating the helper.
    try:
        controller_image = json.loads((store.state_dir / "controller-image.json").read_text())
    except (OSError, ValueError):
        controller_image = {}
    candidates = list(dict.fromkeys(filter(None, [
        state.get("helperImage"), *state["sourceImages"], selected_image(operation),
        controller_image.get("pinned") if controller_image.get("verified") else None,
    ])))
    for helper_image in candidates:
        receipt = run_omnigent_step(
            store,
            operation,
            runner=runner,
            overlay=overlay,
            phase="journal-prepare" if compact else "journal-quiesce",
            helper_image=helper_image,
            required_capability=(
                "journal-consumer-topology"
                if state.get("requiresTopologySupport")
                else None
            ),
        )
        if receipt.get("status") == "unsupported":
            continue
        expected = "prepared" if compact else "quiesced"
        if receipt.get("status") != expected:
            raise ValueError(f"Journal transition returned no {expected} receipt")
        store.record_journal_transition(operation_id, {"helperImage": helper_image, "receipt": receipt})
        return receipt
    raise ValueError("No installed or staged image can prepare the active recovery journals")


def resume_journal_consumers(store, operation, *, runner, overlay) -> None:
    """Recreate fenced writers and sweepers on the release this apply selected.

    Called only after quiescence, when no automatic retry follows. Every
    consumer service then runs one release over the compacted journals, as a
    successful apply would leave them; stopped one-offs are not restarted.
    """
    target = operation.get("target") or {}
    state = store.load(operation["operationId"]).get("journalTransition") or {}
    selected = set(target.get("services") or ())
    services = sorted(
        set(
            state.get(
                "recoveryServices",
                state.get(
                    "targetConsumerServices",
                    state.get("consumerServices") or JOURNAL_CONSUMER_SERVICES,
                ),
            )
        )
        & selected
    )
    if not services:
        return
    base = engine.compose_base(
        project=target.get("project", operation.get("stack")),
        project_dir=target.get("projectDir", ""),
        compose_files=tuple(target.get("composeFiles", ("docker-compose.yaml",))),
        env_files=_env_files_for_apply(target, overlay),
    )
    result = engine.run_command(runner, (
        *base, "up", "-d", "--no-deps", "--pull", "never", "--no-build", "--wait",
        *services,
    ), timeout_seconds=engine.UP_TIMEOUT_SECONDS)
    if int(result.get("exit", 0)) != 0:
        raise engine.ApplyError(
            "journal-consumer-recovery", int(result.get("exit", 1)),
            redact_text(engine.tail_text(str(result.get("output", "")))),
        )


def _temporal_worker_images(runner, project: str, image: str) -> tuple[list, list]:
    """Running Temporal worker services on ``image`` and on any other image."""
    listed = engine.run_command(runner, (
        "docker", "ps", "--quiet", "--filter",
        f"label=com.docker.compose.project={project}",
    ), timeout_seconds=LEGACY_PROBE_TIMEOUT_SECONDS)
    identifiers = engine.command_stdout(listed).split()
    if not identifiers:
        return [], []
    inspected = engine.run_command(runner, (
        "docker", "inspect", "--format", TEMPORAL_WORKER_INSPECT_FORMAT, *identifiers,
    ), timeout_seconds=LEGACY_PROBE_TIMEOUT_SECONDS)
    rows = [json.loads(line) for line in engine.command_stdout(inspected).splitlines() if line.strip()]
    if len(rows) != len(identifiers):
        raise ValueError("Temporal worker inventory is incomplete")
    selected = engine.command_stdout(engine.run_command(runner, (
        "docker", "image", "inspect", "--format", "{{.Id}}", image,
    ), timeout_seconds=LEGACY_PROBE_TIMEOUT_SECONDS)).strip()
    current, other = [], []
    for row in rows:
        if row.get("Worker") is not True or str(row.get("OneOff")).lower() == "true":
            continue
        (current if row.get("Image") == selected else other).append(str(row.get("Service")))
    return sorted(set(current)), sorted(set(other))


def require_routing_floor(store, operation, *, runner, overlay) -> None:
    """After the cutover, refuse an image that would revive versioned routing.

    Older images start versioned workers whose startup promotes their own
    Worker Deployment version, silently undoing the cutover. The staged image
    proves it is not one of them before any container changes.
    """
    completed = store.routing_cutover(
        stack=operation.get("stack"), statuses=("completed", "attention")
    )
    if completed is None:
        return
    try:
        receipt = run_omnigent_step(
            store, operation, runner=runner, overlay=overlay,
            phase="routing-cutover-probe",
        )
    except Exception as exc:
        raise engine.ApplyError(
            "routing-floor", 1, redact_text(f"{exc} {getattr(exc, 'output', '')}")
        ) from exc
    if receipt.get("status") != "supported":
        raise engine.ApplyError(
            "routing-floor", 1,
            f"operation {completed['operationId']} moved Temporal routing to "
            "ordinary unversioned workers; the selected image still runs "
            "Worker Deployment routing writers and cannot be installed",
        )


def converge_routing_cutover(store, operation, *, runner, overlay) -> dict | None:
    """Move an installation off Worker Deployment routing exactly once.

    Runs after the selected release's workers are polling and before the
    operation is confirmed, so a lost controller resumes the same operation
    and the step rereads actual routing. Returns the verification check, or
    ``None`` when this operation installed no ordinary workers to route to.
    Temporal problems never fail the container apply; after bounded retries
    they leave the cutover pending and the operation partially verified.
    """
    operation_id = operation["operationId"]
    completed = store.routing_cutover(stack=operation.get("stack"))
    if completed is not None:
        return {
            "name": ROUTING_CUTOVER_CHECK,
            "status": "passed",
            "detail": (
                f"completed by operation {completed['operationId']}; "
                "routing is not changed again"
            ),
        }
    for attempt in range(1, ROUTING_CUTOVER_ATTEMPTS + 1):
        state = _attempt_routing_cutover(
            store, operation, runner=runner, overlay=overlay
        )
        if state is None:
            return None
        state = dict(state, attempts=attempt)
        state["detail"] = redact_text(str(state.get("detail") or ""))[-2000:]
        store.record_routing_cutover(operation_id, state)
        # Another attempt cannot change a worker left on an older image.
        if state.get("status") != "pending" or state.get("outcome") == "legacy_writers":
            break
        if attempt < ROUTING_CUTOVER_ATTEMPTS:
            time.sleep(ROUTING_CUTOVER_RETRY_SECONDS)
    return {"name": ROUTING_CUTOVER_CHECK, **_routing_cutover_check(state)}


def _attempt_routing_cutover(store, operation, *, runner, overlay) -> dict | None:
    """One cutover attempt's receipt; ``None`` when no ordinary workers run."""
    target = operation.get("target") or {}
    try:
        current, other = _temporal_worker_images(
            runner, target.get("project", operation.get("stack")),
            selected_image(operation),
        )
    except Exception as exc:  # noqa: BLE001 - recorded as an unverified outcome
        return {"status": "pending", "outcome": "writers_unobserved",
                "detail": f"Temporal worker containers could not be observed: {exc}"}
    if not current:
        return None
    if other:
        # A worker left on an older image can still promote its own
        # version and undo the transition.
        return {"status": "pending", "outcome": "legacy_writers",
                "detail": "workers still run an older image: " + ", ".join(other)}
    try:
        state = run_omnigent_step(
            store, operation, runner=runner, overlay=overlay,
            phase="routing-cutover-apply",
        )
    except Exception as exc:  # noqa: BLE001 - recorded as an unverified outcome
        return {"status": "pending", "outcome": "step_failed",
                "detail": f"{exc} {getattr(exc, 'output', '')}".strip()}
    if state.get("status") == "unsupported":
        # The selected release still runs versioned workers itself.
        return None
    return state


def _routing_cutover_check(state: dict) -> dict:
    status = state.get("status")
    outcome = state.get("outcome", "")
    if status == "completed":
        retired = state.get("retiredCanariesCount", len(state.get("retiredCanaries") or ()))
        return {"status": "passed",
                "detail": f"{outcome}; ordinary workers are current"
                + (f"; retired {retired} release canaries" if retired else "")}
    if status == "attention":
        pinned = [item.get("workflowId") for item in state.get("preservedPinned") or ()]
        unknown = [item.get("workflowId") for item in state.get("unknownExecutions") or ()]
        detail = "ordinary workers are current"
        if pinned:
            detail += (
                f"; {state.get('preservedPinnedCount', len(pinned))} pinned executions "
                f"preserved on their old version ({', '.join(pinned)}); move each "
                "with `temporal workflow update-options --versioning-override-behavior "
                "auto_upgrade` or let it finish, then update again"
            )
        if unknown:
            detail += (
                f"; {state.get('unknownExecutionsCount', len(unknown))} executions "
                f"could not be observed ({', '.join(unknown)})"
            )
        return {"status": "failed", "detail": detail}
    unavailable = outcome in ("observation_unavailable", "writers_unobserved", "step_failed")
    return {"status": "unavailable" if unavailable else "failed",
            "detail": f"cutover pending ({outcome}): {state.get('detail', '')}"}


def hand_off_to_requested_controller(store, operation, *, runner, overlay) -> None:
    """Let the controller the requested release ships apply it.

    A release can need controller behavior the installed controller predates,
    as the unversioned routing cutover did. The requested image's one-off
    replaces a controller running other code; the replacement resumes the
    operation. A selected storage transition completes first so rollback
    cannot hand unverified volume selection to an older controller.
    Any other answer leaves this controller applying: ``current``,
    ``unsupported`` from a target predating handoff (a rollback), or
    ``unavailable`` with the reason kept on the operation.
    """
    operation_id = operation["operationId"]
    current = store.load(operation_id)
    needs_topology_support = (current.get("journalTransition") or {}).get(
        "requiresTopologySupport"
    ) and not current.get("installed")
    required = ["journal-consumer-topology"] if needs_topology_support else []
    try:
        identity = json.loads((store.state_dir / "controller-identity.json").read_text())
    except FileNotFoundError:
        identity = {}
    # Old controller releases use --remove-orphans and select every service:
    # never hand them ownership of the same project that contains themselves.
    if identity.get("project") and identity.get("project") == identity.get("targetProject"):
        required.append("compose-owned-controller")
    # A capable requested controller may take over before apply as usual. An
    # older rollback controller must not own fencing/recovery across a rename;
    # the one-off checks support before invoking its handoff function.
    try:
        receipt = run_omnigent_step(
            store,
            operation,
            runner=runner,
            overlay=overlay,
            phase="controller-handoff",
            required_capability=(
                required[0] if len(required) == 1 else tuple(required) or None
            ),
        )
    except Exception as exc:  # noqa: BLE001 - the running controller still applies
        receipt = {
            "status": "unavailable",
            "reason": redact_text(f"{exc} {getattr(exc, 'output', '')}")[-1000:],
        }
    marker = store.load(operation_id).get("controllerHandoff") or {}
    if receipt.get("status") == "unavailable":
        store.record_controller_handoff(
            operation_id, {**marker, "unavailable": str(receipt.get("reason") or "")}
        )
    elif receipt.get("status") == "current" and marker and not marker.get("confirmedAt"):
        store.record_controller_handoff(
            operation_id, {**marker, "confirmedAt": record_mod._utc_now()}
        )


def _operation_project(operation: dict) -> str:
    """The Compose project an operation targets; operation IDs are caller-supplied."""
    return str((operation.get("target") or {}).get("project") or operation.get("stack"))


def require_previous_oneoffs_exited(store, operation, *, runner) -> None:
    """Refuse to start beside a release one-off a previous owner launched.

    A handoff or an interrupted controller can leave its operation's one-off
    running; only an observation that none runs admits this owner's writes.
    """
    operation_id = operation["operationId"]
    try:
        running = _observed_stdout(runner, (
            "docker", "ps",
            "--filter", f"label=com.docker.compose.project={_operation_project(operation)}",
            "--filter", f"label={OMNIGENT_OPERATION_LABEL}={operation_id}",
            "--format", "{{.ID}}",
        )).split()
    except (engine.CommandError, OSError) as exc:
        detail = f"a previous owner's release step could not be observed: {exc}"
    else:
        if not running:
            return
        detail = (
            "a previous owner's release step is still running "
            f"({', '.join(running)}); no writer starts beside it"
        )
    store.record_attempt_error(operation_id, error=redact_text(detail))
    raise engine.StageError("previous-owner", 1, redact_text(detail))


def unresolved_resource_activation(store, stack):
    """Do not supersede an uncertain pointer mutation with a normal update."""
    resource = [op for op in store.list_terminal(stack=stack)
                if op.get("target", {}).get("resourceActivation")]
    latest = max(resource, key=lambda op: op.get("createdAt", ""), default={})
    return latest.get("status") == "failed" and latest.get("resourceActivationUnverified") is True


def production_resource_activation(store, stack, request):
    """Use the controller's last confirmed release configuration, not a checkout refresh."""
    baseline = next((op for op in reversed(store.list_terminal(stack=stack))
        if (op.get("installed") or {}).get("image") and not op.get("target", {}).get("resourceActivation")), None)
    if baseline is None:
        raise resource_activation_mod.ActivationRefused("No confirmed deployment release")
    target = baseline["target"]
    project = target.get("project")
    if project != os.environ.get(TARGET_PROJECT_ENV) or target.get("projectDir") != os.environ.get(TARGET_REPO_ENV):
        raise resource_activation_mod.ActivationRefused("Deployment identity cannot be verified")
    overlay = store.state_dir / "image-overlays" / (baseline["operationId"] + ".env")
    if not overlay.is_file():
        raise resource_activation_mod.ActivationRefused("Confirmed release environment is unavailable")
    base = engine.compose_base(project=project, project_dir=target["projectDir"],
        compose_files=target["composeFiles"], env_files=_env_files_for_apply(target, str(overlay)))
    return baseline, resource_activation_mod.DockerActivation(engine.subprocess_runner(), base, project, baseline["installed"]["image"], request)


def _apply_resource_activation(store, operation, *, activation=None):
    operation_id = operation["operationId"]
    scope = operation["target"]["resourceActivation"]
    try:
        if activation is None:
            baseline, activation = production_resource_activation(store, operation["stack"], scope["request"])
            if baseline["operationId"] != scope["baselineOperationId"]:
                raise resource_activation_mod.ActivationRefused("Deployment release changed after admission")
        store.mark_stage(operation_id, stage="applying")
        resource_activation_mod.apply(activation, scope["admitted"])
        store.confirm_installed(operation_id, image=operation["desired"]["image"], verification_pending=True)
        store.record_verification(operation_id, name="resource-activation", status="passed", detail="Both consumers read back the admitted package in the existing app release")
        store.record_verification(operation_id, name="managed-smoke", status="unavailable", detail="Run the approved managed container job against the exact private image to qualify it")
        return store.finish_verification(operation_id, complete=False)
    except resource_activation_mod.ActivationRefused as exc:
        uncertain = isinstance(exc, resource_activation_mod.ActivationUnverified) or (
            (operation.get("status") == "applying" or operation.get("resourceActivationUnverified"))
            and not isinstance(exc, resource_activation_mod.ActivationRestored)
        )
        reason = (
            "Activation failed; previous package restored"
            if isinstance(exc, resource_activation_mod.ActivationRestored) else
            "Resource activation failed; inspect before retry"
        )
        return store.fail_resource_activation(operation_id, reason=reason, unverified=uncertain)
    except Exception:  # noqa: BLE001 - unknown mutation effects stay blocked
        return store.fail_resource_activation(operation_id, reason="Resource activation observation or apply failed; inspect before retry", unverified=True)


def production_apply(
    store: record_mod.OperationStore,
    operation: dict,
    *,
    dispatch_probe: Callable[[], bool | None] | None = None,
    omnigent_migrator: Callable[[dict], Any] | None = None,
    omnigent_selector: Callable[[dict], Any] | None = None,
) -> dict:
    """Default applier: stage images, apply, verify, and record the result."""
    target = operation.get("target") or {}
    if target.get("resourceActivation"):
        return _apply_resource_activation(store, operation)
    if unresolved_resource_activation(store, operation["stack"]):
        # Restart recovery and explicit Retry use this same production path.
        store.record_attempt_error(operation["operationId"], error="Previous resource activation must be reconciled")
        raise engine.ApplyError("resource-activation", 1, "Previous resource activation must be reconciled")
    project = target.get("project", operation.get("stack"))
    if "controller" in application_services(target):
        raise engine.SelfReplacementError("Controller cannot be selected for application apply")
    checks = engine.pre_apply_checks(
        config_valid=bool(target.get("projectDir") and target.get("composeFiles")),
        storage_ok=True,
        access_preserved=True,
        old_service_health={},
    )
    if not checks["admitted"]:
        store.record_attempt_error(
            operation["operationId"], error="; ".join(checks["problems"])
        )
        return {"status": "refused", "problems": checks["problems"]}
    runner = engine.subprocess_runner()
    require_previous_oneoffs_exited(store, operation, runner=runner)
    store.mark_stage(operation["operationId"], stage="staged")
    overlay = write_image_overlay(
        str(store.state_dir), operation["operationId"], selected_image(operation)
    )
    if operation.get("installed") is None:
        try:
            operation = prepare_release_configuration(
                store, operation, runner=runner, overlay=overlay
            )
        except engine.StageError as exc:
            store.record_attempt_error(
                operation["operationId"], error=f"release configuration staging failed: {exc} {exc.output}"
            )
            raise
        target = operation["target"]
        project = target.get("project", operation.get("stack"))
    storage_selected = "minio" in target.get("services", ())
    if (
        os.environ.get("MOONMIND_CONTROLLER_MANAGED") == "1"
        and operation.get("installed") is None
    ):
        try:
            observe_journal_transition(store, operation, runner=runner, overlay=overlay)
        except Exception as exc:
            # This read-only preflight precedes engine.apply's error handler.
            # Record it here so the bounded retry owner can return a failed,
            # retryable operation rather than leaving an unrecorded staged one.
            detail = redact_text(f"{exc} {getattr(exc, 'output', '')}").strip()
            store.record_attempt_error(
                operation["operationId"], error=f"journal observation failed: {detail}"
            )
            raise engine.ApplyError("journal-consumer-observation", 1, detail) from exc
    if os.environ.get("MOONMIND_CONTROLLER_MANAGED") == "1" and (
        not storage_selected or operation.get("installed") is not None
    ):
        hand_off_to_requested_controller(store, operation, runner=runner, overlay=overlay)
    channels = omnigent_channels_for_target(target)
    selection = store.load(operation["operationId"]).get("omnigentSelection") or {}
    if channels and not selection:
        try:
            selection = (
                omnigent_selector(operation)
                if omnigent_selector is not None
                else run_omnigent_step(
                    store, operation, runner=runner, overlay=overlay, phase="select"
                )
            )
            if not isinstance(selection, dict) or selection.get("status") == "failed":
                raise ValueError(f"invalid Omnigent selection receipt: {selection!r}")
            if selection.get("status") != "skipped" and not isinstance(
                selection.get("revision"), int
            ):
                raise ValueError("Omnigent selection did not record a revision")
            store.record_omnigent_selection(operation["operationId"], selection)
        except Exception as exc:
            detail = f"Omnigent selection failed: {exc} {getattr(exc, 'output', '')}"
            store.record_attempt_error(
                operation["operationId"], error=redact_text(detail)
            )
            raise engine.StageError("omnigent-select", 1, redact_text(detail)) from exc
    if channels and omnigent_migrator is None:

        def omnigent_migrator(summary):
            return run_omnigent_step(
                store,
                operation,
                runner=runner,
                overlay=overlay,
                phase="migrate",
                selected_revision=selection.get("revision"),
            )

    env_files = _env_files_for_apply(target, overlay)

    if operation.get("installed") is not None:
        return _finish_installed_verification(
            store, operation, runner=runner, project=project,
            env_files=env_files, overlay=overlay, outcome=None,
            dispatch_probe=dispatch_probe, omnigent_migrator=omnigent_migrator,
        )

    def before_compose():
        require_routing_floor(store, operation, runner=runner, overlay=overlay)
        try:
            # Fence and copy before journal preparation can start a newly
            # declared store. Compaction then reads the verified destination.
            prepare_controller_storage(store, operation, runner=runner, overlay=overlay)
        except Exception as exc:
            raise engine.ApplyError(
                "storage-prepare", 1,
                redact_text(f"{exc} {getattr(exc, 'output', '')}"),
            ) from exc
        # Complete a reverse copy before handing rollback to a controller
        # predating storage cutover. Its first apply then sees the verified
        # source-format volume, including writes made after forward cutover.
        if os.environ.get("MOONMIND_CONTROLLER_MANAGED") == "1" and storage_selected:
            hand_off_to_requested_controller(store, operation, runner=runner, overlay=overlay)
        try:
            return prepare_controller_journals(
                store, operation, runner=runner, overlay=overlay
            )
        except Exception as exc:
            raise engine.ApplyError(
                "journal-prepare", 1,
                redact_text(f"{exc} {getattr(exc, 'output', '')}"),
            ) from exc

    try:
        outcome = engine.apply(
            runner,
            project=project,
            project_dir=target.get("projectDir", ""),
            compose_files=tuple(target.get("composeFiles", ("docker-compose.yaml",))),
            services=application_services(target),
            images=(selected_image(operation),),
            env_files=env_files,
            before_compose=before_compose,
            own_service="controller",
        )
    except engine.StageError as exc:
        store.record_attempt_error(
            operation["operationId"], error=f"staging failed: {exc} {exc.output}"
        )
        raise
    except engine.ApplyError as exc:
        recorded = store.record_attempt_error(
            operation["operationId"], error=f"apply failed: {exc} {exc.output}"
        )
        # Compose can recreate only part of the fleet before failing. Never
        # resume an old reader beside a new chunk writer: stop every writer and
        # sweeper. A retry recompacts and recreates them; when none follows,
        # recreate their services on this release so launches keep a worker.
        if recorded.get("journalTransition"):
            step = "quiescence"
            try:
                prepare_controller_journals(
                    store, operation, runner=runner, overlay=overlay, compact=False
                )
                if recorded.get("autoAttemptsExhausted"):
                    step = "recovery"
                    resume_journal_consumers(
                        store, operation, runner=runner, overlay=overlay
                    )
            except Exception as cleanup:  # noqa: BLE001 - preserve the original apply error
                with contextlib.suppress(OSError):
                    store.note_reporting_failure(
                        operation["operationId"], error=redact_text(
                            f"journal consumer {step} after failed apply: {cleanup} "
                            f"{getattr(cleanup, 'output', '')}"
                        ),
                    )
        raise
    store.confirm_installed(
        operation["operationId"], image=selected_image(operation),
        verification_pending=True,
    )
    if os.environ.get("MOONMIND_CONTROLLER_MANAGED") == "1":
        current = store.load(operation["operationId"])
        if (current.get("journalTransition") or {}).get("requiresTopologySupport"):
            hand_off_to_requested_controller(
                store, current, runner=runner, overlay=overlay
            )
    return _finish_installed_verification(
        store, operation, runner=runner, project=project,
        env_files=env_files, overlay=overlay, outcome=outcome,
        dispatch_probe=dispatch_probe, omnigent_migrator=omnigent_migrator,
    )


def _finish_installed_verification(
    store, operation, *, runner, project, env_files, overlay, outcome,
    dispatch_probe, omnigent_migrator,
) -> dict:
    """Resume only verification once the operation has confirmed its apply."""
    verification = _verify_applied_release(
        store,
        operation,
        runner=runner,
        project=project,
        env_files=env_files,
        overlay=overlay,
        dispatch_probe=dispatch_probe,
        omnigent_migrator=omnigent_migrator,
    )
    final = store.finish_verification(
        operation["operationId"], complete=verification["complete"]
    )
    return {
        "status": final["status"],
        "outcome": outcome,
        "verification": verification,
    }


def _verify_applied_release(
    store: record_mod.OperationStore,
    operation: dict,
    *,
    runner,
    project: str,
    env_files: list,
    overlay: str,
    dispatch_probe: Callable[[], bool | None] | None = None,
    omnigent_migrator: Callable[[dict], Any] | None = None,
) -> dict:
    """Run post-apply verification and record every check before returning.

    Service state, ordinary dispatch (when observable), and operator access
    are checked through :func:`engine.post_apply_checks`; the installed
    Omnigent release is converged through the delegated migrator when the
    deployment configures Omnigent channels. Each check is recorded on the
    operation, so failed or unavailable mandatory checks downgrade the
    terminal status to ``partially_verified`` instead of silent success.
    """
    target = operation.get("target") or {}
    services = application_services(target)
    operation_id = operation["operationId"]
    completed_services: list = []
    service_health: dict = {}
    recorded: list = []
    base = None
    try:
        base = engine.compose_base(
            project=project,
            project_dir=target.get("projectDir", ""),
            compose_files=tuple(target.get("composeFiles", ("docker-compose.yaml",))),
            env_files=env_files or None,
        )
        # Reload after apply: the caller's snapshot predates the installation
        # checkpoint. That same checkpoint bounds readiness after a restart.
        installed = store.load(operation_id).get("installed") or {}
        installed_at = datetime.fromisoformat(installed["confirmedAt"]).timestamp()
        remaining = max(
            0,
            min(
                SERVICE_READINESS_TIMEOUT_SECONDS,
                installed_at + SERVICE_READINESS_TIMEOUT_SECONDS - time.time(),
            ),
        )
        observed = engine.wait_for_services(
            runner, base, services, timeout_seconds=remaining
        )
        services_running = observed["services"]
        completed_services = list(observed.get("completed") or ())
        service_health = observed.get("health") or {}
    except Exception as exc:
        recorded.append(
            {
                "name": "service-observation",
                "status": "unavailable",
                "detail": redact_text(
                    f"could not observe Compose services before readiness deadline: "
                    f"{exc} {getattr(exc, 'output', '')}"
                ),
            }
        )
        services_running = {}
    # Readiness precedes routing and dispatch verification. A slow or failed
    # startup leaves routing untouched and retains the installed checkpoint.
    if services_running and all(services_running.values()):
        if "minio" in services:
            try:
                prepare_controller_storage(store, operation, runner=runner, overlay=overlay, observe=True)
                recorded.append({"name": "storage-owner-observation", "status": "passed",
                                 "detail": "Recorded the installed storage process and volume for recovery"})
            except Exception as exc:
                recorded.append({"name": "storage-owner-observation", "status": "unavailable",
                                 "detail": redact_text(f"Storage recovery ownership could not be observed: {exc}")})
        routing_cutover = converge_routing_cutover(
            store, operation, runner=runner, overlay=overlay
        )
        if routing_cutover:
            recorded.append(routing_cutover)
    conversion_check = None
    if CONVERSION_SERVICE in services and base is not None:
        conversion_check = single_user_conversion_check(
            runner, base, api_running=bool(services_running.get(CONVERSION_SERVICE))
        )
        # Persist the original disposition before secondary network probes:
        # observer loss must not erase a refusal already read from the owner.
        store.record_verification(
            operation_id,
            name=conversion_check["name"],
            status=conversion_check["status"],
            detail=conversion_check["detail"],
        )
        recorded.append(conversion_check)
    operator_access: dict[str, str] = {}
    try:
        urls = (
            operator_urls_for_target(target, runner=runner, base=base)
            if (target.get("operatorUrls") or CONVERSION_SERVICE in services)
            else []
        )
    except Exception as exc:  # noqa: BLE001 - record incomplete verification
        urls = []
        recorded.append(
            {
                "name": "operator-access",
                "status": "unavailable",
                "detail": "could not derive the protected operator route from deployment "
                f"configuration ({type(exc).__name__})",
            }
        )
    for url in urls:
        try:
            operator_access[str(url)] = _check_operator_origin(
                str(url), runner=runner, image=selected_image(operation)
            )
        except Exception as exc:
            operator_access[str(url)] = str(exc)
    dispatch_ok: bool | None = None
    dispatch_note = "not observable from the controller (no application handle)"
    if dispatch_probe is not None:
        try:
            dispatch_ok = dispatch_probe()
            dispatch_note = (
                "ordinary dispatch works"
                if dispatch_ok
                else "ordinary dispatch probe failed"
            )
        except Exception as exc:
            dispatch_ok = False
            dispatch_note = f"ordinary dispatch probe errored: {exc}"
    result = engine.post_apply_checks(
        services_running=services_running,
        dispatch_ok=dispatch_ok,
        operator_access=operator_access or None,
        completed_services=completed_services,
        service_health=service_health,
    )
    recorded.extend(result["checks"])
    if dispatch_probe is None:
        # Ordinary dispatch is not observable from the controller without an
        # application handle; the limitation is noted in the outcome instead
        # of failing every update with an unavailable mandatory check.
        recorded = [c for c in recorded if c["name"] != "dispatch"]
    for check in recorded:
        if check is conversion_check:
            continue
        store.record_verification(
            operation_id,
            name=check["name"],
            status=check["status"],
            detail=check["detail"],
        )
    omnigent = _verify_omnigent_release(
        store, operation, omnigent_migrator=omnigent_migrator
    )
    recorded.append(omnigent)
    failed = [c for c in recorded if c["status"] != "passed"]
    return {
        "checks": recorded,
        "complete": not failed,
        "dispatchNote": dispatch_note,
        "controllerUsable": True,
    }


def _verify_omnigent_release(
    store: record_mod.OperationStore,
    operation: dict,
    *,
    omnigent_migrator: Callable[[dict], Any] | None = None,
) -> dict:
    """Converge the installed Omnigent release or record an explicit gap.

    When the deployment configures Omnigent channels, an ordinary MoonMind
    update must also advance the singular Omnigent server/host release. The
    controller delegates that migration when a migrator is wired; otherwise
    the gap stays explicit (``partially_verified``) with a convergence
    pointer instead of silent success.
    """
    target = operation.get("target") or {}
    operation_id = operation["operationId"]
    channels = omnigent_channels_for_target(target)
    if not channels:
        check = {
            "name": "omnigent-migration",
            "status": "passed",
            "detail": "no Omnigent channels configured; nothing to migrate",
        }
        store.record_verification(operation_id, **check)
        return check
    if omnigent_migrator is None:
        check = {
            "name": "omnigent-migration",
            "status": "unavailable",
            "detail": (
                f"Omnigent channels configured ({', '.join(channels)}) but no "
                "migrator is delegated; the controller release-step capability "
                "must be restored before this update can verify"
            ),
        }
        store.record_verification(operation_id, **check)
        return check
    try:
        receipt = omnigent_migrator(
            {
                "operationId": operation_id,
                "channels": channels,
                "moonmindImage": (operation.get("desired") or {}).get("image", ""),
                "target": target,
            }
        )
    except Exception as exc:
        check = {
            "name": "omnigent-migration",
            "status": "failed",
            "detail": redact_text(
                f"Omnigent migration did not converge: {exc} {getattr(exc, 'output', '')}"
            ),
        }
        store.record_verification(operation_id, **check)
        return check
    if not receipt or (
        isinstance(receipt, dict)
        and receipt.get("status")
        not in ("migrated", "converged", "aligned", "skipped", "ok", "succeeded")
    ):
        check = {
            "name": "omnigent-migration",
            "status": "failed",
            "detail": f"Omnigent migration did not converge: {receipt!r}",
        }
        store.record_verification(operation_id, **check)
        return check
    check = {
        "name": "omnigent-migration",
        "status": "passed",
        "detail": f"Omnigent channels converged ({', '.join(channels)}): {receipt!r}",
    }
    store.record_verification(operation_id, **check)
    return check


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Standalone MoonMind deployment controller.")
    parser.add_argument("--state-dir", default=os.environ.get("MOONMIND_CONTROLLER_STATE_DIR", "/var/lib/moonmind-controller"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MOONMIND_CONTROLLER_PORT", "8472")))
    parser.add_argument("--secret-file", default=os.environ.get("MOONMIND_CONTROLLER_SECRET_FILE"))
    parser.add_argument(
        "--no-legacy-probe",
        action="store_true",
        help="Skip the legacy-writer cutover probe (only for tests without Docker).",
    )
    args = parser.parse_args(argv)
    secret_file = args.secret_file or os.path.join(args.state_dir, "secrets", "controller-bearer")
    store = record_mod.OperationStore(args.state_dir)
    probe = None if args.no_legacy_probe else default_writer_probe
    app = build_app(
        store=store,
        secret_file=secret_file,
        legacy_writer_probe=probe,
        target_resolver=production_target_resolver,
    )
    httpd = make_http_server("0.0.0.0", args.port, app)
    # Answer status reads while unfinished work resumes, such as an operation
    # handed to this controller, instead of looking unreachable throughout.
    threading.Thread(
        target=resume_open_operations,
        args=(store, lambda operation: production_apply(store, operation)),
        kwargs={"legacy_writer_probe": probe},
        daemon=True,
    ).start()
    print(f"moonmind-controller listening on 0.0.0.0:{args.port}", flush=True)
    httpd.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
