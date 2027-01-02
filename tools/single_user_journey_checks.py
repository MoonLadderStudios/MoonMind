#!/usr/bin/env python3
"""Single-user product journey checks against a running default install.

MoonLadderStudios/MoonMind#4356. ``tools/first_run_journey_3938.sh`` boots
``docker-compose.yaml`` and calls this helper against the published API. It
drives the real application over HTTP with no seeded person or live provider credential, and exits non-zero on the first failed,
missing, or unobserved outcome. It never reports a skipped step as passing.

Phases (state is carried in ``--state-file`` so a later phase, possibly on a
recreated stack, can verify what an earlier phase saved):

``populate``
    Read the instance settings and preset catalogs, submit one scratch task
    (the old release in an upgrade gets its dashboard's default repository)
    as a deferred start, redeliver the same
    submission (lost acknowledgment), observe it durably recorded and still
    open, attach an artifact to it, dispatch a recurring definition through
    run-now, and save a preset. Without a provider credential no model-backed
    step can stay in flight, so the deferred start is what the dashboard
    later cancels (``tools/single_user_journey_browser.mjs ... cancel``).
``generate``
    Submit an immediate scratch task to the controlled provider installed by
    the runner. Require successful compute, its real saved checkpoint and host
    cleanup, and verify the downloaded archive contains the computed report.
``generated_verify``
    Download again after the worker's owned-workspace cleanup receipt. This
    checks persistence independently of the execution host and local workspace.
``owned_work``
    Save a connection, a provider profile with its secret, and a schedule
    naming both; launch it, keep an artifact on its run, and record what the
    owner reads back.
``owned_work_retained`` / ``owned_schedule`` / ``owned_launches``
    After an upgrade: require the same ids, bindings and bytes; launch the
    original schedule again; and require that each run started as the
    schedule's owner with that binding (``--launches`` holds what
    ``tools/two_owner_journey_launches.py`` read from Temporal).
``two_owners`` / ``owner_selection_off``
    Against an API started by ``tools/two_owner_journey_api.py``: two more
    people save work under the same names, and each owner's requests for
    another's work answer as for an id nobody has. The state's ``owners``
    lets a browser act as them. Then require that the normal API ignores the
    owner cookie.
``access`` / ``access_denied``
    Use real settings/preset routes through the published operator path, reject
    hostile Host/Origin, and reject direct-backend requests from an existing
    workload container even when it presents a loopback Host or machine material.
``canceled``
    Confirm the dashboard cancellation: each execution marked for
    cancellation must have been canceled through the dashboard before its
    start time and must reach the canceled terminal state.
``credential``
    Store a synthetic credential and bind it through the GitHub token
    setting. It runs after ``canceled`` so no execution uses the synthetic
    token.
``verify``
    Read back everything saved: credential metadata without plaintext, the
    setting binding and its redacted usage, the recurring definition and its
    dispatched run, each execution's retained terminal state, the attached
    artifact bytes, and the saved instance preset's input contract and explicit
    input expansion and stable expanded step IDs. Before image replacement,
    ``--pre-upgrade-release`` selects the source API; afterward only the bound
    scope-removal digest transition is allowed, without rewriting saved evidence.
``release``
    Remove the setting override so later work does not use the synthetic
    token.
``vector_free``
    MoonLadderStudios/MoonMind#4114: prove the running candidate starts and
    stays vector-free with no vector configuration. Read live ``/healthz``
    (no key at any depth naming a retired vector backend), read live
    ``/openapi.json`` (no vector-backend path), and submit one uniquely
    marked task-envelope request carrying an explicit retired vector
    requirement (see ``vector_free_retired_probe``). That submission must be
    rejected with 422 carrying the structured #4105 retirement diagnostic,
    return no execution identity, and leave no new marked execution in the
    execution list. The ordinary vector-free work
    itself is exercised by ``populate`` on the same instance; this phase
    adds only the retirement-boundary proof.
``conversion``
    After an upgrade from an account-era release, read the API startup log
    (``--api-log``) and require a published eligible single-operator conversion.
    Refusal is preserved in the state for diagnostics and fails this eligible
    upgrade lane; protected refusal has separate PostgreSQL coverage.
``controller_conversion``
    Run the deployment controller's own update-result check
    (``single_user_conversion_check`` from ``--repo``'s ``deploy/controller``)
    against the live Compose stack and require ``<--expect> published``:
    ``fresh_init`` on a fresh install, ``eligible_conversion`` after an
    account-era upgrade. The controller observes ``api`` with ``compose ps``
    and reads its startup disposition with ``compose exec``, exactly as it
    does after an update.
``controller_absent``
    MoonLadderStudios/MoonMind#4502, before a deployment controller is
    installed: Settings Operations reports it not installed, and one update
    submission is refused with the host repair route instead of starting
    another updater. No workflow-backed update is created; existing
    workflow-backed history is recorded as read-only.
``controller_ready``
    After the journey starts the standalone controller: Settings Operations
    must report it installed and reachable, with no controller operation yet
    and no new workflow-backed update.
``controller``
    After the dashboard submitted, reloaded, and retried
    (``tools/single_user_journey_browser.mjs ... controller``): the dashboard's
    submission and retry were answered by the controller with no workflow,
    the reload reconnected to the same operation, exactly one controller
    operation owns the stack, its retry started a fresh attempt group while
    keeping the first failure, and no new workflow-backed update exists.

Stdlib only: it runs on the CI host, outside the application image.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SETTING_KEY = "integrations.github.token_ref"
TERMINAL_FAILURE = frozenset({"failed", "terminated", "timed_out", "timedout"})
CANCELED = frozenset({"canceled", "cancelled"})
COMPLETED = frozenset({"completed", "succeeded"})
# Startup log lines written by api_service.main._run_guarded_single_user_upgrade.
CONVERSION_OUTCOME = re.compile(
    r"Single-user guarded upgrade (?:"
    r"published \((?P<published>[a-z_]+)\)"
    r"|blocked \((?P<blocked>[a-z_]+)(?:: (?P<detail>[^)]*))?\)"
    r"|deferred: (?P<deferred>\w+))"
)
PENDING_TRANSFORMS = re.compile(r"lack registered transforms: (?P<names>[a-z_,]+)")
DEPLOYMENT_STACK = "moonmind"
DEPLOYMENT_STACK_PATH = f"/api/v1/operations/deployment/stacks/{DEPLOYMENT_STACK}"
# Read only by tools/two_owner_journey_api.py on a disposable stack.
OWNER_COOKIE = "moonmind-journey-owner"
OWNED_WORK = "two-owner-journey"


class JourneyFailure(RuntimeError):
    """A journey outcome was not observed."""


class Api:
    def __init__(
        self, base: str, *, timeout: float = 30.0, owner: str | None = None
    ) -> None:
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.owner = owner
        # The disposable journey always targets the local Compose stack
        # derived from its published binding. Container-job and CI hosts
        # export an egress proxy; routing loopback journey traffic through
        # it can only fail, so this helper never honors proxy variables.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def as_owner(self, owner: str) -> Api:
        return type(self)(self.base, timeout=self.timeout, owner=owner)

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        raw: bytes | None = None,
        headers: dict[str, str] | None = None,
        expect: tuple[int, ...] = (200,),
    ) -> tuple[int, bytes]:
        data = raw
        all_headers = dict(headers or {})
        if self.owner is not None:
            all_headers["Cookie"] = f"{OWNER_COOKIE}={self.owner}"
        if body is not None:
            data = json.dumps(body).encode()
            all_headers.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(
            self.base + path, data=data, method=method, headers=all_headers
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                status, payload = response.status, response.read()
        except urllib.error.HTTPError as exc:
            status, payload = exc.code, exc.read()
        except (urllib.error.URLError, OSError) as exc:
            raise JourneyFailure(f"{method} {path}: transport error {exc}") from exc
        if status not in expect:
            raise JourneyFailure(
                f"{method} {path}: HTTP {status} (expected {expect}): "
                f"{payload[:800].decode(errors='replace')}"
            )
        return status, payload

    def json(self, method: str, path: str, **kwargs: Any) -> Any:
        _, payload = self.request(method, path, **kwargs)
        try:
            return json.loads(payload or b"null")
        except json.JSONDecodeError as exc:
            raise JourneyFailure(f"{method} {path}: response is not JSON") from exc


def log(message: str) -> None:
    print(f"single-user-journey: {message}", flush=True)


def operator_access(api: Api, state: dict[str, Any]) -> None:
    """Probe the same production routes the operator actually consumes."""
    if not api.json("GET", "/api/v1/settings/catalog"):
        raise JourneyFailure("operator settings catalog is empty")
    before = api.json("GET", "/api/presets")
    host_status, _ = api.request("GET", "/api/v1/settings/catalog",
        headers={"Host": "foreign.invalid"}, expect=(401, 403))
    origin_status, _ = api.request("PATCH", "/api/v1/settings",
        headers={"Origin": "http://foreign.invalid"}, body={"changes": {}}, expect=(403,))
    if api.json("GET", "/api/presets") != before:
        raise JourneyFailure("denied access probes changed the preset catalog")
    state["operatorAccess"] = {"allowed": True, "foreignHostStatus": host_status,
                               "foreignOriginStatus": origin_status}
    log(f"served operator reads allowed; foreign Host {host_status}, Origin {origin_status}")


def direct_backend_access(api: Api, state: dict[str, Any], *, operator_host: str) -> None:
    """Run inside the journey's workload container, using its actual TCP peer."""
    probes = (
        {},
        {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1",
         "X-Moonmind-User": "forged-operator"},
        {"Authorization": "Bearer synthetic-machine-material",
         "X-Moonmind-Execution-Fanout": "v1"},
    )
    statuses = []
    for headers in probes:
        # A correct loopback Host must not turn a workload peer into an operator.
        headers = {**headers, "Host": operator_host}
        for method, path, body in (
            ("GET", "/api/v1/settings/catalog", None),
            ("POST", "/api/presets", {"slug": "denied-backend-probe", "title": "Denied probe",
                                     "description": "Must not be persisted",
                                     "steps": [{"instructions": "Must not run."}]}),
        ):
            result = api.json(method, path, headers=headers, body=body, expect=(401,))
            if (result.get("detail") or {}).get("code") not in {"auth_required", "auth_invalid"}:
                raise JourneyFailure(f"{method} {path} did not return an admission denial")
            statuses.append(401)
    state["directBackendAccess"] = {"denied": True, "statuses": statuses}
    log("direct backend, forged forwarding and machine-only operator requests denied")


