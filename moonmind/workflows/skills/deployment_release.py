"""Release steps the deployment controller runs as Compose one-offs.

The standalone controller runs ``-m moonmind.workflows.skills.deployment_release``
from the selected MoonMind image for the steps that need MoonMind code:
controller handoff, journal and storage preparation, the Temporal routing
cutover, and Omnigent selection and migration. The deployment maintenance pass
reuses the release-job record helpers to report jobs a retired in-app updater
left in the deployment-owned state volume.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
from pathlib import Path

from moonmind.workflows.skills.deployment_execution import _atomic_write_bytes

DIAGNOSIS_BOUND = 1000
_DIAGNOSIS_ELISION = "\n...[elided]...\n"


def bounded_diagnosis(text, limit=DIAGNOSIS_BOUND):
    """Bound a recorded failure without discarding the line that names it.

    A failure identifies itself at both ends: the opening says what failed,
    while a traceback ends in the exception Python raised. Keeping only the
    head drops the ``RuntimeError: ...`` line, leaving operator surfaces fed
    from the record unable to say why the step failed.
    """
    if len(text) <= limit:
        return text
    keep = limit - len(_DIAGNOSIS_ELISION)
    head = keep // 2
    return text[:head] + _DIAGNOSIS_ELISION + text[len(text) - (keep - head) :]


async def docker(*args, input_bytes=None, timeout_seconds=360):
    process = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        stdin=asyncio.subprocess.PIPE if input_bytes is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(input_bytes), timeout_seconds)
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode:
        from moonmind.utils.logging import redact_sensitive_text

        diagnostic = stderr.decode(errors="replace").strip()
        reason = redact_sensitive_text(diagnostic or "no diagnostic")
        raise RuntimeError(f"Docker {args[0]} failed: {reason[:1000]}")
    return stdout.decode().strip()


async def inspect_owned(name, owner):
    # Listing is an explicit existence check. An unreadable daemon never means
    # the previous launch did not happen.
    identifiers = await docker("ps", "-aq", "--filter", f"name=^/{name}$")
    if not identifiers:
        return None
    rows = json.loads(await docker("inspect", identifiers))
    if (
        len(rows) != 1
        or rows[0]["Config"].get("Labels", {}).get("moonmind.release.owner") != owner
    ):
        raise ValueError("Release container ownership differs")
    return rows[0]


# The controller checks this before invoking a requested release's helper.
JOURNAL_CONSUMER_TOPOLOGY_SUPPORTED = True
COMPOSE_OWNED_CONTROLLER_SUPPORTED = True


def _legacy_journal_consumer(config, labels):
    env = dict(item.split("=", 1) for item in config.get("Env", ()) if "=" in item)
    return env.get("TEMPORAL_WORKER_FLEET") in (
        "agent_runtime",
        "artifacts",
    ) or labels.get("com.docker.compose.service") in (
        "temporal-worker-agent-runtime",
        "temporal-worker-artifacts",
    )


async def _journal_consumers(project):
    """Observe the selected project's real writers and retention sweepers.

    Explicit labels identify consumers independently of service or fleet names.
    Retain name/fleet fallback only while upgrades from unlabeled releases are
    supported; an explicit label always overrides that legacy discovery.
    One-offs are consumers too and are never silently excluded.
    """
    identifiers = (await docker(
        "ps", "--all", "--quiet", "--filter",
        f"label=com.docker.compose.project={project}",
    )).split()
    if not identifiers:
        return []
    rows = json.loads(await docker("inspect", *identifiers))
    if not isinstance(rows, list) or len(rows) != len(identifiers):
        raise RuntimeError("Journal consumer observation was incomplete")
    consumers = []
    for row in rows:
        config = row.get("Config") or {}
        labels = config.get("Labels") or {}
        if labels.get("com.docker.compose.project") != project:
            raise RuntimeError("Journal consumer observation escaped the selected project")
        if "moonmind.journal-consumer" in labels:
            selected = labels["moonmind.journal-consumer"] == "true"
        else:
            selected = _legacy_journal_consumer(config, labels)
        if not selected:
            continue
        state = row.get("State") or {}
        if not row.get("Id") or not isinstance(state.get("Running"), bool):
            raise RuntimeError("Journal consumer state is unavailable")
        consumers.append(row)
    return consumers


async def compact_active_journals():
    """Delegate artifact and reference changes to their existing data owner."""
    from api_service.db.base import async_session_maker
    from moonmind.omnigent.bridge_store import OmnigentBridgeSessionStore

    return await OmnigentBridgeSessionStore(async_session_maker).compact_active_journals()


async def prepare_journal_transition(project, *, compact=True):
    """Fence consumers under the caller's deployment lock, then compact once.

    A stopped Activity resumes through existing durable recovery. We do not
    wait for a workflow to finish or alter its requested outcome/status.
    Repeat observation and compaction on retry: partial Compose recreation can
    have produced more chunks after an earlier successful preparation.
    """
    consumers = await _journal_consumers(project)
    running = [row["Id"] for row in consumers if row["State"]["Running"]]
    if running:
        # Respect the installed stop_grace_period (normally six minutes).
        # The helper's command budget is still bounded; its caller never
        # waits for the underlying workflow to reach a terminal state.
        await docker("stop", *running, timeout_seconds=900)
    observed = await _journal_consumers(project)
    if any(row["State"]["Running"] or row["State"].get("Restarting") for row in observed):
        raise RuntimeError("Journal consumers are still running; no journal was compacted")
    receipt = await compact_active_journals() if compact else {}
    return {"status": "prepared" if compact else "quiesced",
            "consumers": [row["Id"] for row in observed], **receipt}


# The controller lifecycle this image ships, and the receipt its handoff prints.
CONTROLLER_BOOTSTRAP = (
    Path(__file__).resolve().parents[3] / "deploy" / "controller" / "bootstrap.py"
)
CONTROLLER_HANDOFF_PREFIX = "MOONMIND_CONTROLLER_HANDOFF="


def hand_off_controller(payload) -> dict:
    """Have this image's controller take over the payload's open operation.

    Runs in the controller's one-off of this image, which holds the Docker
    socket and the deployment state. On success the calling controller is
    replaced before it can read the answer.
    """
    import subprocess
    import sys

    state_dir = (
        os.environ.get("MOONMIND_CONTROLLER_STATE_DIR")
        or "/workspace/deployment_state/controller"
    )
    try:
        completed = subprocess.run(
            [
                sys.executable,
                str(CONTROLLER_BOOTSTRAP),
                "handoff",
                "--state-dir",
                state_dir,
                "--operation",
                str(payload["operationId"]),
                "--image",
                str(payload.get("resolvedMoonmindImage") or payload["moonmindImage"]),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "status": "unavailable",
            "reason": f"controller handoff did not run: {exc}",
        }
    for line in reversed((completed.stdout or "").splitlines()):
        if line.startswith(CONTROLLER_HANDOFF_PREFIX):
            try:
                receipt = json.loads(line[len(CONTROLLER_HANDOFF_PREFIX) :])
            except ValueError:
                break
            if isinstance(receipt, dict):
                return receipt
            break
    detail = f"{completed.stdout or ''}\n{completed.stderr or ''}".strip()[-1000:]
    return {
        "status": "unavailable",
        "reason": f"controller handoff failed (exit {completed.returncode}): {detail}",
    }


async def controller_handoff_cli(phase, payload):
    """Operation-scoped one-off: this release's controller applies it."""
    import sys

    if phase != "handoff":
        raise ValueError("Unknown controller handoff phase")
    receipt = await asyncio.to_thread(hand_off_controller, payload)
    print("MOONMIND_OMNIGENT_RESULT=" + json.dumps(receipt, sort_keys=True),
          file=sys.stderr, flush=True)
    return 0


