"""Portable host entrypoint for the standalone MoonMind release controller.

Only standard-library Python, Bash and Compose are required on the host. The
submission is executed by the deployment controller (deploy/controller),
which owns image staging, changed-service
``up``, local state, and recovery independently of MoonMind health.
"""

from __future__ import annotations

import argparse
import importlib.util
import ipaddress
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

_DEFAULT_CONTROLLER_URL = os.environ.get(
    "MOONMIND_CONTROLLER_URL", "http://127.0.0.1:8472"
)
# Services the controller never recreates through itself: the Docker transport
# substrate. Postgres stays in the service set: `up` is a no-op while its
# definition is unchanged, and required init-db gating stays inside Compose.
_CONTROLLER_EXCLUDED_SERVICES = frozenset({"controller", "docker-proxy", "sandbox-egress-proxy"})
_CONTROLLER_POLL_INTERVAL_SECONDS = 10
_CONTROLLER_POLL_TIMEOUT_SECONDS = 1800
_CONTROLLER_STORAGE_COPY_SECONDS = 4 * 60 * 60 + 900
# The controller applies inside the submission request; after this bounded
# wait the entrypoint observes its own operation identity instead.
_CONTROLLER_SUBMIT_TIMEOUT_SECONDS = 30
_CONTROLLER_SUBMIT_ATTEMPTS = 2
# Receipt line printed by the controller's `bootstrap.py ensure --prefer-requested`.
_CONTROLLER_REFRESH_PREFIX = "MOONMIND_CONTROLLER_REFRESH="
_CONTROLLER_UNSAFE_RETRY_PREFIX = "MOONMIND_CONTROLLER_RETRY_UNSAFE="
# Controller behavior this submitter relies on (deploy/controller/server.py
# CONTROLLER_CAPABILITIES). Without request identity a controller answers a
# new `latest` request with an earlier success, so it is refreshed first. A
# controller without the routing cutover would install unversioned workers
# while Temporal still routes to the old Worker Deployment version.
_REQUIRED_CONTROLLER_CAPABILITIES = (
    "active-journal-transition",
    "request-identity",
    "unversioned-routing-cutover",
)


_MAX_DIAGNOSTIC_CHARS = 4000
_MAX_COMMAND_CHARS = 1000

# The update installs whatever the publish workflow last pushed to this
# channel. It never selects, waits for, or verifies a particular commit.
_RELEASE_CHANNEL = "latest"

_URL_USERINFO_RE = re.compile(r"(://)[^/\s:]+:[^/\s@]+@")
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)(password|passwd|token|secret|authorization|cookie)(\s*[:=]\s*)(\S+)"
)


class ControllerUnreachableError(RuntimeError):
    """The controller transport did not answer."""


class ControllerHTTPError(RuntimeError):
    """The controller answered with an HTTP error status."""

    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def _redact_diagnostics(text):
    """Redact likely credential material while keeping registry diagnostics."""
    redacted = _URL_USERINFO_RE.sub(r"\1***@", text or "")
    return _SECRET_ASSIGNMENT_RE.sub(r"\1\2***", redacted)


def _sleep(seconds):
    time.sleep(seconds)


def _classify_pull_failure(combined_lower):
    if (
        "read-only file system" in combined_lower
        or "no space left on device" in combined_lower
    ):
        return "storage"
    if (
        "cannot connect to the docker daemon" in combined_lower
        or "is the docker daemon running" in combined_lower
        or "permission denied while trying to connect" in combined_lower
    ):
        return "daemon"
    if (
        "unauthorized" in combined_lower
        or "authentication required" in combined_lower
        or "no basic auth credentials" in combined_lower
        or "login required" in combined_lower
        or "permission_denied" in combined_lower
        or "denied: denied" in combined_lower
        or "access denied" in combined_lower
    ):
        return "auth"
    if (
        "manifest unknown" in combined_lower
        or "manifest for" in combined_lower
        or "name unknown" in combined_lower
        or "no such image" in combined_lower
        or "not found" in combined_lower
    ):
        return "unpublished"
    return "unknown"


_PULL_HINTS = {
    "storage": (
        "Hint: Docker storage is not writable. Check free space on both the "
        "host and Docker data disk; reclaim unused images/build cache. On "
        "Docker Desktop, free host disk space before restarting Desktop to "
        "recover a read-only filesystem, then retry. Preserve deployment "
        "volumes and active workflow data; do not reset Docker's data disk."
    ),
    "daemon": (
        "Hint: the Docker daemon is unreachable; start Docker Desktop "
        "(or check DOCKER_HOST and socket permissions) and retry."
    ),
    "auth": (
        "Hint: registry authentication failed; run `docker login ghcr.io` "
        "with an account that can read the release repository and retry."
    ),
    "unpublished": (
        "Hint: there is no published image under this tag; check the "
        "--image-repository value and the image publish workflow, then retry."
    ),
}


def _docker_pull_hint(combined_lower):
    return _PULL_HINTS.get(_classify_pull_failure(combined_lower), "")