def quote(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def execution_state(execution: dict[str, Any]) -> tuple[str, set[str]]:
    """Return the dashboard status and every status-like value, lowercased."""

    values = {
        str(execution.get(key) or "").strip().lower()
        for key in (
            "status",
            "state",
            "closeStatus",
            "temporalStatus",
            "dashboardStatus",
        )
    }
    values.discard("")
    return str(execution.get("status") or "").lower(), values


def describe(api: Api, workflow_id: str) -> dict[str, Any]:
    return api.json("GET", f"/api/executions/{quote(workflow_id)}")


def wait_for_deferred(api: Api, workflow_id: str, *, timeout: float) -> dict[str, Any]:
    """Wait until the deferred execution is durably recorded and still open."""

    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = describe(api, workflow_id)
        _, values = execution_state(last)
        if values & (TERMINAL_FAILURE | CANCELED | COMPLETED):
            raise JourneyFailure(
                f"deferred execution {workflow_id} closed before cancellation as "
                f"{sorted(values)}: {last.get('summary')!r}"
            )
        if last.get("scheduledFor") and last.get("runId"):
            log(
                f"execution {workflow_id} deferred until {last['scheduledFor']} "
                f"({last.get('status')})"
            )
            return last
        time.sleep(3)
    raise JourneyFailure(
        f"execution {workflow_id} was not recorded as deferred within "
        f"{timeout:.0f}s (last status {last.get('status')!r})"
    )


def wait_for_canceled(api: Api, workflow_id: str, *, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = describe(api, workflow_id)
        _, values = execution_state(last)
        if values & CANCELED:
            return last
        if values & (TERMINAL_FAILURE | COMPLETED):
            raise JourneyFailure(
                f"execution {workflow_id} closed as {sorted(values)} instead of "
                f"canceled: {last.get('summary')!r}"
            )
        time.sleep(3)
    raise JourneyFailure(
        f"execution {workflow_id} did not reach canceled within {timeout:.0f}s "
        f"(last status {last.get('status')!r})"
    )


def wait_for_default_agent_profile(api: Api, *, timeout: float) -> None:
    """Observe asynchronous bootstrap before exercising default admission.

    HTTP health is available while the deployment reconciles images, policies,
    and Agent Profiles. Observe its existing authority without creating a
    profile or substituting a selection, then still require real admission.
    """

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        profiles = api.json("GET", "/api/omnigent/agent-profiles")
        if not isinstance(profiles, list):
            raise JourneyFailure("Agent Profile inventory is not a list")
        defaults = [p for p in profiles if p.get("defaultForRuntime") is True]
        if len(defaults) == 1:
            profile = defaults[0]
            active = profile.get("activeVersion")
            version = next(
                (v for v in profile.get("versions", []) if v.get("version") == active),
                None,
            )
            if (
                profile.get("state") == "active"
                and active is not None
                and version is not None
                and (version.get("validationResult") or {}).get("ready") is True
            ):
                log("deployment default Agent Profile is validated")
                return
        time.sleep(min(3, max(0, deadline - time.monotonic())))
    raise JourneyFailure(
        f"default Agent Profile did not become ready within {timeout:.0f}s"
    )


def submit_after_provider_bootstrap(
    api: Api, submission: dict[str, Any], *, timeout: float
) -> dict[str, Any]:
    """Wait for default provider admission without changing the task selection.

    Agent validation can precede Provider Profile bootstrap. Only its specific
    refusal is retryable here; the unchanged idempotent request must eventually
    be admitted, and every other admission error remains an immediate failure.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status, payload = api.request(
            "POST", "/api/executions", body=submission, expect=(200, 201, 409)
        )
        try:
            response = json.loads(payload or b"null")
        except json.JSONDecodeError as exc:
            raise JourneyFailure("POST /api/executions: response is not JSON") from exc
        if status != 409:
            return response
        if not isinstance(response, dict) or response.get("detail") != (
            "no launch-ready Provider Profile matches the default Omnigent Agent Profile"
        ):
            raise JourneyFailure(f"POST /api/executions: HTTP 409: {payload[:800]!r}")
        log("waiting for deployment default Provider Profile admission")
        time.sleep(min(3, max(0, deadline - time.monotonic())))
    raise JourneyFailure(
        f"default Provider Profile did not become ready within {timeout:.0f}s"
    )


def journey_submission(
    *,
    title: str,
    scheduled_for: datetime,
    idempotency_key: str,
) -> dict[str, Any]:
    """The deferred task ``populate`` submits.

    MoonLadderStudios/MoonMind#3935: it uses the Workflow Create task envelope
    and leaves the runtime and profiles to the deployment defaults, so the
    server resolves them and persists the Omnigent execution plan before
    scheduling, as it does for the dashboard. A clean install has no
    repository connection, and routed repository access never downgrades to
    anonymous, so the task saves scratch results in MoonMind. The unit suite
    posts this exact payload through the production create route.
    """

    return {
        "type": "task",
        "payload": {
            "publishMode": "none",
            "task": {
                "title": title,
                "instructions": (
                    "Single-user journey check: acknowledge this run in one "
                    "short sentence."
                ),
            },
            "schedule": {"mode": "once", "scheduledFor": scheduled_for.isoformat()},
            "idempotencyKey": idempotency_key,
        },
    }


def pre_upgrade_submission(
    *,
    title: str,
    repository: str,
    scheduled_for: datetime,
    idempotency_key: str,
) -> dict[str, Any]:
    """The deferred task ``populate`` saves on the release being upgraded.

    The upgrade journey proves that work saved by the old release survives the
    update, so it uses the UserWorkflow request that release accepts.
    """

    return {
        "workflowType": "MoonMind.UserWorkflow",
        "title": title,
        "initialParameters": {
            "instructions": (
                "Single-user journey check: acknowledge this run in one short "
                "sentence."
            ),
            "repository": repository,
            "publishMode": "none",
        },
        "schedule": {"mode": "once", "scheduledFor": scheduled_for.isoformat()},
        "idempotencyKey": idempotency_key,
    }


def attach_artifact(
    api: Api, *, namespace: str, workflow_id: str, run_id: str, label: str
) -> dict[str, str]:
    """Attach an artifact to an execution and read it back through its listing."""

    content = f"single-user journey artifact {label} {uuid.uuid4().hex}\n".encode()
    created = api.json(
        "POST",
        "/api/artifacts",
        body={
            "content_type": "text/plain",
            "size_bytes": len(content),
            "link": {
                "namespace": namespace,
                "workflow_id": workflow_id,
                "run_id": run_id,
                "link_type": "input.attachment",
                "label": f"single-user journey {label}",
            },
            "metadata": {"journey": label},
        },
        expect=(201,),
    )
    artifact_id = created["artifact_ref"]["artifact_id"]
    api.request(
        "PUT",
        f"/api/artifacts/{quote(artifact_id)}/content",
        raw=content,
        headers={"Content-Type": "text/plain"},
    )
    listing = api.json(
        "GET",
        f"/api/executions/{quote(namespace)}/{quote(workflow_id)}/{quote(run_id)}/artifacts",
    )
    if artifact_id not in json.dumps(listing):
        raise JourneyFailure(f"artifact {artifact_id} is not linked to {workflow_id}")
    log(f"artifact {artifact_id} attached to {workflow_id}")
    return {
        "artifactId": artifact_id,
        "sha256": hashlib.sha256(content).hexdigest(),
        "namespace": namespace,
        "workflowId": workflow_id,
        "runId": run_id,
    }


def dispatch_schedule(
    api: Api, definition_id: str, *, timeout: float
) -> dict[str, str]:
    """Launch a schedule through run-now and wait for the run it started."""

    request_id = str(uuid.uuid4())
    api.json(
        "POST",
        f"/api/recurring-workflows/{definition_id}/run",
        headers={"Idempotency-Key": request_id},
        expect=(201,),
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        runs = api.json("GET", f"/api/recurring-workflows/{definition_id}/runs")
        for run in runs.get("items") or []:
            if str(run.get("id")) == request_id and run.get("temporalWorkflowId"):
                dispatched = str(run["temporalWorkflowId"])
                log(f"recurring definition {definition_id} dispatched {dispatched}")
                return {"runId": request_id, "workflowId": dispatched}
        time.sleep(3)
    raise JourneyFailure(
        f"recurring run {request_id} for {definition_id} was never dispatched"
    )


def populate(
    api: Api,
    state: dict[str, Any],
    *,
    label: str,
    timeout: float,
    defer_seconds: float,
    pre_upgrade_release: bool = False,
) -> None:
    catalog = api.json("GET", "/api/v1/settings/catalog")
    if not catalog:
        raise JourneyFailure("settings catalog is empty")
    presets = api.json("GET", "/api/presets")
    log(f"settings catalog and preset catalog readable ({type(presets).__name__})")
    repository: str | None = None
    if pre_upgrade_release:
        # The old release accepted the repository its dashboard applies when
        # the operator leaves it blank, read from the deployment.
        ui_info = api.json("GET", "/api/ui/info")
        repository = str(
            ((ui_info.get("dashboardConfig") or {}).get("system") or {}).get(
                "defaultRepository"
            )
            or ""
        ).strip()
        if not repository:
            raise JourneyFailure("dashboard config exposes no default repository")
    else:
        wait_for_default_agent_profile(api, timeout=timeout)

    # One task with the dashboard's default selections and no-publication
    # intent, deferred so it stays in flight without a provider credential:
    # Temporal holds the start and the cancellation below is observed on the
    # workflow's first task.
    # Preserve the cancellation window even if provider bootstrap uses its full
    # wait. Every admission retry must still carry this identical future task.
    scheduled_for = datetime.now(timezone.utc) + timedelta(
        seconds=defer_seconds + (0 if pre_upgrade_release else timeout)
    )
    title = f"single-user journey {label}"
    idempotency_key = f"single-user-journey-{label}-{uuid.uuid4().hex}"
    if repository:
        submission = pre_upgrade_submission(
            title=title,
            repository=repository,
            scheduled_for=scheduled_for,
            idempotency_key=idempotency_key,
        )
    else:
        submission = journey_submission(
            title=title,
            scheduled_for=scheduled_for,
            idempotency_key=idempotency_key,
        )
    created = (
        api.json("POST", "/api/executions", body=submission, expect=(200, 201))
        if pre_upgrade_release
        else submit_after_provider_bootstrap(api, submission, timeout=timeout)
    )
    workflow_id = created.get("workflowId") or ""
    if not workflow_id:
        raise JourneyFailure(f"submission returned no workflowId: {created}")
    redelivered = api.json(
        "POST", "/api/executions", body=submission, expect=(200, 201)
    )
    if redelivered.get("workflowId") != workflow_id:
        raise JourneyFailure(
            "redelivered submission created a second execution "
            f"({redelivered.get('workflowId')!r} != {workflow_id!r})"
        )
    log(f"submitted {workflow_id}; identical redelivery reused it")
    deferred = wait_for_deferred(api, workflow_id, timeout=timeout)
    run_id = deferred.get("runId") or created.get("runId") or ""
    namespace = deferred.get("namespace") or "default"

    state["artifact"] = attach_artifact(
        api,
        namespace=namespace,
        workflow_id=workflow_id,
        run_id=run_id,
        label=label,
    )

    # Recurring definition dispatched through run-now.
    name = f"single-user journey {label}"
    definition = api.json(
        "POST",
        "/api/recurring-workflows",
        body={
            "name": name,
            "cron": "0 6 * * *",
            "timezone": "UTC",
            "target": {
                "workflowType": "MoonMind.UserWorkflow",
                "title": name,
                "initialParameters": {
                    "task": {"instructions": "Single-user journey recurring check."},
                    **({"repository": repository} if repository else {}),
                    "publishMode": "none",
                },
            },
        },
        expect=(201,),
    )
    definition_id = str(definition["id"])
    run = dispatch_schedule(api, definition_id, timeout=timeout)
    dispatched = run["workflowId"]
    describe(api, dispatched)
    state["recurring"] = {"definitionId": definition_id, "name": name, **run}

    audience = f"operator-selected audience for {label}"
    preset_request = {
        "slug": f"single-user-journey-{label}-{uuid.uuid4().hex[:8]}",
        "title": f"single-user journey preset {label}",
        "description": "Single-user journey preset read back after restarts.",
        "inputs": [
            {
                "name": "audience",
                "label": "Audience",
                "type": "text",
                "required": True,
                "default": "default audience",
            }
        ],
        "steps": [{"instructions": "Write a report for {{ inputs.audience }}."}],
        **({"scope": "global"} if pre_upgrade_release else {}),
    }
    preset = api.json("POST", "/api/presets", body=preset_request, expect=(201,))
    if preset.get("slug") != preset_request["slug"]:
        raise JourneyFailure(f"preset creation changed its slug: {preset}")
    require_preset_scope(preset, pre_upgrade_release=pre_upgrade_release)
    expected_digest = journey_preset_digest(
        preset_request, pre_upgrade_release=pre_upgrade_release
    )
    if preset.get("presetDigest") != expected_digest:
        raise JourneyFailure(
            "created preset differs from the submitted journey contract"
        )
    state["preset"] = preset_identity(preset)
    if pre_upgrade_release:
        # Bind the one expected representation change before replacing the source.
        # Never rebaseline to whatever content/digest the candidate returns.
        state["presetInstanceDigest"] = journey_preset_digest(preset_request)
    state["presetApplication"] = {
        "inputs": {"audience": audience},
        "instructions": [f"Write a report for {audience}."],
    }
    log(f"preset {preset['slug']} saved ({preset.get('presetDigest')})")
    state["executions"] = [
        {
            "workflowId": workflow_id,
            "title": title,
            "cancel": True,
            "scheduledFor": scheduled_for.isoformat(),
        },
        # Dispatch is the recurring outcome; without a provider credential the
        # dispatched run cannot complete, so it is observed, not canceled.
        {"workflowId": dispatched, "title": name, "cancel": False},
    ]
    verify_preset(
        api, state, pre_upgrade_release=pre_upgrade_release, record_step_ids=True
    )


# These synthetic credentials prove owner-scoped storage and schedule binding,
# not provider readiness. Keep them on the built-in Codex API-key configuration
# so OpenCode's real background catalog/credential revalidation cannot consume
# the same manager lane as the controlled free-provider generation journey.
# Both upgrade revisions support the selected profile's Omnigent configuration.
OWNED_PROFILE = {
    "runtime_id": "codex_cli",
    "provider_id": "openai",
    "authentication_method": "api_key",
}


def save_secret(api: Api, slug: str) -> str:
    api.json(
        "POST",
        "/api/v1/secrets",
        body={"slug": slug, "plaintext": f"ghp_synthetic_{uuid.uuid4().hex}"},
        expect=(201,),
    )
    return slug


def save_owned_work(api: Api, *, timeout: float) -> dict[str, Any]:
    """Save one owner's secrets, connection, profile and schedule, and launch it.

    Every owner saves under the same names, so work that reached the wrong
    owner cannot pass for the right one. Each run is closed once its binding is
    checked: the keys are synthetic and the repository does not exist.
    """

    work: dict[str, Any] = {
        "name": OWNED_WORK,
        "secret": save_secret(api, OWNED_WORK),
        "privateSecret": save_secret(api, f"{OWNED_WORK}-{uuid.uuid4().hex[:8]}"),
        "repository": f"mm-journey-{uuid.uuid4().hex[:24]}/project",
    }
    connection = api.json(
        "POST",
        "/api/v1/repository-connections/pat",
        body={
            "requestId": f"{OWNED_WORK}-{uuid.uuid4().hex}",
            "connectionId": OWNED_WORK,
            "displayName": OWNED_WORK,
            "githubOwner": work["repository"].partition("/")[0],
            "token": f"github_pat_synthetic_{uuid.uuid4().hex}",
            "allowedOperations": ["read"],
        },
        expect=(201,),
    )
    preset = api.json(
        "GET",
        "/api/v1/provider-profiles/creation-preset?"
        + urllib.parse.urlencode(OWNED_PROFILE),
    )
    secret_roles = preset["fields"]["secret_ref_roles"]["value"]
    profile = api.json(
        "POST",
        "/api/v1/provider-profiles",
        body={
            "profile_id": OWNED_WORK,
            "account_label": OWNED_WORK,
            "is_default": False,
            "preset_version": preset["version"],
            "secret_refs": {
                role: f"db://{work['privateSecret']}" for role in secret_roles
            },
            **OWNED_PROFILE,
        },
        expect=(201,),
    )
    work["connectionId"] = connection["id"]
    work["profileId"] = profile["profile_id"]
    definition = api.json(
        "POST",
        "/api/recurring-workflows",
        body={
            "name": OWNED_WORK,
            "cron": "0 6 * * *",
            "timezone": "UTC",
            "target": {
                "workflowType": "MoonMind.UserWorkflow",
                "title": OWNED_WORK,
                "initialParameters": {
                    "task": {
                        "instructions": "Two-owner journey recurring check.",
                        "runtime": {"providerProfileRef": work["profileId"]},
                    },
                    "repository": {
                        "provider": "git",
                        "connectionRef": work["connectionId"],
                        "repository": {"name": work["repository"]},
                        "branch": {"name": "main"},
                    },
                    "publishMode": "none",
                },
            },
        },
        expect=(201,),
    )
    work["definitionId"] = str(definition["id"])
    work["runs"] = []
    run = launch_owned_schedule(api, work, timeout=timeout)
    work["artifact"] = attach_artifact(
        api,
        namespace=run["namespace"],
        workflow_id=run["workflowId"],
        run_id=run["temporalRunId"],
        label=OWNED_WORK,
    )
    work["saved"] = owned_work_view(api, work)
    log(f"schedule {work['definitionId']} launches with its connection and profile")
    return work


def launch_owned_schedule(
    api: Api, work: dict[str, Any], *, timeout: float
) -> dict[str, str]:
    """Launch the schedule, require a new run of it, and close that run."""

    # A scheduled run is named after the second it starts in.
    time.sleep(1)
    run = dispatch_schedule(api, work["definitionId"], timeout=timeout)
    if run["workflowId"] in {earlier["workflowId"] for earlier in work["runs"]}:
        raise JourneyFailure(
            f"schedule {work['definitionId']} answered with its earlier run "
            f"{run['workflowId']} instead of launching"
        )
    execution = describe(api, run["workflowId"])
    definition = (execution.get("recurrence") or {}).get("definitionId")
    if definition != work["definitionId"]:
        raise JourneyFailure(
            f"run {run['workflowId']} belongs to schedule {definition}, not "
            f"{work['definitionId']}"
        )
    run.update(namespace=execution["namespace"], temporalRunId=execution["runId"])
    work["runs"].append(run)
    settle(api, run["workflowId"], timeout=timeout)
    return run


def launch_binding(parameters: dict[str, Any]) -> dict[str, Any]:
    """The profile and connection recorded in a schedule's or run's parameters."""

    snapshot = parameters.get("agentProfileSnapshot") or {}
    repository = parameters.get("repository")
    return {
        "profile": snapshot.get("providerProfileRef"),
        "connection": (
            repository.get("connectionRef") if isinstance(repository, dict) else None
        ),
    }


def owned_works(state: dict[str, Any]) -> list[tuple[str | None, dict[str, Any]]]:
    """Each owner's id, with none for the single operator, and their work."""

    return [
        (None, state["ownedWork"]),
        *(
            (owner["ownerId"], owner["work"])
            for owner in state.get("owners", {}).values()
        ),
    ]


def owned_launches(state: dict[str, Any], launches: dict[str, Any]) -> None:
    """Require that each run started as its schedule's owner with its binding."""

    checked = 0
    for owner, work in owned_works(state):
        expected = {
            "profile": work["profileId"],
            "connection": work["connectionId"],
            "owner": owner,
        }
        for run in work["runs"]:
            launch = launches.get(run["workflowId"]) or {}
            found = {
                **launch_binding(launch.get("parameters") or {}),
                "owner": launch.get("owner"),
            }
            if found != expected:
                raise JourneyFailure(
                    f"run {run['workflowId']} started with {found}, expected {expected}"
                )
            checked += 1
    log(f"{checked} scheduled runs started with their saved profile and connection")


def settle(api: Api, workflow_id: str, *, timeout: float) -> None:
    """Close an execution that nothing in the journey is going to finish."""

    # A status may already read canceled while the run is still stopping, and an
    # open run makes the next launch of its schedule be skipped.
    if not describe(api, workflow_id).get("closeStatus"):
        # It may finish on its own first, which is as good.
        api.request(
            "POST",
            f"/api/executions/{quote(workflow_id)}/cancel",
            body={"reason": "The journey is done with this run."},
            expect=(200, 202, 409),
        )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        execution = describe(api, workflow_id)
        if execution.get("closeStatus"):
            log(f"execution {workflow_id} closed")
            return
        time.sleep(3)
    raise JourneyFailure(
        f"execution {workflow_id} did not close within {timeout:.0f}s "
        f"({sorted(execution_state(execution)[1])})"
    )


def listed(api: Api, path: str) -> list[dict[str, Any]]:
    body = api.json("GET", path)
    if isinstance(body, dict):
        body = body.get("items", body.get("connections"))
    if not isinstance(body, list):
        raise JourneyFailure(f"GET {path}: response is not a list")
    return body


def owned_work_view(api: Api, work: dict[str, Any]) -> dict[str, Any]:
    """What the owner reads back, without anything an upgrade may recompute."""

    def kept(source: dict[str, Any], *names: str) -> dict[str, Any]:
        return {name: source.get(name) for name in names}

    secrets = {item["slug"]: item for item in listed(api, "/api/v1/secrets")}
    definition = api.json("GET", f"/api/recurring-workflows/{work['definitionId']}")
    runs = api.json("GET", f"/api/recurring-workflows/{work['definitionId']}/runs")
    _, artifact = api.request(
        "GET", f"/api/artifacts/{quote(work['artifact']['artifactId'])}/download"
    )
    return {
        "secrets": {
            slug: (secrets.get(slug) or {}).get("status")
            for slug in (work["secret"], work["privateSecret"])
        },
        "connection": kept(
            api.json(
                "GET", f"/api/v1/repository-connections/{quote(work['connectionId'])}"
            ),
            "id",
            "displayName",
            "githubOwner",
            "credentialKind",
            "credentialRevision",
            "policyRevision",
            "allowedOperations",
            "lifecycle",
        ),
        "profile": kept(
            api.json("GET", f"/api/v1/provider-profiles/{quote(work['profileId'])}"),
            "profile_id",
            "runtime_id",
            "provider_id",
            "account_label",
            "secret_refs",
            "enabled",
            "is_default",
        ),
        "schedule": {
            **kept(definition, "id", "name", "cron", "timezone", "enabled"),
            **launch_binding(
                (definition.get("target") or {}).get("initialParameters") or {}
            ),
        },
        "runs": sorted(
            str(run.get("temporalWorkflowId")) for run in runs.get("items") or []
        ),
        "artifact": hashlib.sha256(artifact).hexdigest(),
    }


def owned_work_retained(api: Api, work: dict[str, Any]) -> None:
    """Require that the owner still reads exactly what they saved."""

    found = owned_work_view(api, work)
    if found != work["saved"]:
        changed = {
            key: {"saved": work["saved"].get(key), "found": value}
            for key, value in found.items()
            if value != work["saved"].get(key)
        }
        raise JourneyFailure(f"owned work changed: {json.dumps(changed)}")
    if found["artifact"] != work["artifact"]["sha256"]:
        raise JourneyFailure("the retained artifact is not the one that was saved")
    log(f"{work['name']} connection, profile, secrets, schedule and output retained")


def owned_schedule_still_launches(
    api: Api, work: dict[str, Any], *, timeout: float
) -> None:
    run = launch_owned_schedule(api, work, timeout=timeout)
    work["saved"]["runs"] = sorted([*work["saved"]["runs"], run["workflowId"]])
    owned_work_retained(api, work)
    log(f"the saved schedule launched {run['workflowId']} with its saved binding")


def foreign_requests(
    work: dict[str, Any], *, runs: bool
) -> list[tuple[str, str, str, str, Any]]:
    """Every way to list, read, edit or launch one owner's work by its id.

    Each entry is (id, an id nobody has, method, path, body); ``{id}`` marks
    where the id goes.
    """

    request_id = uuid.uuid4().hex
    connection, profile = work["connectionId"], work["profileId"]
    secret, definition = work["privateSecret"], work["definitionId"]
    nobody = "nobody-has-this"
    task = {
        "instructions": "Must not run.",
        "runtime": {"providerProfileRef": "{id}"},
    }
    routes = [
        (connection, nobody, "GET", "/api/v1/repository-connections/{id}", None),
        (
            connection,
            nobody,
            "PATCH",
            "/api/v1/repository-connections/{id}",
            {
                "requestId": f"edit-{request_id}",
                "expectedPolicyRevision": 1,
                "displayName": "taken",
            },
        ),
        (
            connection,
            nobody,
            "POST",
            "/api/v1/repository-connections/{id}/disable",
            {"requestId": f"disable-{request_id}"},
        ),
        (secret, nobody, "GET", "/api/v1/secrets/{id}/usage", None),
        (secret, nobody, "PUT", "/api/v1/secrets/{id}", {"plaintext": "taken"}),
        (secret, nobody, "DELETE", "/api/v1/secrets/{id}", None),
        (profile, nobody, "GET", "/api/v1/provider-profiles/{id}", None),
        (
            profile,
            nobody,
            "PATCH",
            "/api/v1/provider-profiles/{id}",
            {"account_label": "taken"},
        ),
        (
            profile,
            nobody,
            "POST",
            "/api/executions",
            {"type": "task", "payload": {"publishMode": "none", "task": task}},
        ),
        (profile, nobody, "DELETE", "/api/v1/provider-profiles/{id}", None),
        *(
            (
                definition,
                str(uuid.uuid4()),
                method,
                f"/api/recurring-workflows/{path}",
                body,
            )
            for method, path, body in (
                ("GET", "{id}", None),
                ("GET", "{id}/runs", None),
                ("PATCH", "{id}", {"version": 1, "enabled": False}),
                ("POST", "{id}/run", None),
                ("DELETE", "{id}", None),
            )
        ),
    ]
    if runs:
        output = work["artifact"]
        execution = output["workflowId"]
        listing = (
            f"/api/executions/{quote(output['namespace'])}/{{id}}/"
            f"{quote(output['runId'])}/artifacts"
        )
        routes += [
            *(
                (execution, f"mm:{uuid.uuid4()}", method, path, body)
                for method, path, body in (
                    ("GET", "/api/executions/{id}", None),
                    ("GET", listing, None),
                    ("POST", "/api/executions/{id}/cancel", {"reason": "taken"}),
                )
            ),
            *(
                (output["artifactId"], "art_nobody", "GET", path, None)
                for path in ("/api/artifacts/{id}", "/api/artifacts/{id}/download")
            ),
        ]
    return routes


def require_refused(api: Api, work: dict[str, Any], *, viewer: str, holder: str) -> int:
    """Require that another owner's work looks to ``viewer`` like no work at all.

    With login off the single operator reads every run by design, so their
    view of other people's runs is not a refusal to check.
    """

    runs = api.owner is not None
    lists = {
        "/api/v1/secrets": ("slug", work["privateSecret"]),
        "/api/v1/repository-connections": ("id", work["connectionId"]),
        "/api/v1/provider-profiles": ("profile_id", work["profileId"]),
        "/api/recurring-workflows": ("id", work["definitionId"]),
    }
    for path, (key, value) in lists.items():
        if value in {str(item.get(key)) for item in listed(api, path)}:
            raise JourneyFailure(f"{viewer} finds {holder}'s {value} in {path}")
    if runs and set(list_executions(api)) & {run["workflowId"] for run in work["runs"]}:
        raise JourneyFailure(f"{viewer} finds {holder}'s run in the execution list")

    routes = foreign_requests(work, runs=runs)
    for identifier, nobody, method, path, body in routes:
        answers = []
        for value in (identifier, nobody):
            status, payload = api.request(
                method,
                path.replace("{id}", quote(value)),
                body=json.loads(json.dumps(body).replace("{id}", value)),
                expect=tuple(range(200, 600)),
            )
            text = payload.decode(errors="replace")
            for spelling in (value, quote(value)):
                text = text.replace(spelling, "<id>")
            answers.append((status, text))
        status, text = answers[0]
        if method == "GET" and path.endswith(("/usage", "/artifacts")):
            # These two report on whatever name they are given.
            refused = status == 200
        else:
            # A request refused for its shape would say nothing about its owner.
            refused = 400 <= status < 500 and "not found" in text.lower()
        if answers[0] != answers[1] or not refused:
            raise JourneyFailure(
                f"{viewer} can tell {holder}'s {identifier} from a missing one: "
                f"{method} {path} answered {str(answers[0])[:300]}, and "
                f"{str(answers[1])[:300]} for an id nobody has"
            )
    return len(routes)


def two_owners(api: Api, state: dict[str, Any], *, timeout: float) -> None:
    """Add two people beside the operator and require that each sees only theirs.

    Two, because with login off the operator reads every run by design: only
    another person's view can show that runs and their output are private.
    """

    status, _ = api.as_owner("nobody").request(
        "GET", "/api/v1/secrets", expect=(200, 400)
    )
    if status != 400:
        raise JourneyFailure(
            "this API does not select owners; start it with "
            "tools/two_owner_journey_api.py"
        )
    holders = {"operator": (api, state["ownedWork"])}
    state["owners"] = {}
    for person in ("second", "third"):
        owner = str(uuid.uuid4())
        as_owner = api.as_owner(owner)
        for holder, (_, work) in holders.items():
            require_refused(as_owner, work, viewer=person, holder=holder)
        work = save_owned_work(as_owner, timeout=timeout)
        holders[person] = (as_owner, work)
        state["owners"][person] = {"ownerId": owner, "work": work}
    for key in ("connectionId", "profileId", "definitionId"):
        if len({work[key] for _, work in holders.values()}) != len(holders):
            raise JourneyFailure(f"two owners share one {key}")

    # One person's secret is not the operator's secret of the same name.
    second, second_work = holders["second"]
    second.json(
        "PUT",
        f"/api/v1/secrets/{quote(second_work['secret'])}/status",
        body={"status": "disabled"},
    )
    second_work["saved"]["secrets"][second_work["secret"]] = "disabled"

    checked = sum(
        require_refused(viewer_api, work, viewer=viewer, holder=holder)
        for viewer, (viewer_api, _) in holders.items()
        for holder, (_, work) in holders.items()
        if viewer != holder
    )
    for owner_api, work in holders.values():
        owned_work_retained(owner_api, work)
    log(f"{len(holders)} owners each reach only their own work ({checked} refusals)")


def owner_selection_off(api: Api, state: dict[str, Any]) -> None:
    """Require that the ordinary API ignores the rehearsal's owner cookie."""

    owner = state["owners"]["second"]["ownerId"]
    owned_work_retained(api, state["ownedWork"])
    owned_work_retained(api.as_owner(owner), state["ownedWork"])
    log("without the launcher, every request is the single operator's again")


def journey_preset_digest(
    request: dict[str, Any], *, pre_upgrade_release: bool = False
) -> str:
    """Bind this fixed one-step fixture to the source and instance digest contracts.

    The 2c67aeb9 source and candidate both normalize the omitted skill to auto,
    save an empty step annotation, and set maxStepCount=25. The source additionally
    hashes global/null scope. Production catalog/migration tests verify this
    narrow witness; the CI-host checker must remain stdlib-only.
    """

    payload = {
        "slug": request["slug"],
        "inputs": request["inputs"],
        "steps": [
            {
                "type": "skill",
                "instructions": request["steps"][0]["instructions"],
                "skill": {"id": "auto", "args": {}},
                "annotations": {},
            }
        ],
        "annotations": {},
        "requiredCapabilities": [],
        "maxStepCount": 25,
        **({"scope": "global", "scopeRef": None} if pre_upgrade_release else {}),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]


def require_preset_scope(
    preset: dict[str, Any], *, pre_upgrade_release: bool = False
) -> None:
    if pre_upgrade_release:
        if (
            preset.get("scope") != "global"
            or preset.get("scopeRef") is not None
            or preset.get("scope_ref") is not None
            or any(step.get("scope") is not None for step in preset.get("steps") or [])
        ):
            raise JourneyFailure("pre-upgrade preset was not saved with global scope")
        return

    def has_scope(value: Any) -> bool:
        if isinstance(value, dict):
            return any(
                key in {"scope", "scopeRef", "scope_ref"} or has_scope(item)
                for key, item in value.items()
            )
        return isinstance(value, list) and any(has_scope(item) for item in value)

    if has_scope(preset):
        raise JourneyFailure("instance preset exposes retired human scope")


def preset_identity(preset: dict[str, Any]) -> dict[str, Any]:
    """Authored content, excluding changing recency and derived UI metadata."""

    return {
        key: preset.get(key)
        for key in (
            "slug",
            "title",
            "description",
            "presetDigest",
            "inputs",
            "annotations",
            "requiredCapabilities",
            "tags",
            "releaseStatus",
            "reviewedBy",
            "reviewedAt",
        )
    } | {
        # The source response schema adds scope=null to a non-include step;
        # removing only that serialized field preserves the entire step contract.
        "steps": [
            {
                key: value
                for key, value in step.items()
                if key != "scope" or value is not None
            }
            for step in preset.get("steps") or []
        ],
    }


def verify_preset(
    api: Api,
    state: dict[str, Any],
    *,
    pre_upgrade_release: bool = False,
    record_step_ids: bool = False,
) -> None:
    saved = state.get("preset")
    if not saved:
        raise JourneyFailure("no preset recorded to verify")
    query = "?scope=global" if pre_upgrade_release else ""
    found = api.json("GET", f"/api/presets/{quote(saved['slug'])}{query}")
    require_preset_scope(found, pre_upgrade_release=pre_upgrade_release)
    expected = dict(saved)
    if not pre_upgrade_release and "presetInstanceDigest" in state:
        expected["presetDigest"] = state["presetInstanceDigest"]
    if preset_identity(found) != expected:
        raise JourneyFailure(
            f"preset {saved['slug']} changed: expected {expected}, found "
            f"{preset_identity(found)}"
        )
    application = state.get("presetApplication")
    if not application:
        raise JourneyFailure("no explicit preset application recorded to verify")
    expanded = api.json(
        "POST",
        f"/api/presets/{quote(saved['slug'])}:expand{query}",
        body={"inputs": application["inputs"]},
    )
    if not pre_upgrade_release:
        require_preset_scope(expanded)
    applied = expanded.get("appliedTemplate") or {}
    steps = expanded.get("steps") or []
    instructions = [step.get("instructions") for step in steps]
    step_ids = [step.get("id") for step in steps]
    if (
        applied.get("slug") != saved["slug"]
        or applied.get("presetDigest") != expected["presetDigest"]
        or applied.get("inputs") != application["inputs"]
        or instructions != application["instructions"]
        or not step_ids
        or not all(isinstance(step_id, str) and step_id for step_id in step_ids)
        or len(set(step_ids)) != len(step_ids)
        or applied.get("stepIds") != step_ids
        or (not record_step_ids and application.get("stepIds") != step_ids)
    ):
        raise JourneyFailure(f"preset {saved['slug']} expansion changed")
    if record_step_ids:
        application["stepIds"] = step_ids
    log(
        f"preset {saved['slug']} retained at {expected['presetDigest']} with explicit inputs"
    )


def credential(
    api: Api, state: dict[str, Any], *, label: str, pre_upgrade_release: bool = False
) -> None:
    """Store a synthetic credential and bind it through an instance setting.

    The account-era source release only accepts its scoped write route; the
    upgrade converts that row into the candidate's instance configuration.
    """

    slug = f"single-user-journey-{label}"
    plaintext = f"ghp_synthetic_{uuid.uuid4().hex}"
    api.json(
        "POST",
        "/api/v1/secrets",
        body={"slug": slug, "plaintext": plaintext, "details": {"journey": label}},
        expect=(201,),
    )
    api.json(
        "PATCH",
        "/api/v1/settings/workspace" if pre_upgrade_release else "/api/v1/settings",
        body={"changes": {SETTING_KEY: f"db://{slug}"}, "reason": "journey"},
    )
    state["credential"] = {"slug": slug, "plaintext": plaintext}
    log(f"synthetic credential {slug} stored and bound to {SETTING_KEY}")


def release(api: Api, state: dict[str, Any]) -> None:
    """Remove the setting override so later work does not use the synthetic token."""

    slug = state["credential"]["slug"]
    api.request(
        "DELETE",
        f"/api/v1/settings/{SETTING_KEY}",
        expect=(200, 204),
    )
    _, effective = api.request("GET", "/api/v1/settings/effective")
    if f"db://{slug}".encode() in effective:
        raise JourneyFailure(f"{SETTING_KEY} still resolves to db://{slug}")
    state["credential"]["released"] = True
    log(f"{SETTING_KEY} override removed")


def canceled(api: Api, state: dict[str, Any], *, timeout: float) -> None:
    """Confirm the dashboard canceled each deferred execution before it started."""

    executions = [item for item in state.get("executions") or [] if item.get("cancel")]
    if not executions:
        raise JourneyFailure("no executions recorded to cancel")
    for execution in executions:
        workflow_id = execution["workflowId"]
        requested = execution.get("cancelRequestedAt")
        if not requested:
            raise JourneyFailure(
                f"execution {workflow_id} was not canceled through the dashboard"
            )
        scheduled_for = execution.get("scheduledFor")
        if scheduled_for and datetime.fromisoformat(
            scheduled_for
        ) <= datetime.fromisoformat(requested):
            raise JourneyFailure(
                f"execution {workflow_id} reached its start time before the "
                "dashboard canceled it; raise --defer-seconds"
            )
    for execution in executions:
        wait_for_canceled(api, execution["workflowId"], timeout=timeout)
        execution["canceled"] = True
        log(f"execution {execution['workflowId']} canceled through the dashboard")


def conversion(state: dict[str, Any], *, api_log: Path) -> None:
    """Require an eligible guarded conversion outcome after an account-era upgrade."""

    text = api_log.read_text(errors="replace")
    outcomes = list(CONVERSION_OUTCOME.finditer(text))
    if not outcomes:
        raise JourneyFailure(
            f"no guarded single-user upgrade outcome in {api_log.name}"
        )
    latest = outcomes[-1]
    if latest["published"]:
        if latest["published"] != "eligible_conversion":
            raise JourneyFailure(
                "account-era data converted as "
                f"{latest['published']!r}, not as one eligible operator"
            )
        state["conversion"] = {
            "outcome": "published",
            "disposition": latest["published"],
        }
        log("guarded conversion published the eligible single-operator source")
        return
    if latest["deferred"]:
        raise JourneyFailure(f"guarded conversion deferred: {latest['deferred']}")
    reason = latest["blocked"]
    # Transform coverage is checked only after attribution found one eligible
    # operator, so this refusal already implies single-operator attribution.
    pending = PENDING_TRANSFORMS.search(latest["detail"] or "")
    if reason != "missing_transform_coverage" or not pending:
        raise JourneyFailure(
            f"guarded conversion refused ({reason}: {latest['detail'] or 'no detail'})"
        )
    names = sorted(name for name in pending["names"].split(",") if name)
    state["conversion"] = {
        "outcome": "blocked",
        "reason": reason,
        "pendingSubsystems": names,
    }
    raise JourneyFailure(
        "guarded conversion NOT published: the source is one eligible operator, "
        f"but subsystems {','.join(names)} have no registered transform; "
        "source data and operator access are preserved"
    )


def controller_conversion(
    state: dict[str, Any],
    *,
    repo: Path,
    project: str,
    compose_files: list[str],
    expected: str,
    timeout: float,
) -> None:
    """Require the controller's conversion check to pass on the running stack."""

    # Resolve the deployed checkout's controller, never the caller's.
    sys.path.insert(0, str(repo.resolve() / "deploy/controller"))
    import server as controller

    runner = controller.engine.subprocess_runner()
    base = controller.engine.compose_base(
        project=project,
        project_dir=str(repo.resolve()),
        compose_files=[str(Path(path).resolve()) for path in compose_files],
    )
    service = controller.CONVERSION_SERVICE
    observed = controller.engine.wait_for_services(
        runner, base, (service,), timeout_seconds=timeout
    )
    check = controller.single_user_conversion_check(
        runner, base, api_running=bool(observed["services"].get(service))
    )
    state["controllerConversion"] = check
    if (
        check.get("status") != "passed"
        or check.get("detail") != f"{expected} published"
    ):
        raise JourneyFailure(
            f"controller conversion check reported {check.get('status')}: "
            f"{check.get('detail')} (expected {expected} published)"
        )
    log(f"controller conversion check passed: {check['detail']}")


def generate_output(
    api: Api, state: dict[str, Any], *, label: str, timeout: float
) -> None:
    """Admit ordinary scratch work; only the worker's provider is controlled."""
    wait_for_default_agent_profile(api, timeout=timeout)
    marker = f"first-run-generated:{uuid.uuid4().hex}"
    submission = journey_submission(
        title=f"Generated scratch report {label}",
        scheduled_for=datetime.now(timezone.utc),
        idempotency_key=marker,
    )
    submission["payload"].pop("schedule")
    submission["payload"]["task"]["instructions"] = (
        f"Create report.md with a report of the SHA-256 of this request marker: {marker}. "
        "Save the result in MoonMind without publishing or using a repository."
    )
    created = api.json("POST", "/api/executions", body=submission, expect=(200, 201))
    workflow_id = created.get("workflowId")
    if not workflow_id:
        raise JourneyFailure("generated task returned no workflow identity")
    state["generatedOutput"] = {"workflowId": workflow_id, "marker": marker}
    repeated = api.json("POST", "/api/executions", body=submission, expect=(200, 201))
    if repeated.get("workflowId") != workflow_id:
        raise JourneyFailure("generated task redelivery created another execution")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        execution = describe(api, workflow_id)
        _, statuses = execution_state(execution)
        if statuses & (TERMINAL_FAILURE | CANCELED):
            raise JourneyFailure(
                f"generated compute failed: {execution.get('summary')!r}"
            )
        if statuses & COMPLETED:
            verify_generated_output(api, state)
            return
        time.sleep(3)
    raise JourneyFailure("generated task did not complete within the bounded wait")


def verify_generated_output(
    api: Api, state: dict[str, Any], *, cleanup_receipt: Path | None = None
) -> None:
    """Check actual compute, saved archive, owned cleanup and downloaded bytes."""
    generated = state.get("generatedOutput") or {}
    workflow_id, marker = generated.get("workflowId"), generated.get("marker")
    if not workflow_id or not re.fullmatch(
        r"first-run-generated:[0-9a-f]{32}", marker or ""
    ):
        raise JourneyFailure("generated task identity is missing")
    execution = describe(api, workflow_id)
    _, statuses = execution_state(execution)
    if not statuses & COMPLETED or statuses & (TERMINAL_FAILURE | CANCELED):
        raise JourneyFailure("generated compute has no successful terminal execution")
    run_id = execution.get("runId")
    namespace = execution.get("namespace") or "default"
    if not run_id:
        raise JourneyFailure("generated task has no run identity")
    listed = api.json(
        "GET",
        f"/api/executions/{quote(namespace)}/{quote(workflow_id)}/{quote(run_id)}/artifacts",
    )
    artifacts = listed.get("artifacts") or []

    def read_named(name: str) -> list[tuple[str, dict[str, Any]]]:
        found = []
        for artifact in artifacts:
            if (artifact.get("metadata") or {}).get("name") != name:
                continue
            if str(artifact.get("status")).lower() != "complete":
                raise JourneyFailure(f"generated {name} artifact is incomplete")
            artifact_id = artifact.get("artifact_id")
            if not artifact_id:
                raise JourneyFailure(f"generated {name} has no artifact identity")
            payload = api.json("GET", f"/api/artifacts/{quote(artifact_id)}/download")
            if not isinstance(payload, dict):
                raise JourneyFailure(f"generated {name} is not an evidence object")
            found.append((artifact_id, payload))
        return found

    computes = [
        (ref, item)
        for ref, item in read_named("first-run-generated-compute.json")
        if item.get("marker") == marker
    ]
    # A lost artifact-write acknowledgement can leave identical receipts;
    # conflicting computations are never collapsed into a successful result.
    computes = list(
        {
            json.dumps(item, sort_keys=True): (ref, item) for ref, item in computes
        }.values()
    )
    if len(computes) != 1:
        raise JourneyFailure(
            "generated compute must have one consistent accepted provider receipt"
        )
    _, compute = computes[0]
    if compute.get("exitCode") != 0 or compute.get("outputPath") != "report.md":
        raise JourneyFailure("generated compute command did not succeed")
    if compute.get("workflowId") != workflow_id or compute.get("runId") != run_id:
        raise JourneyFailure("generated compute belongs to another execution")
    if not all(
        compute.get(key) for key in ("bindingId", "sessionId", "hostId", "workspaceId")
    ):
        raise JourneyFailure(
            "generated compute lacks admitted host/session/workspace authority"
        )
    checkpoints = [
        (ref, item)
        for ref, item in read_named("step_execution_checkpoint")
        if item.get("boundary") == "after_execution"
        and all(
            (item.get("source") or {}).get(key) == compute.get(key)
            for key in ("workflowId", "runId", "logicalStepId", "executionOrdinal")
        )
    ]
    # Saves may upload equivalent archives before an acknowledgement is lost.
    # The cleanup owner independently checks authoritative binding save refs.
    if (
        not checkpoints
        or len(
            {
                (item.get("workspace") or {}).get("archiveDigest")
                for _, item in checkpoints
            }
        )
        != 1
    ):
        raise JourneyFailure(
            "generated compute has no consistent matching saved checkpoint"
        )
    checkpoint_id, checkpoint = checkpoints[0]
    workspace = checkpoint.get("workspace") or {}
    archive_ref, archive_digest = workspace.get("archiveRef"), workspace.get(
        "archiveDigest"
    )
    if not isinstance(archive_ref, str) or not archive_ref.startswith("artifact://"):
        raise JourneyFailure("generated save has no durable archive reference")
    cleanups = [
        item
        for _, item in read_named("generic-host-cleanup.json")
        if item.get("bindingId") == compute["bindingId"]
    ]
    if not cleanups:
        raise JourneyFailure("generated host has no cleanup evidence")
    # A retry after lease cleanup can emit a receipt without a host section.
    # Keep the successful original, but never ignore contradictory host evidence.
    hosts = [
        (item.get("results") or {}).get("host")
        for item in cleanups
        if "host" in (item.get("results") or {})
    ]
    if not hosts or any(
        not isinstance(host, dict) or host.get(key) is not True
        for host in hosts
        for key in ("containerRemoved", "stateVolumeRemoved")
    ):
        raise JourneyFailure("generated execution host cleanup is not confirmed")
    if cleanup_receipt is not None:
        try:
            receipt = json.loads(cleanup_receipt.read_text())
        except (OSError, ValueError) as exc:
            raise JourneyFailure(
                "owned workspace cleanup receipt is unavailable"
            ) from exc
        if (
            not isinstance(receipt, dict)
            or any(
                receipt.get(key) != compute[key] for key in ("bindingId", "workspaceId")
            )
            or receipt.get("workspaceRemoved") is not True
            or receipt.get("hostRemoved") is not True
        ):
            raise JourneyFailure(
                "owned workspace cleanup does not match generated execution"
            )
    _, archive_bytes = api.request(
        "GET",
        f"/api/artifacts/{quote(archive_ref.removeprefix('artifact://'))}/download",
    )
    if "sha256:" + hashlib.sha256(archive_bytes).hexdigest() != archive_digest:
        raise JourneyFailure("generated saved archive digest changed")
    expected = (
        f"# Generated scratch report\n\nRequest: {marker}\n"
        f"SHA-256: {hashlib.sha256(marker.encode()).hexdigest()}\n"
    ).encode()
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes)) as archive:
            member = archive.getmember("report.md")
            if not member.isfile() or member.size != len(expected):
                raise JourneyFailure("generated report has invalid type or size")
            stream = archive.extractfile(member)
            content = stream.read(len(expected) + 1) if stream else b""
    except (tarfile.TarError, KeyError, OSError) as exc:
        raise JourneyFailure("generated save has no readable report.md") from exc
    if content != expected or hashlib.sha256(content).hexdigest() != compute.get(
        "sha256"
    ):
        raise JourneyFailure("download differs from actual generated compute bytes")
    generated.update(
        {
            key: compute[key]
            for key in ("bindingId", "sessionId", "hostId", "workspaceId", "sha256")
        }
    )
    generated.update(
        {
            "runId": run_id,
            "namespace": namespace,
            "checkpointRef": f"artifact://{checkpoint_id}",
            "archiveRef": archive_ref,
            "archiveDigest": archive_digest,
        }
    )
    if cleanup_receipt is not None:
        generated["downloadAfterCleanup"] = True
    log(
        "generated compute, durable save and download verified"
        + (
            " after owned workspace cleanup"
            if cleanup_receipt
            else " before workspace cleanup"
        )
    )