async def controller_journal_cli(phase, payload):
    """Operation-scoped one-off; the standalone owner retains its outer lock."""
    import sys

    from moonmind.workflows.skills.omnigent_release import _deployment_lock

    if phase not in ("journal-prepare", "journal-quiesce"):
        raise ValueError("Unknown controller journal transition phase")
    async with _deployment_lock():
        project = str(payload["target"]["project"])
        capabilities = payload.get("controllerCapabilities") or ()
        if "journal-consumer-topology" not in capabilities:
            # An older controller cannot recover a consumer it never recognized.
            # Refuse before fencing or compacting, while allowing releases that
            # retain the legacy fleet marker for old-controller compatibility.
            for row in await _journal_consumers(project):
                config = row.get("Config") or {}
                if not _legacy_journal_consumer(config, config.get("Labels") or {}):
                    raise RuntimeError(
                        "Refusing journal transition: the installed controller "
                        "does not provide journal-consumer-topology for an installed "
                        "label-only consumer. Bootstrap the updated deployment "
                        "controller before retrying; no journal consumer was stopped."
                    )
        receipt = await prepare_journal_transition(
            project, compact=phase == "journal-prepare"
        )
    print("MOONMIND_OMNIGENT_RESULT=" + json.dumps(receipt, sort_keys=True),
          file=sys.stderr, flush=True)
    return 0