def run(args, *, cwd, env=None):
    result = subprocess.run(
        args, cwd=cwd, env=env, capture_output=True, text=True, timeout=900
    )
    if result.returncode:
        command = f"{args[0]} {args[1]}" if len(args) > 1 else str(args[0])
        full_command = _redact_diagnostics(" ".join(str(part) for part in args))[
            :_MAX_COMMAND_CHARS
        ]
        stdout = getattr(result, "stdout", "") or ""
        stderr = getattr(result, "stderr", "") or ""
        combined = f"{stdout}\n{stderr}".strip()
        detail = _redact_diagnostics(combined).strip()[-_MAX_DIAGNOSTIC_CHARS:]
        hint = ""
        if len(args) > 1 and args[0] == "docker" and args[1] == "pull":
            hint = _docker_pull_hint(combined.lower())
        message = (
            f"{command} failed (exit {result.returncode})"
            f"\nCommand (redacted): {full_command}"
        )
        if detail:
            message += f"\nDiagnostics (redacted):\n{detail}"
        else:
            message += "\nDiagnostics: no output captured."
        if hint:
            message += f"\n{hint}"
        # Docker/Git diagnostics can contain registry or remote credentials,
        # so only the redacted form above is reported.
        raise RuntimeError(message) from None
    return (getattr(result, "stdout", "") or "").strip()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--compose-project")
    parser.add_argument(
        "--operator-url",
        action="append",
        default=[],
        help="Existing operator origin to verify without changing API authentication configuration; repeat for multiple origins",
    )
    parser.add_argument(
        "--image-repository", default="ghcr.io/moonladderstudios/moonmind"
    )
    parser.add_argument(
        "--resume", help="Resume the printed submission ID using its original inputs"
    )
    parser.add_argument(
        "--controller-url",
        default=_DEFAULT_CONTROLLER_URL,
        help="Standalone controller endpoint (default %(default)s)",
    )
    parser.add_argument(
        "--controller-secret-file",
        default=None,
        help="Deployment-owned controller bearer secret file "
        "(default <repo>/deploy/state/controller/secrets/controller-bearer "
        "or $MOONMIND_CONTROLLER_SECRET_FILE)",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--local-build",
        action="store_true",
        help="Development-only working-tree overlay update (bind-mounts live "
        "source via docker-compose.development.yaml). Never an immutable "
        "release: no image is pulled, published, or digest-pinned and no "
        "release submission is recorded. The default immutable path is "
        "unchanged when this flag is absent.",
    )
    requested_args = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(requested_args)
    controller_url_explicit = bool(os.environ.get("MOONMIND_CONTROLLER_URL")) or any(
        arg == "--controller-url" or arg.startswith("--controller-url=")
        for arg in requested_args
    )
    if args.resume and args.operator_url:
        raise ValueError(
            "Resume preserves the original operator URLs; omit --operator-url"
        )
    if args.local_build and args.resume:
        raise ValueError(
            "Resume replays a recorded release submission; omit --local-build"
        )
    if args.local_build and args.image_repository != parser.get_default(
        "image_repository"
    ):
        raise ValueError(
            "A local working-tree update uses no registry image; omit --image-repository"
        )
    repo = args.repo.resolve(strict=True)
    if args.local_build:
        return _local_build_update(args, repo)
    submissions = repo / "deploy" / "state" / "release-submissions"
    if args.resume:
        submission_id = str(uuid.UUID(args.resume))
        record = json.loads((submissions / f"{submission_id}.json").read_text())
        if not _same_checkout(repo, record["repo"]):
            raise ValueError("Release submission belongs to another deployment")
        if args.dry_run:
            print(
                json.dumps(
                    {
                        "action": "resume_release",
                        "submissionId": submission_id,
                        "image": record["image"],
                    }
                )
            )
            return 0
    else:
        image = f"{args.image_repository}:{_RELEASE_CHANNEL}"
        if args.dry_run:
            print(
                json.dumps(
                    {
                        "action": "update_to_latest",
                        "repository": str(repo),
                        "checkoutMutation": False,
                        "imageSource": image,
                    }
                )
            )
            return 0
        run(["docker", "pull", image], cwd=repo)
        observed = json.loads(run(["docker", "image", "inspect", image], cwd=repo))[0]
        # The revision label only reports what `latest` was built from; it is
        # never compared against the checkout or a branch.
        revision = (
            (observed.get("Config") or {}).get("Labels") or {}
        ).get("org.opencontainers.image.revision") or ""
        print(
            f"Updating to {image}"
            + (f" (built from {revision[:12]})" if revision else ""),
            flush=True,
        )
        # Every service is recreated from the one image this pull resolved, so
        # a publish that lands mid-update cannot split the stack.
        digests = [
            value
            for value in observed.get("RepoDigests", [])
            if value.split("@", 1)[0] == args.image_repository
        ]
        if len(digests) != 1:
            raise ValueError(
                f"The pulled {image} has no unique repository digest"
            )
        rendered = json.loads(
            run(["docker", "compose", "config", "--format", "json"], cwd=repo)
        )
        if not (
            args.compose_project
            or args.controller_secret_file
            or os.environ.get("MOONMIND_CONTROLLER_SECRET_FILE")
            or controller_url_explicit
        ):
            _recover_controller_identity(
                {"project": rendered["name"], "image": digests[0]}, repo
            )
        project = _compose_project(repo, args.compose_project, rendered["name"])
        submission_id = str(uuid.uuid4())
        operator_urls = list(args.operator_url)
        inputs = {
            "stack": "moonmind",
            "image": {
                "repository": args.image_repository,
                "reference": digests[0].split("@", 1)[1],
            },
            "sourceRevision": revision,
            "reason": "Update to latest",
        }
        record = {
            "repo": str(repo),
            "project": project,
            "image": digests[0],
            "inputs": inputs,
            "context": {
                "idempotency_key": f"host-update:{submission_id}",
                "operator": "local-operator",
                "operator_role": "operator",
                **(
                    {"deployment_operator_urls": operator_urls} if operator_urls else {}
                ),
            },
        }
        submissions.mkdir(parents=True, exist_ok=True)
        with (submissions / f"{submission_id}.json").open("x") as stream:
            json.dump(record, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
    print(
        f"Release submission: {submission_id} (resume with --resume {submission_id})",
        flush=True,
    )
    return _submit_release(
        record,
        repo,
        controller_url=args.controller_url,
        secret_file=args.controller_secret_file,
        controller_url_explicit=controller_url_explicit,
    )


def _submit_release(
    record,
    repo,
    *,
    controller_url,
    secret_file,
    controller_url_explicit=False,
):
    """Route the recorded submission to the standalone controller.

    The controller is the only update owner. A deployment that has not
    installed it (or whose bootstrap never started a controller) gets it
    installed and started from the selected release image first. An
    explicitly selected controller is never reinstalled or bypassed, and an
    unreachable controller with recorded work or a container keeps its
    recovery authority. A resume derives the same operation identity, so it
    reattaches; a still-active legacy writer is deferred by the controller's
    own cutover probe.
    """
    explicit_controller = bool(
        secret_file
        or os.environ.get("MOONMIND_CONTROLLER_SECRET_FILE")
        or controller_url_explicit
    )
    if not explicit_controller:
        _recover_controller_identity(record, repo)
    if not controller_url_explicit:
        controller_url = (
            _installed_controller_url(_controller_identity(repo)) or controller_url
        )
    credential = {}
    if not explicit_controller:
        default_secret = _default_controller_secret_file(repo)
        install_notice = None
        if not default_secret.exists():
            # The notice stays free of secret material (CodeQL clear-text
            # logging): it names no secret path or value.
            install_notice = (
                "Standalone controller is not installed; installing it from "
                "the selected release image before submitting."
            )
        else:
            try:
                secret = default_secret.read_text(encoding="utf-8").strip()
            except PermissionError:
                # A Windows-created 0600 file can remain root-owned in WSL
                # even after chown. Only the local checkout owner using the
                # default installed controller may use the Docker read.
                identity = _controller_identity(repo) or {}
                if not (
                    os.name == "posix"
                    and os.environ.get("WSL_DISTRO_NAME")
                    and repo.stat().st_uid == os.getuid()
                    and _same_checkout(repo, identity.get("repo"))
                    and default_secret.is_file()
                    and default_secret.resolve() == default_secret
                ):
                    raise
                secret = _read_desktop_bearer(record["image"], default_secret)
                credential["secret"] = secret
            try:
                _controller_call(
                    controller_url, secret, "GET", "/v1/healthz", timeout=5
                )
            except ControllerUnreachableError:
                # Bootstrap may have written a secret and Compose file before
                # its controller could start. Install only if it never
                # recorded an operation and owns no container; otherwise its
                # host-owned prerequisite reconciles the stopped controller.
                if _controller_never_started(repo):
                    install_notice = (
                        "Standalone controller bootstrap never started a "
                        "service; installing it from the selected release "
                        "image before submitting."
                    )
        if install_notice is not None:
            print(install_notice, flush=True)
            _install_controller(record, repo)
            if not controller_url_explicit:
                controller_url = (
                    _installed_controller_url(_controller_identity(repo)) or controller_url
                )
        else:
            _ensure_controller_journal_transition(
                record, repo, controller_url, secret, refresh=True
            )
    return _submit_via_controller(
        record,
        repo,
        controller_url=controller_url,
        secret_file=secret_file,
        refresh_controller_on_failure=not explicit_controller,
        **credential,
    )


def _read_desktop_bearer(image, path):
    """Keep the default bearer in memory, out of command diagnostics."""
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network=none",
            "--log-driver=none",
            "--pull",
            "never",
            "--read-only",
            "--user",
            "0:0",
            "--mount",
            f"type=bind,source={path},target=/credential,readonly",
            "--entrypoint",
            "cat",
            image,
            "/credential",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode or not result.stdout.strip():
        raise RuntimeError(
            "Could not read the installed controller credential from WSL."
        )
    return result.stdout.strip()


def _installed_controller_url(identity):
    """Derive the loopback endpoint from the installed controller identity."""
    port = identity.get("hostPort", identity.get("port")) if identity else None
    if isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536:
        return f"http://127.0.0.1:{port}"
    return None


def _install_controller(record, repo):
    """Install and start the controller with the release image's own lifecycle.

    The selected, digest-pinned release image ships deploy/controller; its
    bootstrap writes the deployment-owned secret, identity and Compose
    project, and runs that same image as the controller.
    """
    bundle = _controller_sources(record["image"], repo)
    if not bundle:
        raise RuntimeError(
            "The selected release image does not supply the standalone "
            "controller; no update was submitted."
        )
    options = [
        "--state-dir",
        str(repo / "deploy" / "state" / "controller"),
        "--repo",
        str(repo),
        "--stack",
        "moonmind",
        "--target-project",
        record["project"],
        "--image",
        record["image"],
    ]
    with _materialized_controller(bundle) as bootstrap:
        run([sys.executable, str(bootstrap), "install", *options], cwd=repo)
        run([sys.executable, str(bootstrap), "start", *options], cwd=repo)


def _default_controller_secret_file(repo):
    override = os.environ.get("MOONMIND_CONTROLLER_SECRET_FILE")
    if override:
        return Path(override)
    return repo / "deploy" / "state" / "controller" / "secrets" / "controller-bearer"


def _controller_identity(repo):
    """Read the installed endpoint and project without creating new state."""
    path = repo / "deploy" / "state" / "controller" / "controller-identity.json"
    if not path.is_file():
        return None
    try:
        identity = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return identity if isinstance(identity, dict) else {}


def _compose_project(repo, explicit, rendered):
    """Keep default updates on the installed deployment's recorded target."""
    if explicit:
        return explicit
    identity = _controller_identity(repo)
    if identity is None:
        return rendered
    if not identity:
        raise RuntimeError("The installed controller identity is unreadable or malformed.")
    # Older installs recorded an endpoint before the target/API link existed.
    if "targetProject" not in identity:
        return rendered
    target = identity["targetProject"]
    if not isinstance(target, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", target):
        raise RuntimeError("The installed controller identity has an invalid target project.")
    _controller_project_dir(repo, identity)
    return target


def _controller_project_dir(repo, identity):
    """Use the installed mount spelling after verifying the host checkout."""
    if not identity or ("repo" not in identity and "targetProject" not in identity):
        return repo
    recorded_repo = identity.get("repo")
    if not _same_checkout(repo, recorded_repo):
        raise RuntimeError(
            "The installed controller identity cannot be verified for this deployment repository."
        )
    # Older identities can record a native drive path instead of a Linux mount.
    mount = PurePosixPath(recorded_repo)
    return mount if mount.is_absolute() else repo


def _same_checkout(repo, recorded_repo):
    """Match filesystem objects, including host aliases of a recorded drive."""
    if not isinstance(recorded_repo, str) or not recorded_repo:
        return False
    candidates = [Path(recorded_repo)]
    # A host can alternate between native Windows, WSL and Docker Desktop
    # spellings. Accept an alias only when it names this actual filesystem object.
    drive_path = re.fullmatch(
        r"(?:([A-Za-z]):/|/(?:mnt|run/desktop/mnt/host)/([A-Za-z])(?:/|$))(.*)",
        recorded_repo.replace("\\", "/"),
    )
    if drive_path:
        drive = (drive_path[1] or drive_path[2]).lower()
        tail = drive_path[3] or ""
        candidates.extend(
            Path(value)
            for value in (
                f"{drive}:/{tail}",
                f"/mnt/{drive}/{tail}",
                f"/run/desktop/mnt/host/{drive}/{tail}",
            )
        )
    elif not Path(recorded_repo).is_absolute():
        return False
    for candidate in candidates:
        try:
            if candidate.samefile(repo):
                return True
        except (OSError, ValueError):
            continue
    return False


def _controller_never_started(repo):
    """Prove an incomplete bootstrap owns no operation or Compose container."""
    state_dir = repo / "deploy" / "state" / "controller"
    operations_dir = state_dir / "operations"
    if operations_dir.exists() and any(operations_dir.iterdir()):
        return False
    identity = _controller_identity(repo)
    if identity is None:
        return not (state_dir / "controller-compose.yaml").exists()
    project = identity.get("project")
    if not isinstance(project, str) or not project:
        return False
    # Compose records its own service during startup. After "down" that
    # service still owns recovery, even before the first update was submitted.
    if (
        project == identity.get("targetProject")
        and (state_dir / "controller-compose.yaml").is_file()
    ):
        return False
    containers = run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--format",
            "{{.ID}}",
        ],
        cwd=repo,
    )
    return not containers.strip()