def verify(
    api: Api, state: dict[str, Any], *, pre_upgrade_release: bool = False
) -> None:
    credential = state.get("credential")
    if not credential:
        raise JourneyFailure("no credential recorded to verify")
    slug, plaintext = credential["slug"], credential["plaintext"]
    _, listed = api.request("GET", "/api/v1/secrets")
    if slug.encode() not in listed:
        raise JourneyFailure(f"credential {slug} is missing")
    if plaintext.encode() in listed:
        raise JourneyFailure("credential listing exposes plaintext")
    # Both the account-era source and the candidate serve this unscoped read.
    _, effective = api.request("GET", "/api/v1/settings/effective")
    if f"db://{slug}".encode() not in effective:
        raise JourneyFailure(f"{SETTING_KEY} no longer resolves to db://{slug}")
    _, usage = api.request("GET", f"/api/v1/secrets/{quote(slug)}/usage")
    if SETTING_KEY.encode() not in usage or plaintext.encode() in usage:
        raise JourneyFailure(f"credential {slug} usage is missing or unredacted")
    log(f"credential {slug} and its setting binding retained without plaintext")

    recurring = state["recurring"]
    definition = api.json(
        "GET", f"/api/recurring-workflows/{recurring['definitionId']}"
    )
    if definition.get("name") != recurring["name"]:
        raise JourneyFailure(f"recurring definition changed: {definition}")
    runs = api.json("GET", f"/api/recurring-workflows/{recurring['definitionId']}/runs")
    if not any(
        str(run.get("id")) == recurring["runId"]
        and run.get("temporalWorkflowId") == recurring["workflowId"]
        for run in runs.get("items") or []
    ):
        raise JourneyFailure("recurring run history lost its dispatched execution")
    log(f"recurring definition {recurring['definitionId']} and run retained")

    for execution in state["executions"]:
        found = describe(api, execution["workflowId"])
        _, values = execution_state(found)
        if execution.get("canceled") and not values & CANCELED:
            raise JourneyFailure(
                f"execution {execution['workflowId']} lost its canceled state: "
                f"{sorted(values)}"
            )
    log("executions retained with their terminal state")

    artifact = state["artifact"]
    _, content = api.request(
        "GET", f"/api/artifacts/{quote(artifact['artifactId'])}/download"
    )
    if hashlib.sha256(content).hexdigest() != artifact["sha256"]:
        raise JourneyFailure(f"artifact {artifact['artifactId']} bytes changed")
    log(f"artifact {artifact['artifactId']} bytes retained")
    verify_preset(api, state, pre_upgrade_release=pre_upgrade_release)