async def controller_storage_cli(phase, payload):
    """The controller holds stack ownership while this bounded one-off copies."""
    import sys

    from moonmind.workflows.skills.omnigent_release import _deployment_lock
    from moonmind.workflows.skills.storage_migration import prepare_compose_storage

    if phase not in ("storage-prepare", "storage-observe"):
        raise ValueError("Unknown storage transition phase")
    if phase == "storage-prepare" and "storage-transfer-budget" not in (
        payload.get("controllerCapabilities") or ()
    ):
        # The installed controller may still kill one-offs after 15 minutes.
        # Upgrade its existing owner before fencing clients, not after copying.
        handoff = await asyncio.to_thread(hand_off_controller, payload)
        if handoff.get("status") == "handed-off":
            raise RuntimeError(
                "Handed storage preparation to the requested release's controller, which resumes it"
            )
        raise RuntimeError(
            "The controller cannot provide the storage transfer budget; "
            f"controller handoff did not complete: {handoff.get('reason') or handoff.get('status')}"
        )
    payload = {
        **payload,
        "moonmindImage": payload.get("resolvedMoonmindImage")
        or payload["moonmindImage"],
    }
    runner = controller_release_runner(payload)
    async with _deployment_lock():
        receipt = await prepare_compose_storage(
            runner,
            docker,
            payload,
            state_root().parent / "storage-transfers",
            observe_only=phase == "storage-observe",
        )
    print(
        "MOONMIND_OMNIGENT_RESULT=" + json.dumps(receipt, sort_keys=True),
        file=sys.stderr,
        flush=True,
    )
    return 0


async def controller_routing_cutover_cli(phase, payload):
    """Operation-scoped one-off for the one-time unversioned routing cutover.

    ``probe`` only proves this image runs ordinary unversioned workers, which
    is the rollback floor once the cutover completed. ``apply`` converges
    the installation's Temporal routing and reports what it observed.
    """
    import sys

    if phase == "probe":
        receipt = {"status": "supported"}
    elif phase == "apply":
        from moonmind.config.settings import settings
        from moonmind.workflows.temporal.client import get_temporal_client
        from moonmind.workflows.temporal.unversioned_cutover import (
            DEFAULT_DEPLOYMENT_NAME,
            compact_receipt,
            run_cutover,
        )

        # Older installations may name their Worker Deployment in .env.
        deployment = (
            os.environ.get("TEMPORAL_WORKER_DEPLOYMENT_NAME") or DEFAULT_DEPLOYMENT_NAME
        ).strip()
        try:
            client = await get_temporal_client(
                settings.temporal.address, settings.temporal.namespace
            )
        except Exception as exc:  # noqa: BLE001 - reported as an unverified outcome
            receipt = {
                "status": "pending",
                "outcome": "observation_unavailable",
                "detail": bounded_diagnosis(f"Temporal is unavailable: {exc}"),
            }
        else:
            receipt = compact_receipt(
                await run_cutover(client, deployment=deployment)
            )
    else:
        raise ValueError("Unknown controller routing cutover phase")
    print("MOONMIND_OMNIGENT_RESULT=" + json.dumps(receipt, sort_keys=True),
          file=sys.stderr, flush=True)
    return 0


def write_record(path, value):
    _atomic_write_bytes(path, (json.dumps(value, sort_keys=True) + "\n").encode())