def _open_controller(request, timeout):
    """Reach the controller directly: the bearer never traverses an ambient proxy."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(request, timeout=timeout)


def _controller_call(controller_url, secret, method, path, payload=None, timeout=30):
    from urllib.parse import urljoin

    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        urljoin(controller_url.rstrip("/") + "/", path.lstrip("/")),
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {secret}",
            "Content-Type": "application/json",
        },
    )
    try:
        with _open_controller(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        detail = _redact_diagnostics(
            exc.read().decode("utf-8", errors="replace")[-2000:]
        )
        raise ControllerHTTPError(
            f"Controller {method} {path} failed with HTTP {exc.code}: {detail}",
            exc.code,
        ) from None
    except urllib.error.URLError as exc:
        raise ControllerUnreachableError(
            f"Controller at {controller_url} is unreachable ({exc.reason}); "
            "start or restore it with "
            "`python3 deploy/controller/bootstrap.py restore`."
        ) from None
    except (OSError, TimeoutError) as exc:
        # The request may have reached the controller; only its answer was
        # lost. Callers resolve that through the operation identity.
        raise ControllerUnreachableError(
            f"Controller at {controller_url} did not answer ({type(exc).__name__})"
        ) from None


def _controller_operation_id(context):
    """Derive the controller operation identity from the recorded submission.

    The same submission (including ``--resume``) always names the same
    controller operation, so a lost acknowledgment or a rerun reattaches
    instead of starting a second writer.
    """
    submission = str(context.get("idempotency_key", "")).removeprefix("host-update:")
    candidate = f"host-{submission}" if submission else f"host-{uuid.uuid4()}"
    return re.sub(r"[^A-Za-z0-9._-]", "-", candidate)[:128]


def _submit_controller_operation(controller_url, secret, payload):
    """Submit once; after a lost acknowledgment observe before resubmitting."""
    operation_id = payload["operationId"]
    last_error = None
    for _attempt in range(_CONTROLLER_SUBMIT_ATTEMPTS):
        try:
            _, created = _controller_call(
                controller_url,
                secret,
                "POST",
                "/v1/operations",
                payload,
                timeout=_CONTROLLER_SUBMIT_TIMEOUT_SECONDS,
            )
            return created
        except ControllerUnreachableError as exc:
            last_error = exc
            print(
                f"Controller did not acknowledge operation {operation_id}; "
                f"observing it before any resubmission ({exc})",
                flush=True,
            )
        try:
            _, observed = _controller_call(
                controller_url, secret, "GET", f"/v1/operations/{operation_id}"
            )
            return observed
        except ControllerHTTPError as exc:
            if exc.status != 404:
                raise
            # Never recorded: resubmitting the same identity is safe.
        except ControllerUnreachableError as exc:
            last_error = exc
            break
    raise last_error


def _resolve_compose_files(repo):
    """Resolve the deployment-owned Compose file set for the controller.

    The initial `docker compose config` honors deployment-owned selection
    such as COMPOSE_FILE; the controller request must carry that same
    resolved file set instead of a hard-coded base file, or an installation
    using extra files (for example `COMPOSE_FILE=docker-compose.yaml:site.yaml`)
    would apply with a materially different stack. Each entry resolves
    relative to the deployment checkout and must exist.
    """
    selection = os.environ.get("COMPOSE_FILE", "")
    if selection.strip():
        files = []
        for part in re.split(r"[;:]", selection):
            name = part.strip()
            if not name:
                continue
            candidate = Path(name)
            if not candidate.is_absolute():
                candidate = repo / name
            if not candidate.is_file():
                raise RuntimeError(
                    f"COMPOSE_FILE entry does not exist: {name!r}; refusing "
                    "to apply with a different file set than the deployment uses."
                )
            try:
                files.append(str(candidate.resolve().relative_to(repo.resolve())))
            except ValueError:
                raise RuntimeError(
                    f"COMPOSE_FILE entry is outside the deployment checkout: "
                    f"{name!r}; refusing to pass an out-of-project file set "
                    "to the controller."
                ) from None
        if not files:
            raise RuntimeError(
                "COMPOSE_FILE is set but selects no files; refusing to apply "
                "with a different file set than the deployment uses."
            )
        return files
    compose_files = ["docker-compose.yaml"]
    for name in ("docker-compose.override.yaml", "docker-compose.override.yml"):
        if (repo / name).exists():
            compose_files.append(name)
            break
    return compose_files


_CONTROLLER_SOURCE_EXPORT = (
    "import json,pathlib,sys; p=pathlib.Path('/app/deploy/controller'); "
    "sys.path.insert(0,str(p)); "
    "present=(p/'bootstrap.py').is_file(); "
    "print('{}') if not present else None; "
    "sys.exit(0) if not present else None; import bootstrap,server; "
    "supported=callable(getattr(bootstrap,'cmd_ensure',None)) and "
    f"set({_REQUIRED_CONTROLLER_CAPABILITIES!r}).issubset("
    "getattr(server,'CONTROLLER_CAPABILITIES',())); "
    "methods={'identity-recovery':'cmd_recover_identity',"
    "'bind-discovery':'cmd_describe_installation'}; "
    "supported=supported and all(callable(getattr(bootstrap,methods[arg],None)) "
    "for arg in sys.argv[1:]); "
    "print(json.dumps({f.name:f.read_text() for f in p.glob('*.py')} if supported else {}))"
)

# Docker Desktop reaches a host-loopback endpoint through its host gateway.
# Route only that TCP destination; HTTP Host and TLS SNI/verification must
# continue to identify the endpoint the operator selected.
_CONTROLLER_LOOPBACK_CONNECT = """
import runpy, socket, sys
selected = (sys.argv[1], int(sys.argv[2]))
connect = socket.create_connection
def host_connect(address, *args, **kwargs):
    if (address[0].lower(), address[1]) == selected:
        address = ("host.docker.internal", address[1])
    return connect(address, *args, **kwargs)