_VECTOR_SERVICE_NAME_RE = re.compile(
    r"qdrant|milvus|vector[-_ ]?(db|store|service|index)|embeddings?|pgvector",
    re.IGNORECASE,
)


#: The #4105 retirement diagnostic raised by ``reject_retired_vector_fields``
#: for the probe's ``payload.rag`` requirement. The probe carries none of this
#: text, so an echoed-input validation error cannot satisfy it.
RETIRED_VECTOR_DIAGNOSTIC = (
    "payload.rag has been retired (MoonLadderStudios/MoonMind#4105)"
)
EXECUTION_IDENTITY_KEYS = frozenset(
    {"workflowId", "workflow_id", "workflowid", "runId", "run_id"}
)


def vector_free_retired_probe(marker: str = "") -> dict[str, Any]:
    """Task-envelope payload carrying an explicit retired vector requirement.

    MoonLadderStudios/MoonMind#4114: the shape mirrors the hermetic
    rejection contract (``reject_retired_vector_fields`` from #4105) so the
    live ``POST /api/executions`` request boundary must reject it with 422
    before scheduling. The unit suite imports this exact payload and asserts
    the production admission path raises (4105); the live phase below
    asserts the same over HTTP with no consequential execution identity.
    ``marker`` makes the probe's instructions unique so a persisted
    execution can be found afterwards.
    """

    instructions = "vector-free journey retired probe"
    if marker:
        instructions = f"{instructions} {marker}"
    return {
        "type": "workflow",
        "payload": {
            "rag": {"collections": ["docs"], "required": True},
            "workflow": {
                "instructions": instructions,
                "steps": [
                    {
                        "id": "step-1",
                        "title": "Step",
                        "type": "skill",
                        "skill": {
                            "id": "noop",
                            "inputs": {},
                            "inputContractDigest": "sha256:saved",
                        },
                    }
                ],
            },
        },
    }


