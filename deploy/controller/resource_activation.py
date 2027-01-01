"""Scoped package activation within the deployment controller's stack lock."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import engine

SERVICES = ("api", "temporal-worker-agent-runtime")
KEY = "MOONMIND_RUNTIME_RESOURCES_DIGEST"
MOUNT = "/run/moonmind/runtime-resources"
PREFIX = "MOONMIND_RESOURCE_ACTIVATION="
HELPER = "moonmind.config.runtime_resources_activation"
DIGEST = re.compile(r"[a-f0-9]{64}")
IMAGE = re.compile(r"(?:[^\s]+@)?sha256:[a-f0-9]{64}")


class ActivationRefused(ValueError):
    """The requested activation cannot be admitted or verified."""


class ActivationRestored(ActivationRefused):
    """The admitted operation failed, but the original package was restored."""


class ActivationUnverified(ActivationRefused):
    """A previous mutation may still be in effect or rollback incomplete."""


def validate_request(body):
    allowed = {
        "stack",
        "currentDigest",
        "targetDigest",
        "sessionKey",
        "principalType",
        "principalId",
        "operationId",
    }
    if set(body) - allowed:
        raise ActivationRefused("Unsupported activation fields")
    for field in ("currentDigest", "targetDigest"):
        if not isinstance(body.get(field), str) or not DIGEST.fullmatch(body[field]):
            raise ActivationRefused("Invalid resource package identity")
    if not re.fullmatch(
        r"[A-Za-z_][A-Za-z0-9_]{0,127}", str(body.get("sessionKey", ""))
    ):
        raise ActivationRefused("Invalid session setting name")
    if body.get("principalType") not in ("user", "service", "system"):
        raise ActivationRefused("Invalid registry authorization principal")
    if (
        not isinstance(body.get("principalId"), str)
        or not 0 < len(body["principalId"]) <= 255
        or any(ord(c) < 32 for c in body["principalId"])
    ):
        raise ActivationRefused("Invalid registry authorization principal")
    if not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,119}", str(body.get("stack", ""))
    ):
        raise ActivationRefused("Invalid deployment identity")
    return {
        key: body[key]
        for key in (
            "currentDigest",
            "targetDigest",
            "sessionKey",
            "principalType",
            "principalId",
        )
    }


def config_fingerprint(config, current, target, *, installed_image):
    """Only package identity may change, on exactly the declared consumers."""
    services = config.get("services")
    if not isinstance(services, dict) or not all(name in services for name in SERVICES):
        raise ActivationRefused("Resource package consumers are missing")
    seen = set()
    for name, service in services.items():
        if name in SERVICES and service.get("image") != installed_image:
            raise ActivationRefused(
                "Resource consumer Compose image is not the installed immutable image"
            )
        env = service.get("environment") or {}
        if KEY not in env:
            continue
        if name not in SERVICES or env[KEY] not in (current, target):
            raise ActivationRefused("Unexpected resource package consumer or identity")
        seen.add(name)
        env[KEY] = "activation-identity"
    if seen != set(SERVICES):
        raise ActivationRefused(
            "Resource package identity is not wired to both consumers"
        )
    return hashlib.sha256(
        json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


# The inspected values exclude all unrelated environment variables.
INSPECT = (
    '{"image":{{json .Image}},"mounts":{{json .Mounts}},'
    '"project":{{json (index .Config.Labels "com.docker.compose.project")}},'
    '"configHash":{{json (index .Config.Labels "com.docker.compose.config-hash")}},'
    '"running":{{json .State.Running}}}'
)


class DockerActivation:
    def __init__(self, runner, base, project, image, request):
        if not IMAGE.fullmatch(image):
            raise ActivationRefused(
                "The installed application release is not immutable"
            )
        self.runner = runner
        self.base = tuple(base)
        self.project = project
        # One deterministic helper name per observed project: a timed-out
        # Compose client cannot leave an older pointer writer competing.
        self.switch_name = f"{project}-runtime-resource-activation"
        self.image = image
        self.request = request
        self.old, self.new = request["currentDigest"], request["targetDigest"]
        self.image_id = None
        self.mount_source = None
        self.live_hashes = {}
        self.running = {}

    def command(self, args, timeout=60):
        result = engine.run_command(self.runner, args, timeout_seconds=timeout)
        if int(result.get("exit", 0)):
            raise ActivationRefused("Could not observe or apply resource package")
        return engine.command_stdout(result).strip()

    def config(self):
        return config_fingerprint(
            json.loads(
                self.command(
                    (*self.base, "--profile", "*", "config", "--format", "json")
                )
            ),
            self.old,
            self.new,
            installed_image=self.image,
        )

    def config_hashes(self):
        result = self.command((*self.base, "--profile", "*", "config", "--hash=*"))
        rows = [line.split() for line in result.splitlines() if line.strip()]
        hashes = {
            row[0]: row[1] for row in rows if len(row) == 2 and row[0] in SERVICES
        }
        if set(hashes) != set(SERVICES) or any(
            not DIGEST.fullmatch(value) for value in hashes.values()
        ):
            raise ActivationRefused("Rendered service hashes unavailable")
        return hashes

    def identity(self):
        image_id = self.command(
            ("docker", "image", "inspect", "--format", "{{.Id}}", self.image)
        )
        if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
            raise ActivationRefused("Installed image cannot be observed")
        mounts = []
        hashes = {}
        running = {}
        for service in SERVICES:
            ids = self.command((*self.base, "ps", "--all", "--quiet", service)).split()
            if len(ids) != 1:
                raise ActivationRefused("Resource consumer identity is ambiguous")
            row = json.loads(
                self.command(("docker", "inspect", "--format", INSPECT, ids[0]))
            )
            if row["image"] != image_id or row["project"] != self.project:
                raise ActivationRefused("Resource consumer image or deployment changed")
            sources = [
                m["Source"]
                for m in row["mounts"]
                if m.get("Type") == "bind"
                and m.get("Destination") == MOUNT
                and m.get("RW") is False
            ]
            if (
                len(sources) != 1
                or not Path(sources[0]).is_absolute()
                or "," in sources[0]
            ):
                raise ActivationRefused(
                    "Resource consumer package bind cannot be verified"
                )
            mounts.append(sources[0])
            if not DIGEST.fullmatch(row.get("configHash") or ""):
                raise ActivationRefused(
                    "Installed service configuration hash unavailable"
                )
            hashes[service] = row["configHash"]
            if type(row.get("running")) is not bool:
                raise ActivationRefused("Resource consumer running state unavailable")
            running[service] = row["running"]
        if len(set(mounts)) != 1:
            raise ActivationRefused("Resource consumers do not share the package bind")
        self.image_id, self.mount_source = image_id, mounts[0]
        self.live_hashes = hashes
        self.running = running
        return image_id, mounts[0]

    def probe(self, service):
        r = self.request
        output = self.command(
            (
                *self.base,
                "exec",
                "-T",
                service,
                "python",
                "-m",
                HELPER,
                "probe",
                self.old,
                self.new,
                r["sessionKey"],
                r["principalType"],
                r["principalId"],
            )
        )
        reports = [
            json.loads(line[len(PREFIX) :])
            for line in output.splitlines()
            if line.startswith(PREFIX)
        ]
        if len(reports) != 1:
            raise ActivationRefused(
                "Missing resource authorization or workflow observation"
            )
        return reports[0]

    def check_no_switch(self):
        running = self.command(
            (
                "docker",
                "ps",
                "--all",
                "--quiet",
                "--filter",
                f"name=^/{self.switch_name}$",
            )
        )
        if running:
            raise ActivationRefused(
                "Resource pointer helper is still present; reconcile before retry"
            )

    def observe(self, *, allow_partial=False, require_idle=True):
        self.check_no_switch()
        self.identity()
        config = self.config()
        reports = {}
        for service in SERVICES:
            if not self.running[service]:
                if not allow_partial:
                    raise ActivationRefused("Resource consumer is stopped")
                # A stopped, inspected consumer cannot execute its helper.
                # Its exact image, project, bind and Compose hash were still
                # verified by identity(); never ignore a failed running probe.
                continue
            reports[service] = self.probe(service)
        if not reports:
            raise ActivationRefused("Active workflow state unavailable")
        if require_idle and any(
            report.get("idle") is not True for report in reports.values()
        ):
            raise ActivationRefused(
                "Active workflow or unknown workflow state; retry when idle"
            )
        agreed = {
            (r.get("pointerDigest"), r.get("sourceRef"), r.get("image"))
            for r in reports.values()
        }
        if len(agreed) != 1 or any(
            r.get("activeDigest") not in (self.old, self.new) for r in reports.values()
        ):
            raise ActivationRefused("Resource consumers disagree")
        pointer, source, image = next(iter(agreed))
        if pointer not in (self.old, self.new) or not source or not image:
            raise ActivationRefused("Unexpected resource activation identity")
        return {
            "configFingerprint": config,
            "pointerDigest": pointer,
            "sourceRef": source,
            "image": image,
            # Position remains service-aligned, even when the first
            # consumer is stopped; a missing digest never counts as verified.
            "activeDigests": [
                reports[service]["activeDigest"] if service in reports else None
                for service in SERVICES
            ],
            "configHashes": self.config_hashes(),
            "liveHashes": self.live_hashes.copy(),
        }

    def switch(self, current, target):
        # Exact observed installation and bind; no network, image pull, secrets,
        # Docker socket, or caller-supplied source path reaches the helper.
        self.check_no_switch()
        if self.image_id is None or self.mount_source is None:
            self.identity()
        output = self.command(
            (
                "docker",
                "run",
                "--rm",
                "--name",
                self.switch_name,
                "--pull",
                "never",
                "--network",
                "none",
                "--read-only",
                "--user",
                "0:0",
                "--cap-drop",
                "ALL",
                "--cap-add",
                "CHOWN",
                "--cap-add",
                "FOWNER",
                "--cap-add",
                "DAC_OVERRIDE",
                "--security-opt",
                "no-new-privileges",
                "--mount",
                f"type=bind,source={self.mount_source},target={MOUNT}",
                "--entrypoint",
                "python",
                self.image_id,
                "-m",
                HELPER,
                "switch",
                current,
                target,
            )
        )
        reports = [
            json.loads(line[len(PREFIX) :])
            for line in output.splitlines()
            if line.startswith(PREFIX)
        ]
        if reports != [{"pointerDigest": target}]:
            raise ActivationRefused("Resource activation pointer readback failed")

    def recreate(self):
        self.command(
            (
                *self.base,
                "up",
                "-d",
                "--no-deps",
                "--pull",
                "never",
                "--no-build",
                *SERVICES,
            ),
            engine.UP_TIMEOUT_SECONDS,
        )
        ready = engine.wait_for_services(
            self.runner, self.base, SERVICES, timeout_seconds=180
        )
        if not all(ready["services"].get(s) for s in SERVICES):
            raise ActivationRefused("Resource consumers did not become healthy")


def plan(activation):
    observed = activation.observe()
    if observed["pointerDigest"] != activation.old or any(
        d != activation.old for d in observed["activeDigests"]
    ):
        raise ActivationRefused(
            "Live package does not match the request's installed identity"
        )
    if observed["liveHashes"] != observed["configHashes"]:
        raise ActivationRefused("Running services have unrelated configuration drift")
    return {
        **observed,
        "services": [] if activation.old == activation.new else list(SERVICES),
    }


def apply(activation, admitted):
    """Converge an admitted immutable package; on failure restore the old pointer.

    Interrupted attempts reconcile process and pointer identities before any
    repeat. If active/unknown work prevents recreating the old consumers, the
    old package remains selected and the failed operation reports uncertainty.
    """
    observed = activation.observe(allow_partial=True, require_idle=False)
    fingerprint = admitted["configFingerprint"]
    if observed["configFingerprint"] != fingerprint or any(
        observed[k] != admitted[k] for k in ("sourceRef", "image")
    ):
        raise ActivationRefused("Deployment configuration changed after admission")
    if observed["pointerDigest"] == activation.new and all(
        d == activation.new for d in observed["activeDigests"]
    ):
        if observed["liveHashes"] != observed["configHashes"]:
            raise ActivationRefused(
                "Activated consumers have unrelated configuration drift"
            )
        return
    target_hashes = (
        observed["configHashes"]
        if observed["pointerDigest"] == activation.new
        else None
    )
    for service, digest in zip(SERVICES, observed["activeDigests"], strict=True):
        if digest == activation.old:
            allowed = {admitted["configHashes"][service]}
        elif target_hashes is None:
            # The pointer may already have been restored by a failed rollback.
            # Before any restart we render the target and validate its hash.
            continue
        else:
            allowed = {target_hashes[service]}
            if digest is None:
                allowed.add(admitted["configHashes"][service])
        if observed["liveHashes"][service] not in allowed:
            raise ActivationRefused(
                "Running services have unrelated configuration drift"
            )
    activation.observe(allow_partial=True)
    try:
        activation.switch(activation.old, activation.new)
        if activation.config() != fingerprint:
            raise ActivationRefused("Activation would change unrelated configuration")
        ready = activation.observe(
            allow_partial=True
        )  # Refuse newly active/unknown workflows before restart.
        target_hashes = ready["configHashes"]
        for service, digest in zip(SERVICES, ready["activeDigests"], strict=True):
            allowed = (
                {admitted["configHashes"][service], ready["configHashes"][service]}
                if digest is None
                else {admitted["configHashes"][service]}
                if digest == activation.old
                else {ready["configHashes"][service]}
            )
            if ready["liveHashes"][service] not in allowed:
                raise ActivationRefused(
                    "Resource consumers have unrelated configuration drift"
                )
        activation.recreate()
        verified = activation.observe(require_idle=False)
        if (
            verified["configFingerprint"] != fingerprint
            or verified["pointerDigest"] != activation.new
            or any(d != activation.new for d in verified["activeDigests"])
            or verified["liveHashes"] != verified["configHashes"]
        ):
            raise ActivationRefused("Resource activation readback failed")
    except Exception:  # noqa: BLE001 - any mutation failure must restore the pointer
        try:
            activation.switch(activation.new, activation.old)
            if activation.config() != fingerprint:
                raise ActivationRefused("Rollback configuration changed")
            rollback = activation.observe(allow_partial=True)
            if len(rollback["activeDigests"]) != len(SERVICES) or any(
                d != activation.old for d in rollback["activeDigests"]
            ):
                # A rollback also restarts consumers. Refuse unrelated drift
                # rather than hiding it with the approved package restoration.
                for service in SERVICES:
                    allowed = {admitted["configHashes"][service]}
                    if target_hashes is not None:
                        allowed.add(target_hashes[service])
                    if rollback["liveHashes"][service] not in allowed:
                        raise ActivationRefused(
                            "Rollback consumer configuration changed"
                        )
                activation.recreate()
            verified = activation.observe(require_idle=False)
            if (
                verified["pointerDigest"] != activation.old
                or any(d != activation.old for d in verified["activeDigests"])
                or verified["liveHashes"] != verified["configHashes"]
            ):
                raise ActivationRefused("Rollback readback failed")
        except Exception:  # noqa: BLE001 - rollback uncertainty must remain explicit
            raise ActivationUnverified(
                "Activation failed; rollback could not be verified; inspect before retry"
            ) from None
        raise ActivationRestored(
            "Activation failed; previous package restored"
        ) from None