socket.create_connection = host_connect
sys.argv = sys.argv[3:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def _controller_sources(image, repo, *, identity_recovery=False, bind_discovery=False):
    """Export the controller's trusted, image-owned Python sources.

    The export runs without network access and returns ``{}`` when the image
    ships no controller or one without the required controller capabilities.
    """
    return json.loads(
        run(
            [
                "docker",
                "run",
                "--rm",
                "--network=none",
                "--entrypoint",
                "python",
                image,
                "-c",
                _CONTROLLER_SOURCE_EXPORT,
                *(["identity-recovery"] if identity_recovery else []),
                *(["bind-discovery"] if bind_discovery else []),
            ],
            cwd=repo,
        )
    )


@contextmanager
def _materialized_controller(bundle):
    """Write an exported source bundle to a private directory; yield bootstrap.py."""
    with tempfile.TemporaryDirectory(
        prefix="moonmind-controller-bootstrap-"
    ) as directory:
        for name, source in bundle.items():
            if (
                Path(name).name != name
                or not name.endswith(".py")
                or not isinstance(source, str)
            ):
                raise RuntimeError(
                    "Controller image returned an invalid source bundle."
                )
            (Path(directory) / name).write_text(source, encoding="utf-8")
        yield Path(directory) / "bootstrap.py"


def _controller_source_images(record, repo, *, refresh):
    """Select trusted lifecycle sources from the requested and installed images."""
    ids = run(
        [
            "docker",
            "ps",
            "-aq",
            "--filter",
            f"label=com.docker.compose.project={record['project']}",
        ],
        cwd=repo,
    ).split()
    candidates = [record["image"]] if refresh else []
    if ids:
        for container in json.loads(run(["docker", "inspect", *ids], cwd=repo)):
            service = ((container.get("Config") or {}).get("Labels") or {}).get(
                "com.docker.compose.service"
            )
            if service in {
                "api",
                "temporal-worker-agent-runtime",
                "temporal-worker-deployment-control",
            }:
                image = container.get("Image")
                if image and image not in candidates:
                    candidates.append(image)
    if record["image"] not in candidates:
        candidates.append(record["image"])
    return candidates


def _controller_bootstrap_container(bootstrap, repo, image, *, network):
    """Preserve installed bind authority and use Linux container paths."""
    spec = importlib.util.spec_from_file_location(
        "moonmind_controller_bootstrap_mounts", bootstrap.with_name("mounts.py")
    )
    mounts = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mounts)
    state = repo / "deploy" / "state" / "controller"
    installation = json.loads(
        run(
            [
                sys.executable,
                str(bootstrap),
                "describe-installation",
                "--state-dir",
                str(state),
                "--repo",
                str(repo),
            ],
            cwd=repo,
        )
    )
    sources = installation["bindSources"]
    # Compose's existing repo/state bindings belong to this installation.
    # Only the newly materialized bootstrap needs host-path adaptation; a
    # Docker Desktop bind spelling depends on the client that created it.
    temporary_source = mounts.resolve_bind_source(str(bootstrap.parent))
    return [
        "docker",
        "run",
        "--rm",
        "--user",
        "0:0",
        "--network",
        network,
        "--mount",
        f"type=bind,source={sources['repo']},target=/deployment,readonly",
        "--mount",
        f"type=bind,source={sources['state']},target=/var/lib/moonmind-controller",
        "--mount",
        f"type=bind,source={temporary_source},target=/controller-bootstrap,readonly",
        "--mount",
        "type=bind,source=/var/run/docker.sock,target=/var/run/docker.sock",
        "--entrypoint",
        "python",
        image,
        "/controller-bootstrap/bootstrap.py",
    ]