def _retired_backend_keys(value: Any, path: str = "") -> list[str]:
    """Return every mapping key, at any depth, naming a retired backend."""

    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            key_path = f"{path}.{key}" if path else str(key)
            if _VECTOR_SERVICE_NAME_RE.search(str(key)):
                found.append(key_path)
            found.extend(_retired_backend_keys(item, key_path))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_retired_backend_keys(item, f"{path}[{index}]"))
    return found


def _execution_identities(value: Any) -> list[str]:
    """Return execution identity values at any depth of an error response."""

    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in EXECUTION_IDENTITY_KEYS and item:
                found.append(f"{key}={item!r}")
            else:
                found.extend(_execution_identities(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(_execution_identities(item))
    return found


def list_executions(api: Api) -> dict[str, dict[str, Any]]:
    """Return every listed execution keyed by workflow id, all pages."""

    executions: dict[str, dict[str, Any]] = {}
    token = ""
    for _ in range(50):
        path = "/api/executions?source=temporal&pageSize=200"
        if token:
            path += f"&nextPageToken={quote(token)}"
        page = api.json("GET", path)
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise JourneyFailure(f"execution list is not readable: {page!r}")
        for item in page["items"]:
            if isinstance(item, dict) and item.get("workflowId"):
                executions[str(item["workflowId"])] = item
        token = str(page.get("nextPageToken") or "")
        if not token:
            return executions
    raise JourneyFailure("execution list did not finish paginating")


def vector_free(api: Api, state: dict[str, Any]) -> None:
    """Prove the running instance is vector-free at its live boundaries."""

    _, raw_health = api.request("GET", "/healthz", expect=(200,))
    try:
        health = json.loads(raw_health or b"null")
    except json.JSONDecodeError as exc:
        raise JourneyFailure("/healthz response is not JSON") from exc
    if not isinstance(health, dict) or health.get("status") != "ok":
        raise JourneyFailure(f"/healthz is not healthy: {health!r}")
    retired_keys = _retired_backend_keys(health)
    if retired_keys or any(
        key in json.dumps(health).lower()
        for key in ("qdrant", "vector_store", "vector-store", "vectorstore")
    ):
        raise JourneyFailure(
            f"/healthz wires a retired vector backend {retired_keys}: {health!r}"
        )
    log("healthz ok with no vector backend")

    _, raw_spec = api.request("GET", "/openapi.json", expect=(200,))
    try:
        spec = json.loads(raw_spec or b"null")
    except json.JSONDecodeError as exc:
        raise JourneyFailure("/openapi.json response is not JSON") from exc
    paths = spec.get("paths", {}) if isinstance(spec, dict) else {}
    if not isinstance(paths, dict) or not paths:
        raise JourneyFailure("/openapi.json exposes no paths")
    offenders = [path for path in paths if _VECTOR_SERVICE_NAME_RE.search(str(path))]
    if offenders:
        raise JourneyFailure(
            f"served API contract exposes vector-backend paths: {offenders}"
        )
    log(f"openapi ok with no vector-backend path ({len(paths)} paths)")

    marker = f"vector-free-probe-{uuid.uuid4().hex}"
    before = list_executions(api)
    _, raw_error = api.request(
        "POST",
        "/api/executions",
        body=vector_free_retired_probe(marker),
        expect=(422,),
    )
    try:
        error = json.loads(raw_error or b"null")
    except json.JSONDecodeError:
        error = None
    detail = error.get("detail") if isinstance(error, dict) else None
    if not (
        isinstance(detail, dict)
        and detail.get("code") == "invalid_execution_request"
        and RETIRED_VECTOR_DIAGNOSTIC in str(detail.get("message") or "")
    ):
        raise JourneyFailure(
            "retired vector submission was rejected without the retirement "
            f"diagnostic: {(raw_error or b'').decode(errors='replace')[:800]!r}"
        )
    identities = _execution_identities(error)
    if identities:
        raise JourneyFailure(
            "retired vector submission created an execution identity "
            f"despite rejection: {identities}"
        )
    after = list_executions(api)
    persisted = [
        workflow_id
        for workflow_id, item in after.items()
        if workflow_id not in before
        and marker in json.dumps(item) + json.dumps(describe(api, workflow_id))
    ]
    if persisted:
        raise JourneyFailure(
            f"retired vector submission persisted executions despite rejection: "
            f"{persisted}"
        )
    state["vector_free"] = {
        "healthz": "ok",
        "openapiPaths": len(paths),
        "retiredRejected": True,
    }
    log("retired vector submission rejected with no execution created")


def _stack_actions(api: Api) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    stack = api.json("GET", DEPLOYMENT_STACK_PATH)
    actions = stack.get("recentActions") if isinstance(stack, dict) else None
    if not isinstance(actions, list):
        raise JourneyFailure(
            f"Settings Operations stack state is not readable: {stack!r}"
        )
    return stack, [action for action in actions if isinstance(action, dict)]


def _workflow_rows(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [action for action in actions if action.get("owner") != "controller"]


def _workflow_history(actions: list[dict[str, Any]]) -> list[str]:
    return sorted(str(row.get("runDetailUrl")) for row in _workflow_rows(actions))


def _require_no_new_workflow_updates(
    state: dict[str, Any], actions: list[dict[str, Any]]
) -> None:
    """Workflow-backed rows stay read-only history, never a revived engine."""

    recorded = state.get("workflowHistory")
    if not isinstance(recorded, list):
        raise JourneyFailure("no controller_absent observation was recorded")
    urls = _workflow_history(actions)
    if urls != sorted(recorded):
        raise JourneyFailure(
            "Settings Operations lists workflow-backed updates other than the "
            f"recorded history ({urls} != {sorted(recorded)}); a workflow was created"
        )


def controller_absent(api: Api, state: dict[str, Any], *, label: str) -> None:
    """Without a controller the dashboard reports the host repair route."""

    stack, actions = _stack_actions(api)
    controller_state = stack.get("controller") or {}
    if controller_state.get("installed"):
        raise JourneyFailure(
            f"the controller is already installed before the journey installs it: {controller_state!r}"
        )
    history = _workflow_history(actions)
    targets = api.json(
        "GET", f"/api/v1/operations/deployment/image-targets?stack={DEPLOYMENT_STACK}"
    )
    repositories = targets.get("repositories") if isinstance(targets, dict) else None
    if not repositories:
        raise JourneyFailure(f"Settings Operations offers no image target: {targets!r}")
    repository = str(repositories[0]["repository"])
    status, payload = api.request(
        "POST",
        "/api/v1/operations/deployment/update",
        body={
            "stack": DEPLOYMENT_STACK,
            "image": {
                "repository": repository,
                "reference": f"journey-absent-{label}-{uuid.uuid4().hex[:8]}",
            },
            "mode": "changed_services",
            "reason": f"single-user journey {label}: no controller installed",
        },
        expect=(202, 503),
    )
    answer = json.loads(payload or b"null")
    if status == 202:
        raise JourneyFailure(
            "without an installed controller Settings Operations accepted an "
            f"update through another updater (workflow fallback): {answer!r}"
        )
    detail = answer.get("detail") if isinstance(answer, dict) else None
    if not isinstance(detail, dict) or (
        detail.get("code") != "deployment_controller_not_installed"
        or detail.get("repairCommand") != "./tools/update-moonmind.sh"
    ):
        raise JourneyFailure(
            f"the refused update did not name the host repair route: {answer!r}"
        )
    _, after = _stack_actions(api)
    state["workflowHistory"] = history
    _require_no_new_workflow_updates(state, after)
    # The dashboard later submits this unpublished tag to the controller.
    state["controller"] = {
        "repository": repository,
        "reference": f"journey-controller-{label}-{uuid.uuid4().hex[:8]}",
    }
    log("Settings Operations refused the update with the host repair route")


def controller_ready(api: Api, state: dict[str, Any], *, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    controller: dict[str, Any] = {}
    while time.monotonic() < deadline:
        stack, actions = _stack_actions(api)
        controller = stack.get("controller") or {}
        if controller.get("installed") and controller.get("reachable"):
            if any(action.get("owner") == "controller" for action in actions):
                raise JourneyFailure(
                    "the controller already owns an operation before the "
                    "dashboard submitted one"
                )
            _require_no_new_workflow_updates(state, actions)
            log("Settings Operations reaches the installed controller")
            return
        time.sleep(3)
    raise JourneyFailure(
        "Settings Operations never reported the installed controller as "
        f"reachable: {controller!r}"
    )


def _require_controller_answer(name: str, answer: Any, operation_id: str) -> None:
    if not isinstance(answer, dict) or answer.get("owner") != "controller":
        raise JourneyFailure(
            f"the dashboard {name} was not answered by the controller: {answer!r}"
        )
    if answer.get("operationId") != operation_id:
        raise JourneyFailure(
            f"the dashboard {name} named operation {answer.get('operationId')!r}, "
            f"not {operation_id!r}"
        )
    if answer.get("workflowId") or answer.get("taskId"):
        raise JourneyFailure(
            f"the dashboard {name} created workflow {answer.get('workflowId')!r} "
            "for a controller operation"
        )


def controller(api: Api, state: dict[str, Any]) -> None:
    """Confirm the dashboard journey left one controller-owned operation."""

    record = state.get("controller") or {}
    operation_id = str(record.get("operationId") or "")
    if not operation_id.startswith("ui-"):
        raise JourneyFailure(
            f"the dashboard recorded no Settings Operations controller operation: {record!r}"
        )
    _require_controller_answer("submission", record.get("submission"), operation_id)
    _require_controller_answer("retry", record.get("retry"), operation_id)
    if record.get("reloadedOperationId") != operation_id:
        raise JourneyFailure(
            f"the dashboard reload did not reconnect to operation {operation_id}"
        )
    if record.get("dashboardSubmissions") != 1:
        raise JourneyFailure(
            f"the dashboard submitted {record.get('dashboardSubmissions')} updates; "
            "reconnecting must not submit again"
        )
    stack, actions = _stack_actions(api)
    controller_state = stack.get("controller") or {}
    if not (controller_state.get("installed") and controller_state.get("reachable")):
        raise JourneyFailure(
            f"the controller is no longer reachable: {controller_state!r}"
        )
    owned = [action for action in actions if action.get("owner") == "controller"]
    if [action.get("operationId") for action in owned] != [operation_id]:
        raise JourneyFailure(
            "expected one mutation owner, the dashboard's operation "
            f"{operation_id}; the controller lists "
            f"{[action.get('operationId') for action in owned]}"
        )
    operation = owned[0]
    requested = f"{record['repository']}:{record['reference']}"
    if operation.get("requestedImage") != requested:
        raise JourneyFailure(
            f"operation {operation_id} targets {operation.get('requestedImage')!r}, "
            f"not the dashboard's {requested!r}"
        )
    if operation.get("status") != "FAILED" or operation.get("installedImage"):
        raise JourneyFailure(
            f"operation {operation_id} reports {operation.get('status')} with "
            f"installed {operation.get('installedImage')!r}; a controller without "
            "Docker cannot have installed anything"
        )
    if not str(operation.get("errorSummary") or "").startswith("attempt 1:"):
        raise JourneyFailure(
            f"the retry lost the first failure: {operation.get('errorSummary')!r}"
        )
    if int(operation.get("attemptGroup") or 0) < 2:
        raise JourneyFailure(
            f"the retry of {operation_id} started no fresh attempt group "
            f"(attempt group {operation.get('attemptGroup')!r})"
        )
    _require_no_new_workflow_updates(state, actions)
    log(
        f"controller operation {operation_id} is the only mutation owner; retry "
        "kept the first failure and no workflow-backed update was created"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "phase",
        choices=(
            "populate",
            "generate",
            "generated_verify",
            "access",
            "access_denied",
            "canceled",
            "credential",
            "verify",
            "release",
            "vector_free",
            "owned_work",
            "owned_work_retained",
            "owned_schedule",
            "owned_launches",
            "two_owners",
            "owner_selection_off",
            "conversion",
            "controller_conversion",
            "controller_absent",
            "controller_ready",
            "controller",
        ),
    )
    parser.add_argument("--api-base", required=True)
    parser.add_argument("--state-file", required=True, type=Path)
    parser.add_argument("--label", default="fresh")
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument("--defer-seconds", type=float, default=150.0)
    parser.add_argument("--api-log", type=Path)
    parser.add_argument(
        "--launches", type=Path, help="Output of tools/two_owner_journey_launches.py."
    )
    parser.add_argument("--cleanup-receipt", type=Path)
    parser.add_argument("--operator-host", help="published Host for direct-backend probes")
    parser.add_argument(
        "--repo", type=Path, help="deployed checkout (controller_conversion)"
    )
    parser.add_argument("--project", help="Compose project (controller_conversion)")
    parser.add_argument(
        "--compose-file",
        action="append",
        default=[],
        help="selected Compose file, repeated in order (controller_conversion)",
    )
    parser.add_argument(
        "--expect", help="published disposition (controller_conversion)"
    )
    parser.add_argument(
        "--pre-upgrade-release",
        action="store_true",
        help="populate or verify the source release before the upgrade replaces it",
    )
    args = parser.parse_args(argv)

    api = Api(args.api_base)
    state: dict[str, Any] = {}
    # These phases start a journey's state; every later phase reads it.
    if args.phase not in {"populate", "controller_absent", "access_denied"}:
        # A fresh install checks its controller result before populating.
        if args.phase != "controller_conversion" or args.state_file.exists():
            state = json.loads(args.state_file.read_text())
    try:
        if args.phase == "populate":
            populate(
                api,
                state,
                label=args.label,
                timeout=args.timeout,
                defer_seconds=args.defer_seconds,
                pre_upgrade_release=args.pre_upgrade_release,
            )
        elif args.phase == "generate":
            generate_output(api, state, label=args.label, timeout=args.timeout)
        elif args.phase == "access":
            operator_access(api, state)
        elif args.phase == "access_denied":
            if not args.operator_host:
                raise JourneyFailure("access_denied requires --operator-host")
            direct_backend_access(api, state, operator_host=args.operator_host)
        elif args.phase == "generated_verify":
            if args.cleanup_receipt is None:
                raise JourneyFailure("generated_verify requires --cleanup-receipt")
            verify_generated_output(api, state, cleanup_receipt=args.cleanup_receipt)
        elif args.phase == "canceled":
            canceled(api, state, timeout=args.timeout)
        elif args.phase == "conversion":
            if args.api_log is None:
                raise JourneyFailure("conversion needs --api-log")
            conversion(state, api_log=args.api_log)
        elif args.phase == "controller_conversion":
            if not (args.repo and args.project and args.compose_file and args.expect):
                raise JourneyFailure(
                    "controller_conversion needs --repo, --project, --compose-file "
                    "and --expect"
                )
            controller_conversion(
                state,
                repo=args.repo,
                project=args.project,
                compose_files=args.compose_file,
                expected=args.expect,
                timeout=args.timeout,
            )
        elif args.phase == "credential":
            credential(
                api,
                state,
                label=args.label,
                pre_upgrade_release=args.pre_upgrade_release,
            )
        elif args.phase == "verify":
            verify(api, state, pre_upgrade_release=args.pre_upgrade_release)
        elif args.phase == "vector_free":
            vector_free(api, state)
        elif args.phase == "owned_work":
            # Leave nothing running for the upgrade to interrupt.
            settle(api, state["recurring"]["workflowId"], timeout=args.timeout)
            state["ownedWork"] = save_owned_work(api, timeout=args.timeout)
        elif args.phase == "owned_work_retained":
            owned_work_retained(api, state["ownedWork"])
        elif args.phase == "owned_schedule":
            owned_schedule_still_launches(api, state["ownedWork"], timeout=args.timeout)
        elif args.phase == "owned_launches":
            if args.launches is None:
                raise JourneyFailure("owned_launches requires --launches")
            owned_launches(state, json.loads(args.launches.read_text()))
        elif args.phase == "two_owners":
            two_owners(api, state, timeout=args.timeout)
        elif args.phase == "owner_selection_off":
            owner_selection_off(api, state)
        elif args.phase == "controller_absent":
            controller_absent(api, state, label=args.label)
        elif args.phase == "controller_ready":
            controller_ready(api, state, timeout=args.timeout)
        elif args.phase == "controller":
            controller(api, state)
        else:
            release(api, state)
    except JourneyFailure as exc:
        print(f"single-user-journey: FAILED ({args.phase}): {exc}", file=sys.stderr)
        return 1
    finally:
        if state:
            args.state_file.parent.mkdir(parents=True, exist_ok=True)
            args.state_file.write_text(json.dumps(state, indent=2))
    log(f"{args.phase} passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