def reserve_record(path, value):
    """Publish complete bytes without replacing another delivery's decision."""
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write((json.dumps(value, sort_keys=True) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            # Another delivery published first; read its authoritative bytes.
            pass
        return json.loads(path.read_text())
    finally:
        Path(temporary).unlink(missing_ok=True)


def state_root():
    path = os.environ.get("MOONMIND_DEPLOYMENT_DESIRED_STATE_JSON_FILE")
    if not path:
        raise ValueError(
            "Release update requires the deployment-owned durable state volume"
        )
    return Path(path).parent / "release-jobs"


def _omnigent_release_store():
    """Return the durable desired-state store, or None when there is none."""
    from moonmind.workflows.skills.deployment_execution import FileDesiredStateStore

    env_file = str(
        os.environ.get("MOONMIND_DEPLOYMENT_DESIRED_STATE_ENV_FILE") or ""
    ).strip()
    if not env_file:
        return None
    return FileDesiredStateStore(
        env_file_path=env_file,
        json_file_path=os.environ.get(
            "MOONMIND_DEPLOYMENT_DESIRED_STATE_JSON_FILE", ""
        )
        or None,
    )


async def select_omnigent(runner, owner, image):
    """Record the Omnigent release before the main pass renders it.

    Called from the executor's ``before_compose`` hook, which holds the
    deployment lock of the pass that renders the selection.
    """
    from moonmind.workflows.skills.omnigent_release import (
        production_drivers,
        select_omnigent_release,
    )

    store = _omnigent_release_store()
    if store is None:
        return {"status": "skipped", "reason": "no durable desired-state file"}
    return await select_omnigent_release(
        store=store,
        owner=owner,
        drivers=production_drivers(runner=runner, moonmind_image=image),
    )


async def migrate_omnigent(runner, owner, image, *, selected_revision=None):
    """Advance the singular Omnigent release; no-op when already aligned.

    Runs inside the primary success path so an omnigent migration failure
    blocks the release receipt exactly like a fleet verification failure.
    """
    from moonmind.workflows.skills.omnigent_release import (
        migrate_omnigent_release,
        production_drivers,
    )

    store = _omnigent_release_store()
    if store is None:
        # No durable desired-state file: the singular record has nowhere to
        # live, so there is nothing to migrate. The receipt says so explicitly
        # instead of pretending alignment was verified.
        return {"status": "skipped", "reason": "no durable desired-state file"}
    return await migrate_omnigent_release(
        store=store,
        runner=runner,
        owner=owner,
        moonmind_image=image,
        drivers=production_drivers(runner=runner, moonmind_image=image),
        selected_revision=selected_revision,
    )


def controller_release_runner(payload):
    """Render the deployment's same files and env through its existing runner."""
    from moonmind.workflows.skills.deployment_execution import HostDockerComposeRunner

    target = payload["target"]
    store = _omnigent_release_store()
    if store is None:
        raise ValueError("Controller release steps require durable deployment state")
    project_dir = str(target["projectDir"])
    local_dir = Path(
        os.environ.get("MOONMIND_DEPLOYMENT_LOCAL_PROJECT_DIR")
        or "/workspace/host_project"
    )
    files = list(target.get("composeFiles") or ["docker-compose.yaml"])

    def local_file(name):
        if Path(name).name == target.get("releaseComposeFile"):
            controller_state = Path(
                os.environ.get("MOONMIND_CONTROLLER_STATE_DIR")
                or "/workspace/deployment_state/controller"
            )
            return str(controller_state / "image-overlays" / Path(name).name)
        path = Path(name)
        if path.is_absolute():
            path = path.relative_to(project_dir)
        if ".." in path.parts:
            raise ValueError("Compose file escapes the deployment checkout")
        return str(local_dir / path)

    return HostDockerComposeRunner(
        project_dir=project_dir,
        project_name=str(target["project"]),
        local_project_dir=str(local_dir),
        compose_file=local_file(files[0]),
        override_files=tuple(local_file(name) for name in files[1:]),
        env_file=store.env_file_path,
    )


async def run_controller_omnigent_step(phase, payload):
    """Run the existing Omnigent helper under the standalone controller.

    This narrow CLI boundary does not construct a deployment executor or
    launch the legacy full updater. Selection receipts survive lost command
    acknowledgments and preserve the exact revision migration must finish.
    """
    if phase not in ("select", "migrate"):
        raise ValueError("Unknown controller Omnigent release step")
    capabilities = payload.get("controllerCapabilities")
    if not isinstance(capabilities, (list, tuple)):
        capabilities = ()
    # A controller installed before handoff existed reaches this callback
    # before changing anything, from any submitter. Hand the operation to
    # this release's controller, which resumes it; that ends the caller.
    handoff = {}
    if phase == "select" and "controller-handoff" not in capabilities:
        handoff = await asyncio.to_thread(hand_off_controller, payload)
        if handoff.get("status") == "handed-off":
            raise RuntimeError(
                "Handed this operation to the requested release's controller, "
                "which resumes it."
            )
    # Without journal transition the owner cannot prepare a later rollback;
    # without the routing cutover it would install workers that Temporal
    # still does not route to. Refusing here fails the operation before any
    # container changes.
    required = ("active-journal-transition",) + (
        ("unversioned-routing-cutover",) if phase == "select" else ()
    )
    missing = [name for name in required if name not in capabilities]
    if missing:
        unavailable = (
            f" The requested release's controller could not take over: {handoff['reason']}."
            if handoff.get("reason")
            else ""
        )
        raise RuntimeError(
            f"Refusing Omnigent {phase}: the installed controller does not provide "
            f"{', '.join(missing)}. This helper has not changed release state."
            f"{unavailable} Run ./tools/update-moonmind.sh from the updated "
            "MoonMind checkout to bootstrap the deployment controller, then retry "
            "this release."
        )

    from moonmind.workflows.skills.omnigent_release import (
        _deployment_lock,
        read_omnigent_release,
    )

    operation_id = str(payload["operationId"])
    target = dict(payload["target"])
    requested_image = str(payload["moonmindImage"])
    image = str(payload.get("resolvedMoonmindImage") or requested_image)
    store = _omnigent_release_store()
    if store is None:
        raise ValueError("Controller Omnigent steps require durable deployment state")
    runner = controller_release_runner(payload)
    key = hashlib.sha256(operation_id.encode()).hexdigest()[:32]
    directory = Path(store.env_file_path).parent / "controller-omnigent-jobs" / key
    directory.mkdir(parents=True, exist_ok=True)
    identity = {
        "operationId": operation_id,
        "moonmindImage": requested_image,
        "target": target,
    }
    if reserve_record(directory / "request.json", identity) != identity:
        raise ValueError(
            "Controller operation was reused with different release inputs"
        )
    selection_file = directory / "selection.json"
    owner = f"controller:{operation_id}"
    if phase == "select":
        async with _deployment_lock():
            if selection_file.is_file():
                return json.loads(selection_file.read_text())
            # Selection can commit desired state before its acknowledgment
            # is saved. Reconcile that same operation's confirmed write
            # rather than resolving a moved channel after interruption.
            env_entries, record_doc = store.read()
            recorded = read_omnigent_release(env_entries, record_doc)
            if recorded is not None and recorded.updated_by == owner:
                selection = {
                    "status": "advanced",
                    "revision": recorded.revision,
                    "serverImageRef": recorded.server_image_ref,
                    "hostImageRefs": {
                        kind: ref
                        for kind, ref in recorded.host_image_refs.items()
                        if ref
                    },
                }
            else:
                selection = await select_omnigent(runner, owner, image)
            write_record(selection_file, selection)
            return selection
    if not selection_file.is_file():
        raise ValueError("Controller migration has no durable Omnigent selection")
    selection = json.loads(selection_file.read_text())
    revision = selection.get("revision")
    if payload.get("selectedRevision") != revision:
        raise ValueError("Controller migration differs from its durable selection")
    if selection.get("status") == "skipped":
        return selection
    return await migrate_omnigent(runner, owner, image, selected_revision=revision)


async def controller_omnigent_cli(phase, payload):
    import sys

    result = await run_controller_omnigent_step(phase, payload)
    # The controller merges stdout then stderr before bounding its log tail.
    # Put the final receipt after migration diagnostics on that merged tail.
    print(
        "MOONMIND_OMNIGENT_RESULT=" + json.dumps(result, sort_keys=True),
        file=sys.stderr,
        flush=True,
    )
    return 0


if __name__ == "__main__":
    import sys

    if sys.argv[1] in ("--omnigent-storage-prepare", "--omnigent-storage-observe"):
        raise SystemExit(asyncio.run(controller_storage_cli(sys.argv[1].removeprefix("--omnigent-"), json.loads(sys.argv[2]))))
    if sys.argv[1] in ("--omnigent-journal-prepare", "--omnigent-journal-quiesce"):
        raise SystemExit(asyncio.run(controller_journal_cli(
            sys.argv[1].removeprefix("--omnigent-"), json.loads(sys.argv[2])
        )))
    if sys.argv[1] in ("--omnigent-select", "--omnigent-migrate"):
        raise SystemExit(
            asyncio.run(
                controller_omnigent_cli(
                    sys.argv[1].removeprefix("--omnigent-"), json.loads(sys.argv[2])
                )
            )
        )
    # An older caller may still pass ``--submit`` or a request file; name the
    # repair route instead of failing with a traceback.
    raise SystemExit(
        f"Unsupported release step {sys.argv[1]!r}; update through the "
        "deployment controller (./tools/update-moonmind.sh)."
    )