def _recover_controller_identity(record, repo):
    """Recover only lost metadata before deriving the installed endpoint."""
    if _controller_identity(repo):
        return
    state = repo / "deploy" / "state" / "controller"
    if not (state / "controller-compose.yaml").is_file():
        return
    for image in _controller_source_images(record, repo, refresh=True):
        bundle = _controller_sources(
            image, repo, identity_recovery=True, bind_discovery=True
        )
        if not bundle:
            continue
        with _materialized_controller(bundle) as bootstrap:
            run(
                [
                    *_controller_bootstrap_container(
                        bootstrap, repo, image, network="none"
                    ),
                    "recover-identity",
                    "--state-dir",
                    "/var/lib/moonmind-controller",
                    "--repo",
                    "/deployment",
                ],
                cwd=repo,
            )
        if not _controller_identity(repo):
            raise RuntimeError(
                "Controller lifecycle did not restore its installed identity."
            )
        return
    raise RuntimeError(
        "Neither installed source nor requested image supplies controller identity recovery."
    )


def _public_certificate_pem(path):
    """Carry public certificates, retaining OpenSSL trust/reject metadata."""
    try:
        content = Path(path).read_bytes()
    except OSError:
        return b""
    return b"".join(
        match.group(0) + b"\n"
        for match in re.finditer(
            rb"-----BEGIN (TRUSTED CERTIFICATE|X509 CERTIFICATE|CERTIFICATE)-----\s+"
            rb"[A-Za-z0-9+/=\s]+-----END \1-----",
            content,
        )
    )


def _controller_ca_options(bootstrap):
    """Preserve Windows host HTTPS trust inside the existing bootstrap mount."""
    trust = bootstrap.parent / "host-trust"
    trust.mkdir()
    certificates = []
    enumerate_certificates = getattr(ssl, "enum_certificates", None)
    if enumerate_certificates is not None:
        # Match ssl.load_default_certs(SERVER_AUTH), not every Windows root.
        validator = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        for store in ("CA", "ROOT"):
            try:
                entries = enumerate_certificates(store)
            except PermissionError:
                continue
            for certificate, encoding, purposes in entries:
                if encoding != "x509_asn" or not (
                    purposes is True or ssl.Purpose.SERVER_AUTH.oid in purposes
                ):
                    continue
                try:
                    validator.load_verify_locations(cadata=certificate)
                except ssl.SSLError:
                    continue
                certificates.append(ssl.DER_cert_to_PEM_cert(certificate).encode("ascii"))
    paths = ssl.get_default_verify_paths()
    if paths.cafile:
        certificates.append(_public_certificate_pem(paths.cafile))
    (trust / "ca.pem").write_bytes(b"".join(certificates))

    # Hashed directories load lazily. Preserve lookup names and order instead
    # of turning every file into an eagerly trusted, unrestricted certificate.
    directories = []
    selected = os.environ.get(paths.openssl_capath_env, paths.openssl_capath)
    for index, source in enumerate((selected or "").split(os.pathsep)):
        if not source:
            continue
        try:
            entries = sorted(Path(source).iterdir())
        except OSError:
            continue
        target = trust / str(index)
        target.mkdir()
        for entry in entries:
            if re.fullmatch(r"[0-9a-fA-F]{8}\.[0-9]+", entry.name):
                (target / entry.name.lower()).write_bytes(_public_certificate_pem(entry))
        directories.append(f"/controller-bootstrap/host-trust/{index}")
    if not directories:
        (trust / "empty").mkdir()
        directories.append("/controller-bootstrap/host-trust/empty")
    return [
        "--env", "SSL_CERT_FILE=/controller-bootstrap/host-trust/ca.pem",
        "--env", f"SSL_CERT_DIR={':'.join(directories)}",
    ]


