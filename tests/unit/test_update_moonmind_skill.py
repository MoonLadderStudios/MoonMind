"""The portable updater selects one source/image without editing live source."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "update_release_skill",
    ROOT / ".agents/skills/update-moonmind/scripts/update_release.py",
)
update = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(update)


@pytest.fixture(autouse=True)
def isolate_controller_lifecycle(monkeypatch):
    """Release selection tests leave bootstrap to its handoff/lifecycle suites."""
    monkeypatch.setattr(
        update, "_ensure_controller_journal_transition", lambda *args, **kwargs: None
    )


@pytest.mark.parametrize("operator_url", [None, "http://installed.example:7000"])
def test_update_installs_latest_image_and_preserves_checkout(
    tmp_path, monkeypatch, operator_url
):
    repo = tmp_path / "installed"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], text=True
        ).strip()

    git("init", "-b", "main")
    git("config", "user.email", "qualification@example.invalid")
    git("config", "user.name", "Qualification")
    (repo / "source.txt").write_text("committed source")
    git("add", ".")
    git("commit", "-m", "source")
    checkout_revision = git("rev-parse", "HEAD")
    # Whatever `latest` was built from is installed; the local checkout and
    # the remote branch play no part in choosing it.
    revision = "f" * 40
    (repo / "source.txt").write_text("operator edits")
    (repo / ".env").write_text(
        "AUTH_PROVIDER=disabled\nMOONMIND_API_PUBLISH_HOST=192.0.2.4\n"
    )
    original_run = subprocess.run
    commands = []
    git_calls = []
    digest = "sha256:" + "a" * 64
    image = f"ghcr.io/moonladderstudios/moonmind@{digest}"
    posted = []

    class FakeResponse:
        def __init__(self, status, payload):
            self.status = status
            self._payload = payload

        def read(self):
            return json.dumps(self._payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout=None):
        url = request.full_url
        if request.method == "GET" and url.endswith("/v1/healthz"):
            assert request.get_header("Authorization") == "Bearer test-secret"
            return FakeResponse(
                200, {"status": "ok", "capabilities": list(update._REQUIRED_CONTROLLER_CAPABILITIES)}
            )
        if request.method == "POST" and url.endswith("/v1/operations"):
            payload = json.loads(request.data.decode("utf-8"))
            assert payload["stack"] == "moonmind"
            assert payload["desiredImage"] == image
            assert payload["sourceRevision"] == revision
            assert payload["target"]["project"] == "existing-project"
            assert payload["target"]["projectDir"] == str(repo)
            assert "docker-compose.yaml" in payload["target"]["composeFiles"]
            # The standalone controller owns execution over its own transport;
            # proxy substrate is never recreated through the update.
            assert "controller" not in payload["target"]["services"]
            assert "docker-proxy" not in payload["target"]["services"]
            assert "sandbox-egress-proxy" not in payload["target"]["services"]
            assert request.get_header("Authorization") == "Bearer test-secret"
            posted.append(payload)
            return FakeResponse(202, {"operationId": "op-1", "status": "pending"})
        assert request.method == "GET" and url.endswith("/v1/operations/op-1")
        assert request.get_header("Authorization") == "Bearer test-secret"
        return FakeResponse(
            200,
            {
                "operationId": "op-1",
                "status": "succeeded",
                "installed": {"image": image},
            },
        )

    def command(args, **kwargs):
        if args[0] != "docker":
            if args[0] == "git":
                git_calls.append(args)
            return original_run(args, **kwargs)
        commands.append(args)
        if args[1:3] == ["image", "inspect"]:
            assert args[3] == "ghcr.io/moonladderstudios/moonmind:latest"
            output = json.dumps(
                [
                    {
                        "RepoDigests": [f"ghcr.io/moonladderstudios/moonmind@{digest}"],
                        "Config": {
                            "Labels": {"org.opencontainers.image.revision": revision}
                        },
                    }
                ]
            )
        elif args[1:3] == ["compose", "config"]:
            output = json.dumps(
                {
                    "name": "existing-project",
                    "services": {"api": {}, "worker": {}, "controller": {}, "docker-proxy": {}},
                }
            )
        else:
            assert args[1:] == ["pull", "ghcr.io/moonladderstudios/moonmind:latest"]
            output = ""
        return SimpleNamespace(returncode=0, stdout=output)

    monkeypatch.setattr(update.subprocess, "run", command)
    monkeypatch.setattr(update, "_open_controller", fake_urlopen)
    secret_file = (
        repo / "deploy" / "state" / "controller" / "secrets" / "controller-bearer"
    )
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    secret_file.write_text("test-secret\n")
    args = ["--repo", str(repo)] + (
        ["--operator-url", operator_url] if operator_url else []
    )
    assert update.main(args) == 0
    assert len(posted) == 1
    assert posted[0]["reason"] == "Update to latest"
    # The standalone controller owns execution: no application-owned
    # updater container is launched from the target image.
    assert not any(item[1] == "run" for item in commands)
    submission = next((repo / "deploy/state/release-submissions").glob("*.json"))
    record = json.loads(submission.read_text())
    assert record["inputs"]["sourceRevision"] == revision
    assert update.main(["--repo", str(repo), "--resume", submission.stem]) == 0
    with pytest.raises(ValueError, match="original operator URLs"):
        update.main(
            [
                "--repo",
                str(repo),
                "--resume",
                submission.stem,
                "--operator-url",
                "http://different.example:7000",
            ]
        )
    assert len([item for item in commands if item[1] == "pull"]) == 1
    assert len(list((repo / "deploy/state/release-submissions").glob("*.json"))) == 1
    assert git_calls == [], "the update never consults git"
    assert (repo / "source.txt").read_text() == "operator edits"
    assert (
        repo / ".env"
    ).read_text() == "AUTH_PROVIDER=disabled\nMOONMIND_API_PUBLISH_HOST=192.0.2.4\n"
    assert git("rev-parse", "HEAD") == checkout_revision


def test_submit_via_controller_requires_an_installed_controller(tmp_path):
    record = {"project": "existing-project", "image": "img", "inputs": {}}
    with pytest.raises(RuntimeError, match="Controller secret is missing"):
        update._submit_via_controller(
            record, tmp_path, controller_url="http://127.0.0.1:9", secret_file=None
        )


class _FakeControllerResponse:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.mark.parametrize("partial_install", [False, True])
def test_bare_invocation_without_running_controller_installs_it_from_the_release(
    tmp_path, monkeypatch, capsys, partial_install
):
    """A bare update installs and starts the controller, then submits to it.

    Covers a deployment that never installed the controller and one where
    bootstrap left a secret but the controller never started. No
    application-owned updater container is launched.
    """
    monkeypatch.delenv("MOONMIND_CONTROLLER_SECRET_FILE", raising=False)
    monkeypatch.delenv("MOONMIND_CONTROLLER_URL", raising=False)
    repo = tmp_path / "installed"
    repo.mkdir()
    state = repo / "deploy/state/controller"
    if partial_install:
        _install_controller_secret(repo)
        (state / "controller-identity.json").write_text(
            json.dumps({"project": "moonmind-controller-test", "port": 8472})
        )
        (state / "controller-compose.yaml").write_text("services: {}\n")
    git = _init_repo(repo)
    revision = git("rev-parse", "HEAD")
    git("remote", "add", "origin", str(repo))
    original_run = subprocess.run
    digest = "sha256:" + "c" * 64
    image = f"ghcr.io/moonladderstudios/moonmind@{digest}"
    lifecycle = []
    exported = []
    docker_runs = []

    def command(args, **kwargs):
        if args[0] == update.sys.executable and str(args[1]).endswith("bootstrap.py"):
            assert Path(args[1]).read_text() == "# release host lifecycle source"
            lifecycle.append(args[2:])
            if args[2] == "install":
                # The real bootstrap writes the deployment-owned secret and
                # identity; the derived endpoint port comes from it.
                _install_controller_secret(repo)
                (state / "controller-identity.json").write_text(
                    json.dumps({"project": "moonmind-controller-test", "port": 8533})
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[0] != "docker":
            return original_run(args, **kwargs)
        if args[1:3] == ["image", "inspect"]:
            output = json.dumps(
                [
                    {
                        "RepoDigests": [image],
                        "Config": {
                            "Labels": {"org.opencontainers.image.revision": revision}
                        },
                    }
                ]
            )
        elif args[1] == "compose" and "config" in args:
            output = json.dumps(
                {
                    "name": "existing-project",
                    "services": {
                        "api": {},
                        "docker-proxy": {},
                    },
                }
            )
        elif args[1] == "run":
            docker_runs.append(args)
            assert image in args
            assert "--network=none" in args
            exported.append(image)
            output = json.dumps(
                {
                    "bootstrap.py": "# release host lifecycle source",
                    "server.py": "# release controller source",
                }
            )
        elif args[1] == "ps":
            output = ""
        else:
            assert args[1] == "pull", args
            output = ""
        return SimpleNamespace(returncode=0, stdout=output, stderr="")

    posted = []

    def controller(request, timeout=None):
        started = any(step[0] == "start" for step in lifecycle)
        if not started:
            assert partial_install, "an uninstalled controller must not be contacted"
            assert request.full_url.endswith("/v1/healthz")
            raise update.urllib.error.URLError("connection refused")
        assert request.full_url.startswith("http://127.0.0.1:8533/")
        if request.full_url.endswith("/v1/healthz"):
            return _FakeControllerResponse(
                200, {"status": "ok", "capabilities": list(update._REQUIRED_CONTROLLER_CAPABILITIES)}
            )
        if request.method == "POST":
            posted.append(json.loads(request.data.decode("utf-8")))
            return _FakeControllerResponse(
                202, {"operationId": "op-1", "status": "pending"}
            )
        return _FakeControllerResponse(
            200,
            {
                "operationId": "op-1",
                "status": "succeeded",
                "installed": {"image": image},
            },
        )

    monkeypatch.setattr(update.subprocess, "run", command)
    monkeypatch.setattr(update, "_open_controller", controller)
    assert update.main(["--repo", str(repo)]) == 0
    assert [step[0] for step in lifecycle] == ["install", "start"]
    for step in lifecycle:
        options = dict(zip(step[1::2], step[2::2]))
        assert options["--image"] == image
        assert options["--state-dir"] == str(state)
        assert options["--repo"] == str(repo)
        assert options["--target-project"] == "existing-project"
    # The only container run is the no-network source export of the release.
    assert len(docker_runs) == 1
    assert len(posted) == 1
    assert posted[0]["desiredImage"] == image
    out = capsys.readouterr().out
    assert "controller is not installed" in out.lower() or "never started" in out
    assert "application-owned updater" not in out


def test_release_image_without_controller_source_is_refused(tmp_path, monkeypatch):
    """No other updater is started when the release cannot supply the controller."""
    monkeypatch.setattr(update, "run", lambda args, **kwargs: "{}")
    with pytest.raises(RuntimeError, match="does not supply"):
        update._install_controller(
            {"project": "moonmind", "image": "ghcr.io/org/moonmind@sha256:" + "e" * 64},
            tmp_path,
        )


def test_legacy_direct_option_no_longer_exists(tmp_path):
    with pytest.raises(SystemExit):
        update.main(["--repo", str(tmp_path), "--legacy-direct", "--dry-run"])


def test_explicit_controller_secret_file_must_exist(tmp_path, monkeypatch):
    """An explicitly selected controller is never silently bypassed."""
    record = {
        "project": "existing-project",
        "image": "img",
        "inputs": {},
        "context": {},
    }
    monkeypatch.setattr(
        update, "_install_controller", lambda *a, **k: pytest.fail("install")
    )
    with pytest.raises(RuntimeError, match="Controller secret is missing"):
        update._submit_release(
            record,
            tmp_path,
            controller_url="http://127.0.0.1:9",
            secret_file=str(tmp_path / "missing-secret"),
        )


@pytest.mark.parametrize("owned_state", ["record", "container", "compose-down"])
def test_unreachable_controller_with_owned_state_keeps_recovery_authority(
    tmp_path, monkeypatch, owned_state
):
    repo = tmp_path / "installed"
    repo.mkdir()
    _install_controller_secret(repo)
    state = repo / "deploy/state/controller"
    identity = {"project": "moonmind-controller-test", "port": 8472}
    if owned_state == "compose-down":
        # Compose records the project even if no updates were submitted
        # between the first successful startup and docker compose down.
        identity["targetProject"] = identity["project"]
        (state / "controller-compose.yaml").touch()
    (state / "controller-identity.json").write_text(json.dumps(identity))
    if owned_state == "record":
        operations = state / "operations"
        operations.mkdir()
        (operations / "pending.json").write_text("{}")

    def unreachable(*args, **kwargs):
        raise update.ControllerUnreachableError("controller unavailable")

    monkeypatch.setattr(update, "_controller_call", unreachable)
    # The controller's host-owned bootstrap remains the recovery owner;
    # an endpoint outage never reinstalls it or starts another updater.
    resumed = []

    def resume_controller(*args, **kwargs):
        resumed.append(args)
        raise update.ControllerUnreachableError("controller unavailable")

    monkeypatch.setattr(update, "_submit_via_controller", resume_controller)
    monkeypatch.setattr(
        update, "_install_controller", lambda *a, **k: pytest.fail("install")
    )
    monkeypatch.setattr(
        update,
        "run",
        lambda *a, **k: "container-id" if owned_state == "container" else "",
    )
    with pytest.raises(update.ControllerUnreachableError):
        update._submit_release(
            {"project": "moonmind", "image": "image"},
            repo,
            controller_url="http://127.0.0.1:8472",
            secret_file=None,
        )
    assert len(resumed) == 1


def test_never_started_controller_is_installed_before_the_same_submission(
    tmp_path, monkeypatch
):
    repo = tmp_path / "installed"
    repo.mkdir()
    _install_controller_secret(repo)
    (repo / "deploy/state/controller/controller-identity.json").write_text(
        json.dumps({"project": "moonmind-controller-test", "port": 8472})
    )
    steps = []

    def unreachable(*args, **kwargs):
        raise update.ControllerUnreachableError("controller unavailable")

    def install(record, _repo):
        steps.append(("install", record["image"]))

    def submit(
        record, _repo, *, controller_url, secret_file, refresh_controller_on_failure
    ):
        assert refresh_controller_on_failure is True
        steps.append(("submit", record["context"]["idempotency_key"]))
        return 0

    monkeypatch.setattr(update, "_controller_call", unreachable)
    monkeypatch.setattr(update, "run", lambda *a, **k: "")
    monkeypatch.setattr(update, "_install_controller", install)
    monkeypatch.setattr(update, "_submit_via_controller", submit)
    assert (
        update._submit_release(
            {
                "project": "moonmind",
                "image": "image",
                "context": {"idempotency_key": "host-update:sub-1"},
            },
            repo,
            controller_url="http://127.0.0.1:8472",
            secret_file=None,
        )
        == 0
    )
    assert steps == [("install", "image"), ("submit", "host-update:sub-1")]


def test_explicit_controller_url_never_falls_back(tmp_path, monkeypatch):
    (tmp_path / "deploy/state/controller").mkdir(parents=True)
    (tmp_path / "deploy/state/controller/controller-identity.json").write_text(
        json.dumps({"project": "moonmind-controller-test", "port": 8533})
    )
    submitted_urls = []

    def submit(
        _record, _repo, *, controller_url, secret_file, refresh_controller_on_failure
    ):
        assert refresh_controller_on_failure is False
        submitted_urls.append(controller_url)
        return 42

    monkeypatch.setattr(
        update, "_install_controller", lambda *a, **k: pytest.fail("install")
    )
    monkeypatch.setattr(update, "_submit_via_controller", submit)
    assert (
        update._submit_release(
            {"project": "moonmind", "image": "image"},
            tmp_path,
            controller_url="http://127.0.0.1:9",
            secret_file=None,
            controller_url_explicit=True,
        )
        == 42
    )
    assert submitted_urls == ["http://127.0.0.1:9"]


@pytest.mark.parametrize("host_port", [None, 32100])
def test_bare_update_uses_installed_controller_port(tmp_path, monkeypatch, host_port):
    monkeypatch.delenv("MOONMIND_CONTROLLER_URL", raising=False)
    repo = tmp_path / "installed"
    repo.mkdir()
    _install_controller_secret(repo)
    (repo / "deploy/state/controller/controller-identity.json").write_text(
        json.dumps({"project": "moonmind-controller-test", "port": 8533, **({"hostPort": host_port} if host_port else {})})
    )
    observed_urls = []

    def health(url, *_args, **_kwargs):
        observed_urls.append(url)
        return 200, {"status": "ok"}

    def submit(
        _record, _repo, *, controller_url, secret_file, refresh_controller_on_failure
    ):
        assert refresh_controller_on_failure is True
        observed_urls.append(controller_url)
        return 0

    monkeypatch.setattr(update, "_controller_call", health)
    monkeypatch.setattr(update, "_submit_via_controller", submit)
    assert (
        update._submit_release(
            {"project": "moonmind", "image": "image"},
            repo,
            controller_url="http://127.0.0.1:8472",
            secret_file=None,
        )
        == 0
    )
    assert observed_urls == [f"http://127.0.0.1:{host_port or 8533}"] * 2


def _install_controller_secret(repo, secret="test-secret"):
    path = repo / "deploy" / "state" / "controller" / "secrets" / "controller-bearer"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(secret + "\n")
    return secret


def _stub_controller_success(monkeypatch, image):
    """Route controller HTTP calls to an immediately succeeding operation."""
    posted = []

    class FakeResponse:
        def __init__(self, status, payload):
            self.status = status
            self._payload = payload

        def read(self):
            return json.dumps(self._payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout=None):
        if request.full_url.endswith("/v1/healthz"):
            return FakeResponse(
                200, {"status": "ok", "capabilities": list(update._REQUIRED_CONTROLLER_CAPABILITIES)}
            )
        if request.method == "POST":
            posted.append(json.loads(request.data.decode("utf-8")))
            return FakeResponse(202, {"operationId": "op-1", "status": "pending"})
        return FakeResponse(
            200,
            {
                "operationId": "op-1",
                "status": "succeeded",
                "installed": {"image": image},
            },
        )

    monkeypatch.setattr(update, "_open_controller", fake_urlopen)
    return posted


def test_dry_run_never_pulls_or_launches(tmp_path, monkeypatch, capsys):
    calls = []

    def inspect(args, **kwargs):
        calls.append(args)
        return ""

    monkeypatch.setattr(update, "run", inspect)
    assert update.main(["--repo", str(tmp_path), "--dry-run"]) == 0
    assert calls == []
    plan = json.loads(capsys.readouterr().out)
    assert plan["imageSource"] == "ghcr.io/moonladderstudios/moonmind:latest"


@pytest.mark.parametrize(
    "rendered",
    [
        {
            "name": "existing-project",
            "services": {
                "api": {
                    "ports": [
                        {"host_ip": "0.0.0.0", "published": "7000", "target": 8000}
                    ]
                }
            },
        },
        {
            "name": "existing-project",
            "services": {
                "api": {"ports": [{"host_ip": "", "published": "7000", "target": 8000}]}
            },
        },
        {
            "name": "existing-project",
            "services": {
                "api": {
                    "ports": [{"host_ip": "::", "published": "7000", "target": 8000}]
                }
            },
        },
        {
            "name": "existing-project",
            "services": {
                "api": {
                    "ports": [
                        {"host_ip": "192.0.2.4", "published": "7000", "target": 8000}
                    ]
                }
            },
        },
        {
            "name": "existing-project",
            "services": {
                "api": {
                    "environment": {"MOONMIND_PUBLIC_BASE_URL": "https://auth.example"},
                    "ports": [
                        {"host_ip": "0.0.0.0", "published": "7000", "target": 8000}
                    ],
                }
            },
        },
    ],
)
def test_bare_invocation_never_invents_operator_urls(tmp_path, monkeypatch, rendered):
    """The controller derives default origins from the effective deployment;
    only explicit --operator-url declarations belong to the submission."""
    repo = tmp_path / "installed"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], text=True
        ).strip()

    git("init", "-b", "main")
    git("config", "user.email", "qualification@example.invalid")
    git("config", "user.name", "Qualification")
    (repo / "source.txt").write_text("committed source")
    git("add", ".")
    git("commit", "-m", "source")
    revision = git("rev-parse", "HEAD")
    git("remote", "add", "origin", str(repo))
    original_run = subprocess.run
    digest = "sha256:" + "b" * 64

    def command(args, **kwargs):
        if args[0] != "docker":
            return original_run(args, **kwargs)
        if args[1:3] == ["image", "inspect"]:
            output = json.dumps(
                [
                    {
                        "RepoDigests": [f"ghcr.io/moonladderstudios/moonmind@{digest}"],
                        "Config": {
                            "Labels": {"org.opencontainers.image.revision": revision}
                        },
                    }
                ]
            )
        elif args[1:3] == ["compose", "config"]:
            output = json.dumps(rendered)
        elif args[1] == "run":
            output = "services: {}"
        elif args[1] == "compose":
            output = ""
        else:
            assert args[1] == "pull"
            output = ""
        return SimpleNamespace(returncode=0, stdout=output)

    monkeypatch.setattr(update.subprocess, "run", command)
    _install_controller_secret(repo)
    _stub_controller_success(
        monkeypatch, f"ghcr.io/moonladderstudios/moonmind@{digest}"
    )
    assert update.main(["--repo", str(repo)]) == 0
    submission = next((repo / "deploy/state/release-submissions").glob("*.json"))
    payload = json.loads(submission.read_text())
    assert "deployment_operator_urls" not in payload["context"]


def _init_repo(path):
    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(path), *args], text=True
        ).strip()

    git("init", "-b", "main")
    git("config", "user.email", "qualification@example.invalid")
    git("config", "user.name", "Qualification")
    (path / "source.txt").write_text("working tree source")
    git("add", ".")
    git("commit", "-m", "source")
    return git


def test_local_build_dry_run_never_builds_or_launches(tmp_path, monkeypatch, capsys):
    repo = tmp_path / "checkout"
    repo.mkdir()
    _init_repo(repo)
    calls = []

    def inspect(args, **kwargs):
        calls.append(args)
        return ""

    monkeypatch.setattr(update, "run", inspect)
    assert update.main(["--repo", str(repo), "--local-build", "--dry-run"]) == 0
    assert calls, "local dry-run must inspect the working tree"
    assert all(args[0] == "git" for args in calls)
    assert "local_source_overlay_update" in capsys.readouterr().out


@pytest.mark.parametrize("explicit_project", [None, "operator-selected"])
def test_local_build_preserves_the_installed_target(tmp_path, monkeypatch, explicit_project):
    repo = tmp_path / "checkout"
    repo.mkdir()
    _init_repo(repo)
    (repo / "docker-compose.development.yaml").write_text("services: {}\n")
    state = repo / "deploy/state/controller"
    state.mkdir(parents=True)
    (state / "controller-identity.json").write_text(
        json.dumps({"repo": str(repo), "targetProject": "installed-project"})
    )
    expected = explicit_project or "installed-project"
    commands = []

    def command(args, **kwargs):
        commands.append(args)
        if args[:3] == ["docker", "compose", "config"]:
            output = json.dumps({"name": "different-rendered-project"})
        elif args[:2] == ["docker", "compose"]:
            assert args[args.index("--project-name") + 1] == expected
            output = json.dumps([{"Name": "api", "Publishers": []}]) if "ps" in args else ""
        else:
            assert args[0] == "git"
            output = "a" * 40 if args[1] == "rev-parse" else ""
        return SimpleNamespace(returncode=0, stdout=output)

    monkeypatch.setattr(update.subprocess, "run", command)
    args = ["--repo", str(repo), "--local-build"]
    if explicit_project:
        args.extend(["--compose-project", explicit_project])
    assert update.main(args) == 0
    assert len([args for args in commands if "up" in args]) == 1
    assert not (repo / "deploy/state/release-submissions").exists()


@pytest.mark.parametrize(
    "extra",
    [
        ["--resume", "00000000-0000-0000-0000-000000000000"],
        ["--image-repository", "example.invalid/custom"],
    ],
)
def test_local_build_rejects_release_inputs(tmp_path, extra):
    with pytest.raises(ValueError):
        update.main(["--repo", str(tmp_path), "--local-build", *extra])


@pytest.mark.parametrize(
    ("daemon_output", "hint"),
    [
        (
            "Error response from daemon: manifest for ghcr.io/moonladderstudios/moonmind:latest not found: manifest unknown",
            "no published image",
        ),
        (
            'Error response from daemon: Head "https://ghcr.io/v2/x/manifests/latest": unauthorized: authentication required',
            "docker login ghcr.io",
        ),
        (
            "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?",
            "Docker daemon is unreachable",
        ),
        (
            "Error response from daemon: write /var/lib/desktop-containerd/daemon/io.containerd.metadata.v1.bolt/meta.db: read-only file system",
            "Docker storage is not writable",
        ),
        (
            "failed to register layer: no space left on device",
            "Docker storage is not writable",
        ),
    ],
)
def test_run_reports_actionable_docker_pull_diagnostics(
    tmp_path, monkeypatch, daemon_output, hint
):
    def failing(args, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr=daemon_output)

    monkeypatch.setattr(update.subprocess, "run", failing)
    with pytest.raises(RuntimeError) as excinfo:
        update.run(
            ["docker", "pull", "ghcr.io/moonladderstudios/moonmind:latest"],
            cwd=tmp_path,
        )
    message = str(excinfo.value)
    assert "docker pull failed (exit 1)" in message
    assert "ghcr.io/moonladderstudios/moonmind:latest" in message
    assert daemon_output in message
    assert hint in message


def test_run_redacts_credentials_in_diagnostics(tmp_path, monkeypatch):
    def failing(args, **kwargs):
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="Head https://user:s3cr3t-token@ghcr.io/v2/x: unauthorized token=abcdef123456",
        )

    monkeypatch.setattr(update.subprocess, "run", failing)
    with pytest.raises(RuntimeError) as excinfo:
        update.run(
            ["docker", "pull", "ghcr.io/moonladderstudios/moonmind:latest"],
            cwd=tmp_path,
        )
    message = str(excinfo.value)
    assert "s3cr3t-token" not in message
    assert "***@" in message
    assert "token=***" in message


@pytest.mark.parametrize(
    ("diagnostic", "hint"),
    [
        ("manifest unknown", "no published image"),
        ("unauthorized: authentication required", "docker login"),
        ("failed to register layer: no space left on device", "Docker storage"),
    ],
)
def test_pull_failure_reports_latest_without_waiting(
    tmp_path, monkeypatch, diagnostic, hint
):
    """`latest` is pulled once; a failure is reported, never waited out."""
    pulls = []

    def command(args, **kwargs):
        assert args[:2] == ["docker", "pull"], args
        pulls.append(args[2])
        return SimpleNamespace(returncode=1, stdout="", stderr=diagnostic)

    sleeps = []
    monkeypatch.setattr(update.subprocess, "run", command)
    monkeypatch.setattr(update, "_sleep", lambda seconds: sleeps.append(seconds))
    with pytest.raises(RuntimeError, match=hint) as excinfo:
        update.main(["--repo", str(tmp_path)])
    assert pulls == ["ghcr.io/moonladderstudios/moonmind:latest"]
    assert sleeps == []
    assert "ghcr.io/moonladderstudios/moonmind:latest" in str(excinfo.value)
    assert not (tmp_path / "deploy/state/release-submissions").exists()


def test_resolve_compose_files_defaults_to_base_plus_override(tmp_path, monkeypatch):
    monkeypatch.delenv("COMPOSE_FILE", raising=False)
    assert update._resolve_compose_files(tmp_path) == ["docker-compose.yaml"]
    (tmp_path / "docker-compose.override.yaml").write_text("services: {}\n")
    assert update._resolve_compose_files(tmp_path) == [
        "docker-compose.yaml",
        "docker-compose.override.yaml",
    ]


def test_resolve_compose_files_honors_deployment_selection(tmp_path, monkeypatch):
    (tmp_path / "docker-compose.yaml").write_text("services: {}\n")
    (tmp_path / "site.yaml").write_text("services: {}\n")
    monkeypatch.setenv("COMPOSE_FILE", "docker-compose.yaml:site.yaml")
    assert update._resolve_compose_files(tmp_path) == [
        "docker-compose.yaml",
        "site.yaml",
    ]


def test_resolve_compose_files_rejects_missing_selection(tmp_path, monkeypatch):
    monkeypatch.setenv("COMPOSE_FILE", "docker-compose.yaml:missing.yaml")
    with pytest.raises(RuntimeError, match="does not exist"):
        update._resolve_compose_files(tmp_path)


@pytest.mark.parametrize("local_controller", [True, False])
def test_submit_via_controller_passes_resolved_file_set_and_idempotency(
    tmp_path, monkeypatch, local_controller
):
    repo = tmp_path / "checkout"
    repo.mkdir()
    (repo / "docker-compose.yaml").write_text("services: {}\n")
    (repo / "site.yaml").write_text("services: {}\n")
    (repo / ".env").write_text("AUTH_PROVIDER=disabled\n")
    monkeypatch.setenv("COMPOSE_FILE", "docker-compose.yaml:site.yaml")
    _install_controller_secret(repo)
    mount = tmp_path / "controller-mount"
    mount.symlink_to(repo, target_is_directory=True)
    (repo / "deploy/state/controller/controller-identity.json").write_text(
        json.dumps({"repo": str(mount), "port": 8472, "targetProject": "existing-project"})
    )
    image = "ghcr.io/moonladderstudios/moonmind@sha256:" + "b" * 64
    posted = _stub_controller_success(monkeypatch, image)
    monkeypatch.setattr(
        update,
        "run",
        lambda args, **kwargs: json.dumps(
            {"name": "existing-project", "services": {"api": {}}}
        ),
    )
    record = {
        "project": "existing-project",
        "image": image,
        "inputs": {"sourceRevision": "rev1", "reason": "test"},
        "context": {
            "idempotency_key": "host-update:sub-1",
            "deployment_operator_urls": ["http://installed.example:7000"],
        },
        "submissionId": "sub-1",
    }
    url = "http://127.0.0.1:8472" if local_controller else "https://remote.example"
    assert (
        update._submit_via_controller(
            record, repo, controller_url=url, secret_file=None
        )
        == 0
    )
    target = posted[0]["target"]
    assert target["composeFiles"] == ["docker-compose.yaml", "site.yaml"]
    expected_dir = mount if local_controller else repo
    assert target["projectDir"] == str(expected_dir)
    assert target["envFile"] == str(expected_dir / ".env")
    assert target["operatorUrls"] == ["http://installed.example:7000"]
    assert target["idempotencyKey"] == "host-update:sub-1"


def test_install_notice_does_not_log_secret_path(tmp_path, monkeypatch, capsys):
    """CodeQL clear-text logging: the install notice must not log secrets."""
    record = {
        "project": "existing-project",
        "image": "img",
        "inputs": {},
        "context": {},
    }
    monkeypatch.delenv("MOONMIND_CONTROLLER_SECRET_FILE", raising=False)
    monkeypatch.setattr(update, "_install_controller", lambda *args, **kwargs: None)
    monkeypatch.setattr(update, "_submit_via_controller", lambda *args, **kwargs: 0)
    assert (
        update._submit_release(
            record,
            tmp_path,
            controller_url="http://127.0.0.1:9",
            secret_file=None,
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "controller is not installed" in out
    assert "controller-bearer" not in out
    assert "secret" not in out.lower()


def test_resume_without_controller_installs_it_and_reattaches(tmp_path, monkeypatch):
    """A resumed submission installs the controller and keeps its identity.

    No application-owned updater exists to fork. The resumed record keeps
    its idempotency key, so the controller operation identity derived from
    it reattaches instead of starting a second writer, and any legacy
    writer still running is deferred by the controller's own cutover probe.
    """
    repo = tmp_path / "installed"
    repo.mkdir()
    submissions = repo / "deploy" / "state" / "release-submissions"
    submissions.mkdir(parents=True)
    submission_id = "00000000-0000-0000-0000-000000000000"
    record = {
        "repo": str(repo),
        "project": "existing-project",
        "image": "img",
        "inputs": {},
        "context": {"idempotency_key": f"host-update:{submission_id}"},
    }
    (submissions / f"{submission_id}.json").write_text(json.dumps(record))
    monkeypatch.delenv("MOONMIND_CONTROLLER_SECRET_FILE", raising=False)
    steps = []
    monkeypatch.setattr(
        update, "_install_controller", lambda record, _repo: steps.append("install")
    )

    def submit(
        record, _repo, *, controller_url, secret_file, refresh_controller_on_failure
    ):
        assert refresh_controller_on_failure is True
        steps.append(update._controller_operation_id(record["context"]))
        return 0

    monkeypatch.setattr(update, "_submit_via_controller", submit)
    assert update.main(["--repo", str(repo), "--resume", submission_id]) == 0
    assert steps == ["install", f"host-{submission_id}"]


@pytest.mark.parametrize("same_checkout", [True, False])
def test_resume_identifies_the_checkout_across_host_aliases(tmp_path, same_checkout):
    repo = tmp_path / "checkout"
    submissions = repo / "deploy/state/release-submissions"
    submissions.mkdir(parents=True)
    original_path = tmp_path / "original-spelling"
    if same_checkout:
        original_path.symlink_to(repo, target_is_directory=True)
    else:
        original_path.mkdir()
    submission_id = "00000000-0000-0000-0000-000000000000"
    (submissions / f"{submission_id}.json").write_text(
        json.dumps({"repo": str(original_path), "image": "recorded-image"})
    )
    args = ["--repo", str(repo), "--resume", submission_id, "--dry-run"]
    if same_checkout:
        assert update.main(args) == 0
    else:
        with pytest.raises(ValueError, match="another deployment"):
            update.main(args)


def _controller_poll_fixture(tmp_path, monkeypatch, statuses):
    """POST returns pending; each GET yields the next status or raises it."""
    import urllib.error

    _install_controller_secret(tmp_path)
    gets = []

    class FakeResponse:
        def __init__(self, status, payload):
            self.status = status
            self._payload = payload

        def read(self):
            return json.dumps(self._payload).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout=None):
        if request.full_url.endswith("/v1/healthz"):
            return FakeResponse(
                200, {"status": "ok", "capabilities": list(update._REQUIRED_CONTROLLER_CAPABILITIES)}
            )
        if request.method == "POST":
            return FakeResponse(202, {"operationId": "op-1", "status": "pending"})
        outcome = statuses[min(len(gets), len(statuses) - 1)]
        gets.append(outcome)
        if outcome == "unreachable":
            raise urllib.error.URLError("connection refused")
        return FakeResponse(
            200,
            {
                "operationId": "op-1",
                "installed": {"image": "img"},
                **(outcome if isinstance(outcome, dict) else {"status": outcome}),
            },
        )

    monkeypatch.setattr(update, "_open_controller", fake_urlopen)
    monkeypatch.setattr(update, "_sleep", lambda _seconds: None)
    monkeypatch.setattr(
        update,
        "run",
        lambda args, **kwargs: json.dumps(
            {"name": "moonmind", "services": {"api": {}}}
        ),
    )
    record = {
        "project": "moonmind",
        "image": "img",
        "inputs": {"sourceRevision": "rev1", "reason": "test"},
        "context": {"idempotency_key": "host-update:sub-1"},
    }
    return record, gets


def test_controller_status_read_outage_does_not_fail_confirmed_update(
    tmp_path, monkeypatch
):
    record, gets = _controller_poll_fixture(
        tmp_path, monkeypatch, ["unreachable", "succeeded"]
    )

    assert (
        update._submit_via_controller(
            record, tmp_path, controller_url="http://127.0.0.1:8472", secret_file=None
        )
        == 0
    )
    assert gets == ["unreachable", "succeeded"]


def test_controller_poll_timeout_names_the_resumable_submission(tmp_path, monkeypatch):
    record, _gets = _controller_poll_fixture(tmp_path, monkeypatch, ["applying"])
    monkeypatch.setattr(update, "_CONTROLLER_POLL_TIMEOUT_SECONDS", -1)

    with pytest.raises(RuntimeError, match="--resume sub-1 "):
        update._submit_via_controller(
            record, tmp_path, controller_url="http://127.0.0.1:8472", secret_file=None
        )


def test_host_observes_storage_copy_beyond_the_ordinary_poll_budget(
    tmp_path, monkeypatch
):
    copying = {
        "status": "staged",
        "omnigentStep": "storage-prepare",
        "attemptGroup": 1,
        "attempts": [],
    }
    record, gets = _controller_poll_fixture(
        tmp_path, monkeypatch, [copying, copying, "succeeded"]
    )
    clock = SimpleNamespace(value=0)
    monkeypatch.setattr(update, "time", SimpleNamespace(time=lambda: clock.value))
    monkeypatch.setattr(
        update, "_sleep", lambda _: setattr(clock, "value", clock.value + 3600)
    )
    assert (
        update._submit_via_controller(
            record, tmp_path, controller_url="http://127.0.0.1:8472", secret_file=None
        )
        == 0
    )
    assert len(gets) == 3 and clock.value == 7200


def test_unchanged_storage_copy_observations_do_not_extend_the_wait_forever(
    tmp_path, monkeypatch
):
    copying = {
        "status": "staged",
        "omnigentStep": "storage-prepare",
        "attemptGroup": 1,
        "attempts": [],
    }
    record, gets = _controller_poll_fixture(tmp_path, monkeypatch, [copying])
    clock = SimpleNamespace(value=0)
    monkeypatch.setattr(update, "time", SimpleNamespace(time=lambda: clock.value))
    monkeypatch.setattr(
        update, "_sleep", lambda _: setattr(clock, "value", clock.value + 3600)
    )
    with pytest.raises(RuntimeError, match="--resume sub-1"):
        update._submit_via_controller(
            record, tmp_path, controller_url="http://127.0.0.1:8472", secret_file=None
        )
    assert 5 <= len(gets) <= 7