_CONTROLLER_ENSURE_NETWORK = (
    "import runpy,sys; bootstrap=runpy.run_path(sys.argv[1]); "
    "bootstrap['ensure_target_network'](sys.argv[2],sys.argv[3])"
)


def _controller_bootstrap_command(
    bootstrap,
    record,
    repo,
    controller_url,
    *,
    source_image=None,
    privileged=False,
    prefer_requested=False,
):
    """Use one bootstrap invocation for prerequisites, refresh and failed updates."""
    command = [sys.executable, str(bootstrap)]
    state_dir = str(repo / "deploy" / "state" / "controller")
    target_repo = str(repo)
    if privileged or os.name != "posix":
        identity = _controller_identity(repo)
        if not identity:
            _recover_controller_identity(record, repo)
            identity = _controller_identity(repo)
        network = identity.get("targetNetwork") or (
            f"{record['project']}_deployment-controller-network"
        )
        if privileged:
            # The helper joins this link before its `ensure` command runs.
            # Reuse the image-owned bootstrap's network owner on the host so
            # a clean install or `compose down` cannot make repair depend on
            # a network that repair itself would otherwise create.
            run(
                [
                    sys.executable,
                    "-c",
                    _CONTROLLER_ENSURE_NETWORK,
                    str(bootstrap),
                    network,
                    str(identity.get("targetProject") or record["project"]),
                ],
                cwd=repo,
            )
            controller_url = f"http://moonmind-controller:{identity.get('port', 8472)}"
        else:
            # The private link is Docker-internal, with no route to the
            # Desktop host or external endpoints. Explicit host-selected
            # names must not be reinterpreted as this link's Docker aliases.
            # Give only this short-lived helper the existing bridge route.
            network = "bridge"
        command = _controller_bootstrap_container(
            bootstrap, repo, source_image, network=network
        )
        if not privileged:
            endpoint = urllib.parse.urlsplit(controller_url)
            if endpoint.scheme == "https":
                index = command.index("--entrypoint")
                command[index:index] = _controller_ca_options(bootstrap)
            try:
                loopback = ipaddress.ip_address(endpoint.hostname or "").is_loopback
            except ValueError:
                loopback = endpoint.hostname in {"localhost", "localhost."}
            if loopback:
                port = (
                    endpoint.port
                    if endpoint.port is not None
                    else (443 if endpoint.scheme == "https" else 80)
                )
                command[-1:] = [
                    "-c",
                    _CONTROLLER_LOOPBACK_CONNECT,
                    endpoint.hostname,
                    str(port),
                    command[-1],
                ]
        state_dir = "/var/lib/moonmind-controller"
        target_repo = "/deployment"
    return [
        *command,
        "ensure",
        "--state-dir",
        state_dir,
        "--repo",
        target_repo,
        "--stack",
        "moonmind",
        "--target-project",
        record["project"],
        "--image",
        record["image"] if prefer_requested or not privileged else source_image,
        "--controller-url",
        controller_url,
        *(["--prefer-requested"] if prefer_requested else []),
    ]


def _ensure_controller_journal_transition(
    record, repo, controller_url, secret, *, refresh=False
):
    """Use the existing host lifecycle before an old controller owns work.

    The portable script extracts only trusted, image-owned Python sources;
    it does not depend on a checked-out release or a healthy API/worker.
    Default host updates refresh from the requested release even when the
    installed controller supports journals. Rollbacks can use installed
    repair code when the target predates this lifecycle. Explicit endpoints
    keep their controller unless journal support is missing. When one
    source's repair fails, the next source's repair code runs. Native Windows
    uses the same Linux helper without changing the explicit release choice.
    """
    try:
        _, health = _controller_call(
            controller_url, secret, "GET", "/v1/healthz", timeout=5
        )
    except ControllerUnreachableError:
        health = {}
    if not refresh and set(health.get("capabilities") or ()).issuperset(
        _REQUIRED_CONTROLLER_CAPABILITIES
    ):
        return
    if refresh:
        _recover_controller_identity(record, repo)
    failure = None
    for image in _controller_source_images(record, repo, refresh=refresh):
        bundle = _controller_sources(
            image, repo, bind_discovery=refresh or os.name != "posix"
        )
        if not bundle:
            continue
        try:
            with _materialized_controller(bundle) as bootstrap:
                run(
                    _controller_bootstrap_command(
                        bootstrap,
                        record,
                        repo,
                        controller_url,
                        source_image=image,
                        privileged=refresh,
                    ),
                    cwd=repo,
                )
        except RuntimeError as exc:
            if _CONTROLLER_UNSAFE_RETRY_PREFIX in str(exc):
                raise  # Cleanup/state is uncertain; another source must not mutate.
            # A later source may carry the repair this one lacks; ensure is
            # serialized by the stack lock and never replaces a controller
            # that owns an open operation, so the next source may retry it.
            print(
                f"Controller prerequisite from {image} failed; trying the "
                f"next source.\n{exc}",
                flush=True,
            )
            failure = exc
            continue
        _, health = _controller_call(
            controller_url, secret, "GET", "/v1/healthz", timeout=5
        )
        if not set(health.get("capabilities") or ()).issuperset(
            _REQUIRED_CONTROLLER_CAPABILITIES
        ):
            raise RuntimeError(
                "Controller prerequisite did not expose the required controller capabilities."
            )
        return
    if failure is not None:
        raise failure
    raise RuntimeError(
        "Neither installed source nor requested image supplies the controller prerequisite."
    )


def _refresh_controller_to_requested(record, repo, controller_url):
    """Give the requested release's controller the attempt the installed one failed.

    A capable installed controller can still carry a defect that the
    requested release fixes. The prepared controller applies first, so a
    rollback keeps current repair code; only after it fails does the
    bootstrap lifecycle owner refresh the controller to the requested release
    (never while an operation is open). Returns whether the controller now
    runs different code, the only case where a retry can change the outcome,
    and why it does not otherwise.
    """
    detail = "no controller source supports refreshing to the requested release"
    for image in _controller_source_images(record, repo, refresh=False):
        bundle = _controller_sources(image, repo, bind_discovery=True)
        if not bundle:
            continue
        with _materialized_controller(bundle) as bootstrap:
            try:
                output = run(
                    _controller_bootstrap_command(
                        bootstrap,
                        record,
                        repo,
                        controller_url,
                        source_image=image,
                        privileged=True,
                        prefer_requested=True,
                    ),
                    cwd=repo,
                )
            except RuntimeError as exc:
                if _CONTROLLER_UNSAFE_RETRY_PREFIX in str(exc):
                    return False, str(exc)
                # A source predating --prefer-requested refuses the flag.
                detail = f"controller source {image} could not refresh: {exc}"
                print(detail[:1].upper() + detail[1:], flush=True)
                continue
        for line in reversed(output.splitlines()):
            if line.startswith(_CONTROLLER_REFRESH_PREFIX):
                receipt = json.loads(line[len(_CONTROLLER_REFRESH_PREFIX) :])
                if receipt.get("refreshed"):
                    return True, ""
                return False, (
                    "the controller already runs the requested release "
                    f"{receipt.get('image', '')}".rstrip()
                )
    return False, detail


def _submit_via_controller(
    record,
    repo,
    *,
    controller_url,
    secret_file,
    secret=None,
    refresh_controller_on_failure=None,
):
    """Execute the recorded submission through the standalone controller.

    The controller owns image staging, changed-service `up`, local state, and
    recovery. Its Docker transport and endpoint survive target-project
    shutdown, so this path works while MoonMind itself is unhealthy.
    """
    secret_path = (
        Path(secret_file) if secret_file else _default_controller_secret_file(repo)
    )
    if not secret_path.exists():
        raise RuntimeError(
            f"Controller secret is missing at {secret_path}; the selected "
            "controller is not installed. Omit the explicit controller "
            "selection so this command installs it, or restore it with "
            "`python3 deploy/controller/bootstrap.py restore`."
        )
    if secret is None:
        secret = secret_path.read_text(encoding="utf-8").strip()
    identity = _controller_identity(repo)
    installed_url = _installed_controller_url(identity)
    if refresh_controller_on_failure is None:
        refresh_controller_on_failure = (
            not secret_file
            and not os.environ.get("MOONMIND_CONTROLLER_URL")
            and not os.environ.get("MOONMIND_CONTROLLER_SECRET_FILE")
            and controller_url == (installed_url or _DEFAULT_CONTROLLER_URL)
        )
    _ensure_controller_journal_transition(record, repo, controller_url, secret)
    rendered = json.loads(
        run(["docker", "compose", "config", "--format", "json"], cwd=repo)
    )
    configured = rendered.get("services", {}) or {}
    services = sorted(
        name for name in configured if name not in _CONTROLLER_EXCLUDED_SERVICES
    )
    if not services:
        raise RuntimeError("Controller apply has no services to reconcile.")
    compose_files = _resolve_compose_files(repo)
    context = record.get("context", {}) or {}
    operator_urls = list(context.get("deployment_operator_urls", []) or [])
    project_dir = repo
    if controller_url.rstrip("/") == installed_url:
        project_dir = _controller_project_dir(repo, identity)
    target = {
        "project": record["project"],
        "projectDir": str(project_dir),
        "composeFiles": compose_files,
        "services": services,
        "serviceSelection": "all",
        "idempotencyKey": context.get("idempotency_key", ""),
    }
    if (repo / ".env").is_file():
        # The controller layers this under its image overlay so Compose
        # keeps operator authentication, bindings, and infrastructure
        # versions instead of rendering with defaults.
        target["envFile"] = str(project_dir / ".env")
    if operator_urls:
        # Recorded for post-apply operator-access verification; the
        # controller stores the submission target unchanged.
        target["operatorUrls"] = operator_urls
    created = _submit_controller_operation(
        controller_url,
        secret,
        {
            "operationId": _controller_operation_id(context),
            "stack": "moonmind",
            "desiredImage": record["image"],
            "sourceRevision": record["inputs"].get("sourceRevision", ""),
            "reason": record["inputs"].get("reason", ""),
            "target": target,
        },
    )
    # The controller may answer with the operation that already owns this
    # target (a duplicate from Settings Operations); observe that one.
    operation_id = created.get("operationId")
    if not operation_id:
        raise RuntimeError(f"Controller refused the submission: {created}")
    print(f"Controller operation: {operation_id}", flush=True)
    deadline = time.time() + _CONTROLLER_POLL_TIMEOUT_SECONDS
    last_status = None
    submission_id = str(context.get("idempotency_key", "")).removeprefix("host-update:")
    requested_controller_tried = False
    storage_attempts = set()
    while True:
        try:
            _, operation = _controller_call(
                controller_url, secret, "GET", f"/v1/operations/{operation_id}"
            )
        except ControllerUnreachableError as exc:
            # A status-read outage is not a failed update: the controller
            # keeps its durable record, so keep observing until the deadline.
            operation = {"status": last_status}
            print(f"Controller status unavailable; retrying: {exc}", flush=True)
        status = operation.get("status")
        if operation.get("omnigentStep") == "storage-prepare":
            attempt = (
                operation.get("attemptGroup", 1),
                len(operation.get("attempts") or []),
            )
            if attempt not in storage_attempts:
                storage_attempts.add(attempt)
                # Observe each bounded copy attempt plus ordinary apply and
                # readiness. Repeated reads of one attempt never renew the wait.
                deadline = max(
                    deadline,
                    time.time()
                    + _CONTROLLER_STORAGE_COPY_SECONDS
                    + _CONTROLLER_POLL_TIMEOUT_SECONDS,
                )
        if status != last_status:
            print(f"Controller operation {operation_id}: {status}", flush=True)
            last_status = status
        if status == "succeeded":
            installed = (operation.get("installed") or {}).get("image", "")
            print(f"Update installed: {installed}", flush=True)
            return 0
        if status == "partially_verified":
            print(
                "Update installed with explicit verification gaps: "
                f"{_redact_diagnostics(json.dumps(operation.get('verification', [])))}",
                flush=True,
            )
            return 2
        if status == "failed":
            failure = (
                f"Controller operation {operation_id} failed: "
                f"{_redact_diagnostics(operation.get('errorSummary', 'unknown error'))}."
            )
            if refresh_controller_on_failure and not requested_controller_tried:
                requested_controller_tried = True
                refreshed, refresh_detail = _refresh_controller_to_requested(
                    record, repo, controller_url
                )
                if refreshed:
                    print(
                        f"{failure} Retrying with the requested release's controller.",
                        flush=True,
                    )
                    _retry_controller_operation(
                        controller_url,
                        secret,
                        operation_id,
                        operation.get("attemptGroup", 1),
                        failure,
                    )
                    last_status = None
                    deadline = time.time() + _CONTROLLER_POLL_TIMEOUT_SECONDS
                    continue
                failure += (
                    " The requested release's controller was not tried: "
                    f"{_redact_diagnostics(refresh_detail)}."
                )
            raise RuntimeError(
                f"{failure} Retry it from Settings Operations or rerun this "
                "command for a new attempt; the original error stays in its record."
            )
        if status == "superseded":
            raise RuntimeError(
                f"Controller operation {operation_id} was superseded: "
                f"{_redact_diagnostics(operation.get('supersededReason', ''))}"
            )
        if time.time() > deadline:
            raise RuntimeError(
                f"Controller operation {operation_id} did not finish before "
                "its observation deadline; reattach with "
                f"--resume {submission_id} or inspect the "
                "controller operation directly."
            )
        _sleep(_CONTROLLER_POLL_INTERVAL_SECONDS)


def _retry_controller_operation(
    controller_url, secret, operation_id, attempt_group, failure
):
    """Start the controller's fresh attempt group for the same operation.

    The controller applies inside the request, so a transport error may be a
    lost answer or a request that never arrived (a just-recreated controller
    refusing connections). Observation decides: a new attempt group means the
    retry started; an unchanged failed record is retried within the budget.
    A duplicate that does arrive is refused by the controller, never applied.
    """

    def started():
        try:
            _, observed = _controller_call(
                controller_url, secret, "GET", f"/v1/operations/{operation_id}"
            )
        except ControllerUnreachableError:
            return False
        return (
            observed.get("status") != "failed"
            or observed.get("attemptGroup", 1) != attempt_group
        )

    last_error = None
    for attempt in range(_CONTROLLER_SUBMIT_ATTEMPTS):
        if attempt:
            _sleep(_CONTROLLER_POLL_INTERVAL_SECONDS)
        try:
            _controller_call(
                controller_url,
                secret,
                "POST",
                f"/v1/operations/{operation_id}/retry",
                timeout=_CONTROLLER_SUBMIT_TIMEOUT_SECONDS,
            )
            return
        except ControllerHTTPError as exc:
            # A refusal of a repeated request can mean the first one arrived.
            if attempt and started():
                return
            raise RuntimeError(
                f"{failure} The controller refused its retry: {exc}"
            ) from None
        except ControllerUnreachableError as exc:
            last_error = exc
        if started():
            return
    raise RuntimeError(
        f"{failure} The refreshed controller did not accept its retry: {last_error}"
    )


def _compose_ps_state(*, repo, project):
    """Return {service name: sorted port bindings} for the Compose project."""
    output = run(
        ["docker", "compose", "--project-name", project, "ps", "--format", "json"],
        cwd=repo,
    )
    try:
        records = json.loads(output or "[]")
    except ValueError:
        records = []
        for line in (output or "").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except ValueError:
                continue
    if isinstance(records, dict):
        records = [records]
    state = {}
    for item in records:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or item.get("Service") or "")
        bindings = sorted(
            "{url}:{published}->{target}/{proto}".format(
                url=pub.get("URL") or "",
                published=pub.get("PublishedPort") or "",
                target=pub.get("TargetPort") or "",
                proto=pub.get("Protocol") or "",
            )
            for pub in (item.get("Publishers") or [])
            if isinstance(pub, dict)
        )
        if name:
            state[name] = bindings
    return state


def _check_operator_url(url, *, timeout_seconds=30):
    import urllib.request

    target = url.rstrip("/") + "/healthz"
    request = urllib.request.Request(target, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            status = response.getcode()
    except Exception as exc:
        raise RuntimeError(
            f"Operator URL {url} failed its health check; deployment update did not verify"
        ) from exc
    if status != 200:
        raise RuntimeError(
            f"Operator URL {url} returned HTTP {status} from /healthz; deployment update did not verify"
        )


def _local_build_update(args, repo):
    """Recreate the stack on the live-source development overlay.

    Development-only: exercises the working tree without building,
    publishing, or pinning any image. Writes no release submission and
    claims no digest. Deployment-owned `.env` is never modified.
    """
    head = run(["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=repo)
    dirty = bool(
        run(
            ["git", "status", "--porcelain=v1", "--untracked-files=no"], cwd=repo
        ).strip()
    )
    overlay = repo / "docker-compose.development.yaml"
    if not overlay.exists():
        overlay = repo / "docker-compose.development.yml"
    if args.dry_run:
        print(
            json.dumps(
                {
                    "action": "local_source_overlay_update",
                    "repository": str(repo),
                    "source": "working-tree",
                    "head": head,
                    "dirty": dirty,
                    "overlay": overlay.name if overlay.exists() else None,
                    "operatorUrls": list(args.operator_url),
                    "checkoutMutation": False,
                    "releaseSubmission": "none (development-only; not an immutable release)",
                }
            )
        )
        return 0
    if not overlay.exists():
        raise RuntimeError(
            "The repository has no live-source development overlay; refusing a local working-tree update"
        )
    rendered = json.loads(
        run(["docker", "compose", "config", "--format", "json"], cwd=repo)
    )
    project = _compose_project(repo, args.compose_project, rendered["name"])
    before = _compose_ps_state(repo=repo, project=project)
    if not before:
        raise RuntimeError(
            "Could not read pre-update Compose state; refusing a local working-tree update without a binding baseline"
        )
    command = [
        "docker",
        "compose",
        "--project-name",
        project,
        "--project-directory",
        str(repo),
        "-f",
        "docker-compose.yaml",
        "-f",
        overlay.name,
        "up",
        "-d",
        "--wait",
        "--wait-timeout",
        "600",
    ]
    result = subprocess.run(
        command, cwd=repo, capture_output=True, text=True, timeout=900
    )
    if result.returncode:
        raise RuntimeError(
            f"docker compose up failed (exit {result.returncode}); deployment remains on its previous containers"
        )
    after = _compose_ps_state(repo=repo, project=project)
    for name, bindings in before.items():
        if after.get(name) != bindings:
            raise RuntimeError(
                f"Published bindings changed for {name}; expected the overlay update to preserve operator access"
            )
    for url in args.operator_url:
        _check_operator_url(url)
    print(
        "Local working-tree overlay update verified (development-only; not an "
        f"immutable release; head {head[:12]}{' dirty' if dirty else ''})",
        flush=True,
    )
    return 0


def cli(argv=None):
    """Report expected operational failures without a Python traceback."""
    try:
        return main(argv)
    except (RuntimeError, ValueError) as exc:
        print(f"Update failed: {_redact_diagnostics(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(cli())
