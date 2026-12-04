"""Compose apply semantics owned by the controller (REQ-03).

Semantic default: stage every image with `pull --policy always`, then apply
with detached `up -d --pull never --no-build` under bounded
timeouts. Full `down` and force-recreate are explicit repair operations only,
never automatic escalation. No volume/image pruning.
"""

import pytest
from conftest import load


class FakeRunner:
    def __init__(self, failures=None):
        self.commands = []
        self.failures = failures or {}

    def run(self, args, timeout_seconds):
        self.commands.append((tuple(args), timeout_seconds))
        for key, failure in self.failures.items():
            if key in args:
                raise failure
        return {"exit": 0, "output": "ok"}


def test_apply_prepares_journals_after_staging_before_any_recreation(controller_path):
    engine = load("engine")
    runner = FakeRunner()
    seen = []

    def prepare():
        assert "pull" in runner.commands[-1][0]
        assert not any("up" in command for command, _ in runner.commands)
        seen.append("prepared")

    engine.apply(
        runner,
        project="moonmind-test",
        project_dir="/srv/moonmind",
        compose_files=("docker-compose.yaml",),
        services=("api",),
        images=("image",),
        before_compose=prepare,
    )
    assert seen == ["prepared"]
    assert "up" in runner.commands[-1][0]


def test_failed_journal_preparation_never_recreates_consumers(controller_path):
    engine = load("engine")
    runner = FakeRunner()

    def prepare():
        raise RuntimeError("journal readers still running")

    with pytest.raises(RuntimeError, match="journal readers"):
        engine.apply(
            runner,
            project="moonmind-test",
            project_dir="/srv/moonmind",
            compose_files=("docker-compose.yaml",),
            services=("api",),
            images=("image",),
            before_compose=prepare,
        )
    assert not any("up" in command for command, _ in runner.commands)


def test_journal_storage_prepass_starts_only_selected_storage_without_recreation(controller_path):
    engine = load("engine")
    runner = FakeRunner()
    base = ("docker", "compose", "--project-name", "moonmind-test")
    engine.ensure_journal_storage(runner, base, ("api", "postgres", "minio", "worker"))
    assert len(runner.commands) == 1
    args, timeout = runner.commands[0]
    assert args[:len(base)] == base
    assert args[-2:] == ("postgres", "minio")
    assert "--no-recreate" in args and "--no-deps" in args
    assert "--wait" in args and timeout <= 900
    assert args[args.index("--pull") + 1] == "never"
    runner.commands.clear()
    engine.ensure_journal_storage(runner, base, ("api", "external-db-worker"))
    assert runner.commands == []


def test_apply_names_the_target_checkout_compose_files(controller_path):
    """A relative target file belongs to the project directory, not the cwd."""
    engine = load("engine")
    runner = FakeRunner()
    engine.apply(
        runner,
        project="moonmind",
        project_dir="/srv/moonmind",
        compose_files=("docker-compose.yaml", "/etc/moonmind/site.yaml"),
        services=("api",),
        images=("img:api",),
    )
    for command, _ in runner.commands:
        files = [command[i + 1] for i, arg in enumerate(command) if arg == "-f"]
        assert files == ["/srv/moonmind/docker-compose.yaml", "/etc/moonmind/site.yaml"]


def test_apply_stages_all_images_before_any_up(controller_path):
    engine = load("engine")
    runner = FakeRunner()
    engine.apply(
        runner,
        project="moonmind",
        project_dir="/srv/moonmind",
        compose_files=("docker-compose.yaml",),
        services=("api", "worker"),
        images=("img:api", "img:worker"),
    )
    def kind(cmd):
        if "pull" in cmd:
            return "pull"
        if "up" in cmd:
            return "up"
        return "?"

    kinds = [kind(cmd[0]) for cmd in runner.commands]
    assert kinds[0] == "pull"
    first_up = kinds.index("up")
    assert kinds[:first_up].count("pull") == 1
    assert all(k == "pull" for k in kinds[:first_up])


def test_apply_uses_changed_service_semantic_default(controller_path):
    engine = load("engine")
    runner = FakeRunner()
    engine.apply(
        runner,
        project="moonmind",
        project_dir="/srv/moonmind",
        compose_files=("docker-compose.yaml",),
        services=("api",),
        images=("img:api",),
    )
    pull = next(cmd for cmd, _ in runner.commands if "pull" in cmd)
    up = next(cmd for cmd, _ in runner.commands if "up" in cmd)
    assert "--policy" in pull and "always" in pull
    for flag in ("-d", "--pull", "never", "--no-build"):
        assert flag in up
    assert "--remove-orphans" not in up
    assert "--wait" not in up
    assert "--build" not in up
    assert "--force-recreate" not in up


def test_readiness_observes_recovering_health_without_reapplying(
    controller_path, monkeypatch
):
    engine = load("engine")
    import types

    elapsed = [0.0]
    observations = []

    def sleep(seconds):
        elapsed[0] += seconds

    def observe(runner, base, services, *, timeout_seconds):
        observations.append((elapsed[0], timeout_seconds))
        ready = elapsed[0] >= 600
        return {
            "services": {"api": ready},
            "health": {"api": "healthy" if ready else "unhealthy"},
        }

    monkeypatch.setattr(
        engine, "time", types.SimpleNamespace(monotonic=lambda: elapsed[0], sleep=sleep)
    )
    monkeypatch.setattr(engine, "observe_services", observe)
    runner = FakeRunner()
    result = engine.wait_for_services(
        runner, ("docker", "compose"), ("api",), timeout_seconds=900
    )

    assert result["services"] == {"api": True}
    assert 600 <= elapsed[0] < 900
    assert len(observations) > 1
    assert runner.commands == []


def test_readiness_deadline_retains_last_service_failure(controller_path, monkeypatch):
    engine = load("engine")
    import types

    elapsed = [0.0]
    monkeypatch.setattr(
        engine,
        "time",
        types.SimpleNamespace(
            monotonic=lambda: elapsed[0],
            sleep=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds),
        ),
    )
    observed = {"services": {"api": False}, "health": {"api": "unhealthy"}}
    monkeypatch.setattr(engine, "observe_services", lambda *a, **kw: observed)

    result = engine.wait_for_services(
        FakeRunner(), ("docker", "compose"), ("api",), timeout_seconds=23
    )

    assert elapsed[0] == 23
    assert result == observed


def test_readiness_retries_lost_observation_within_its_budget(
    controller_path, monkeypatch
):
    engine = load("engine")
    import types

    elapsed = [0.0]
    monkeypatch.setattr(
        engine,
        "time",
        types.SimpleNamespace(
            monotonic=lambda: elapsed[0],
            sleep=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds),
        ),
    )

    def observe(*args, **kwargs):
        if elapsed[0] == 0:
            raise engine.CommandError("ps", 1, "daemon unavailable")
        return {"services": {"api": True}}

    monkeypatch.setattr(engine, "observe_services", observe)
    assert engine.wait_for_services(FakeRunner(), (), ("api",), timeout_seconds=20)[
        "services"
    ]["api"]
    assert 0 < elapsed[0] <= 20


def test_readiness_observation_outage_exhausts_budget_with_original_error(
    controller_path, monkeypatch
):
    import types

    engine = load("engine")
    elapsed = [0.0]
    monkeypatch.setattr(
        engine,
        "time",
        types.SimpleNamespace(
            monotonic=lambda: elapsed[0],
            sleep=lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds),
        ),
    )

    def unavailable(*args, **kwargs):
        raise engine.CommandError("ps", 1, "Docker daemon connection refused")

    monkeypatch.setattr(engine, "observe_services", unavailable)
    with pytest.raises(engine.CommandError) as failure:
        engine.wait_for_services(FakeRunner(), (), ("api",), timeout_seconds=23)

    assert elapsed[0] == 23
    assert failure.value.output == "Docker daemon connection refused"


def test_commands_run_under_bounded_timeouts(controller_path):
    engine = load("engine")
    runner = FakeRunner()
    engine.apply(
        runner,
        project="moonmind",
        project_dir="/srv/moonmind",
        compose_files=("docker-compose.yaml",),
        services=("api",),
        images=("img:api",),
    )
    for _, timeout_seconds in runner.commands:
        assert 0 < timeout_seconds <= engine.MAX_COMMAND_TIMEOUT_SECONDS


def test_pull_failure_leaves_containers_untouched(controller_path):
    engine = load("engine")
    runner = FakeRunner(failures={"pull": engine.CommandError("pull", 1, "denied")})
    with pytest.raises(engine.StageError):
        engine.apply(
            runner,
            project="moonmind",
            project_dir="/srv/moonmind",
            compose_files=("docker-compose.yaml",),
            services=("api",),
            images=("img:api",),
        )
    assert all("up" not in cmd[0] for cmd, _ in runner.commands)


def test_apply_failure_surfaces_exit_status_and_redacted_tail(controller_path):
    engine = load("engine")
    runner = FakeRunner(
        failures={"up": engine.CommandError("up", 14, "token=s3cret boom" * 200)}
    )
    with pytest.raises(engine.ApplyError) as excinfo:
        engine.apply(
            runner,
            project="moonmind",
            project_dir="/srv/moonmind",
            compose_files=("docker-compose.yaml",),
            services=("api",),
            images=("img:api",),
        )
    assert excinfo.value.exit_status == 14
    assert "s3cret" not in str(excinfo.value)


COMPOSE_GLOBALS = (
    "--project-name", "moonmind", "--project-directory", "/srv/moonmind",
    "-f", "/srv/moonmind/docker-compose.yaml", "--env-file", "/srv/moonmind/.env",
)


@pytest.mark.parametrize(
    "command",
    [
        ("docker", "compose", "down"),
        ("docker", "compose", *COMPOSE_GLOBALS, "down", "--volumes"),
        ("docker", "compose", "up", "-d", "--force-recreate"),
        ("docker", "compose", *COMPOSE_GLOBALS, "up", "-d", "--force-recreate", "api"),
        ("docker", "volume", "prune", "-f"),
        ("docker", "volume", "rm", "moonmind_postgres"),
        ("docker", "image", "prune", "-f"),
        ("docker", "image", "rm", "ghcr.io/moonladderstudios/moonmind:latest"),
        ("docker", "rmi", "ghcr.io/moonladderstudios/moonmind:latest"),
        ("docker", "--host", "unix:///var/run/docker.sock", "rmi", "image"),
        ("docker", "system", "prune", "--all", "--force"),
    ],
)
def test_destructive_commands_are_never_generated(controller_path, command):
    engine = load("engine")
    with pytest.raises(ValueError, match="Refusing"):
        engine.assert_safe_command(command)


@pytest.mark.parametrize(
    "project,project_dir,service",
    [
        ("moonmind", "/home/armin/MoonMind", "api"),
        ("moonmind", "/opt/prunedale/MoonMind", "api"),
        ("moonmind", "/srv/terminal-apps/MoonMind", "api"),
        ("farmington", "/srv/moonmind", "api"),
        ("moonmind", "/srv/moonmind", "perminit"),
    ],
)
def test_names_containing_destructive_verbs_are_not_commands(
    controller_path, project, project_dir, service
):
    """Paths, project and service names are arguments, never subcommands."""
    engine = load("engine")
    runner = FakeRunner()
    base = engine.compose_base(
        project=project,
        project_dir=project_dir,
        compose_files=("docker-compose.yaml",),
        env_files=(f"{project_dir}/.env",),
    )
    services = ("postgres", service)
    engine.stage_images(runner, base, ("image",), services=services)
    engine.apply_services(runner, base, services)
    engine.run_command(runner, (*base, "config", "--services"), timeout_seconds=60)
    engine.run_command(
        runner,
        (*base, "ps", "--all", "--format", engine.SERVICE_OBSERVATION_FORMAT, *services),
        timeout_seconds=60,
    )
    subcommands = [command[len(base)] for command, _ in runner.commands]
    assert subcommands == ["pull", "up", "config", "ps"]


def test_pre_apply_treats_old_health_as_diagnostic_not_admission(controller_path):
    engine = load("engine")
    report = engine.pre_apply_checks(
        config_valid=True,
        storage_ok=True,
        access_preserved=True,
        old_service_health={"api": "unhealthy", "worker": "unknown"},
    )
    assert report["admitted"] is True
    assert report["oldHealth"]["status"] == "diagnostic"


def test_pre_apply_blocks_on_missing_storage_or_access(controller_path):
    engine = load("engine")
    report = engine.pre_apply_checks(
        config_valid=True,
        storage_ok=False,
        access_preserved=True,
        old_service_health={},
    )
    assert report["admitted"] is False


def test_refusing_to_replace_the_controller_itself(controller_path):
    engine = load("engine")
    with pytest.raises(engine.SelfReplacementError):
        engine.apply(
            runner=FakeRunner(),
            project="moonmind-controller",
            project_dir="/srv/controller",
            compose_files=("controller-compose.yaml",),
            services=("controller",),
            images=("img:controller",),
            own_service="controller",
        )


def test_compose_base_layers_env_files_in_order(controller_path):
    engine = load("engine")
    base = engine.compose_base(
        project="moonmind",
        project_dir="/srv/moonmind",
        compose_files=("docker-compose.yaml",),
        env_files=("/srv/moonmind/.env", "/state/image-overlays/op.env"),
    )
    env_flags = [base[i + 1] for i, part in enumerate(base) if part == "--env-file"]
    assert env_flags == ["/srv/moonmind/.env", "/state/image-overlays/op.env"]


def test_compose_base_keeps_single_env_file_compatibility(controller_path):
    engine = load("engine")
    base = engine.compose_base(
        project="moonmind",
        project_dir="/srv/moonmind",
        compose_files=("docker-compose.yaml",),
        env_file="/state/image-overlays/op.env",
    )
    assert "--env-file" in base
    assert "/state/image-overlays/op.env" in base


def test_apply_passes_layered_env_files_to_compose(controller_path):
    engine = load("engine")
    runner = FakeRunner()
    engine.apply(
        runner,
        project="moonmind",
        project_dir="/srv/moonmind",
        compose_files=("docker-compose.yaml",),
        services=("api",),
        images=("img:api",),
        env_files=("/srv/moonmind/.env", "/state/image-overlays/op.env"),
    )
    for cmd, _ in runner.commands:
        env_flags = [cmd[i + 1] for i, part in enumerate(cmd) if part == "--env-file"]
        assert env_flags == ["/srv/moonmind/.env", "/state/image-overlays/op.env"]


def test_observe_services_reports_only_running_selected_services(controller_path):
    import json as _json

    engine = load("engine")

    class _PsRunner:
        def __init__(self):
            self.commands = []

        def run(self, args, timeout_seconds):
            self.commands.append(tuple(args))
            assert "ps" in args
            return {
                "exit": 0,
                "output": "\n".join(
                    [
                        _json.dumps({"Service": "api", "State": "running"}),
                        _json.dumps({"Service": "worker", "State": "exited"}),
                    ]
                ),
            }

    runner = _PsRunner()
    base = engine.compose_base(
        project="moonmind",
        project_dir="/srv/moonmind",
        compose_files=("docker-compose.yaml",),
    )
    observed = engine.observe_services(runner, base, ("api", "worker"))
    assert observed["services"] == {"api": True, "worker": False}


def test_observe_services_accepts_completed_one_shots_but_not_failures(
    controller_path,
):
    import json as _json

    engine = load("engine")
    commands = []

    class _PsRunner:
        def run(self, args, timeout_seconds):
            commands.append(tuple(args))
            rows = [
                {"Service": "api", "State": "running", "ExitCode": 0},
                {"Service": "init-db", "State": "exited", "ExitCode": 0},
                {"Service": "codex-auth-init", "State": "exited", "ExitCode": 1},
                # A finished `compose run` container is not the service itself.
                {
                    "Service": "worker",
                    "State": "exited",
                    "ExitCode": 0,
                    "Labels": "com.docker.compose.oneoff=True,com.docker.compose.service=worker",
                },
            ]
            return {"exit": 0, "output": "\n".join(_json.dumps(r) for r in rows)}

    base = engine.compose_base(
        project="moonmind",
        project_dir="/srv/moonmind",
        compose_files=("docker-compose.yaml",),
    )
    observed = engine.observe_services(
        _PsRunner(), base, ("api", "init-db", "codex-auth-init", "worker")
    )
    assert observed["services"] == {
        "api": True,
        "init-db": True,
        "codex-auth-init": False,
        "worker": False,
    }
    assert observed["completed"] == ["init-db"]
    # Compose lists exited one-shot containers only with --all.
    assert "--all" in commands[0]


def test_service_observation_survives_verbose_compose_rows(controller_path, monkeypatch):
    import json
    import subprocess

    engine = load("engine")
    rows = [
        {"Service": name, "State": "running", "ExitCode": 0,
         "Labels": {"com.docker.compose.oneoff": "False"}}
        for name in ("postgres", "temporal-worker-agent-runtime", "temporal-worker-artifacts")
    ]
    commands = []

    def command(args, **kwargs):
        commands.append(args)
        formatted = args[args.index("--format") + 1]
        payload = rows if formatted != "json" else [
            {**row, "Command": "verbose-container-command " + "x" * 1500}
            for row in rows
        ]
        return subprocess.CompletedProcess(
            args, 0, stdout="\n".join(json.dumps(row) for row in payload), stderr="",
        )

    monkeypatch.setattr(engine.subprocess, "run", command)
    observed = engine.observe_services(
        engine.subprocess_runner(), ("docker", "compose"), tuple(row["Service"] for row in rows),
    )
    assert observed["services"] == {row["Service"]: True for row in rows}
    assert observed["completed"] == []
    projection = commands[0][commands[0].index("--format") + 1]
    assert '.Label "com.docker.compose.oneoff"' in projection
    assert ".ExitCode" in projection and ".State" in projection


def test_service_observation_checks_current_health(controller_path):
    import json

    engine = load("engine")
    rows = [
        {"Service": "healthy", "State": "running", "Health": "healthy"},
        {"Service": "plain", "State": "running", "Health": ""},
        {"Service": "unhealthy", "State": "running", "Health": "unhealthy"},
        {"Service": "unhealthy", "State": "running", "Health": "healthy"},
        {"Service": "starting", "State": "running", "Health": "healthy"},
        {"Service": "starting", "State": "running", "Health": "starting"},
        {"Service": "failed-replica", "State": "running", "Health": "healthy"},
        {"Service": "failed-replica", "State": "exited", "ExitCode": 1},
        {"Service": "stopped-replica", "State": "created"},
        {"Service": "stopped-replica", "State": "running", "Health": "healthy"},
        {"Service": "init-db", "State": "exited", "ExitCode": 0},
    ]
    commands = []

    class Runner:
        def run(self, args, timeout_seconds):
            commands.append(args)
            return {"exit": 0, "output": json.dumps(rows)}

    observed = engine.observe_services(
        Runner(), ("docker", "compose"), tuple(row["Service"] for row in rows),
    )

    assert observed["services"] == {
        "healthy": True, "plain": True, "unhealthy": False,
        "starting": False, "init-db": True,
        "failed-replica": False, "stopped-replica": False,
    }
    assert observed["completed"] == ["init-db"]
    assert ".Health" in commands[0][commands[0].index("--format") + 1]
    checks = engine.post_apply_checks(
        services_running=observed["services"], dispatch_ok=True,
        completed_services=observed["completed"], service_health=observed["health"],
    )["checks"]
    by_name = {check["name"]: check for check in checks}
    assert "unhealthy" in by_name["service:unhealthy"]["detail"]
    assert "starting" in by_name["service:starting"]["detail"]


def test_observe_services_rejects_destructive_or_empty_observation(controller_path):
    import pytest

    engine = load("engine")
    runner = FakeRunner()
    base = engine.compose_base(
        project="moonmind",
        project_dir="/srv/moonmind",
        compose_files=("docker-compose.yaml",),
    )
    with pytest.raises(ValueError):
        engine.observe_services(runner, base, ())


@pytest.mark.parametrize(
    "stdout,stderr",
    [
        (None, b"token=secret-value helper stalled\n"),
        (b"token=secret-value helper stalled\n", None),
        (b"out\n", b"token=secret-value helper stalled\n"),
        (None, None),
    ],
    ids=["stderr-only", "stdout-only", "both-streams", "empty-streams"],
)
def test_subprocess_timeout_preserves_redacted_byte_output(
    controller_path, monkeypatch, stdout, stderr
):
    import subprocess

    engine = load("engine")

    def expire(args, **kwargs):
        assert kwargs["text"] is True
        raise subprocess.TimeoutExpired(args, 30, output=stdout, stderr=stderr)

    monkeypatch.setattr(engine.subprocess, "run", expire)
    with pytest.raises(engine.CommandError) as raised:
        engine.subprocess_runner().run(("docker", "ps"), 30)
    assert raised.value.exit_status == 124
    assert "secret-value" not in raised.value.output
    if stdout or stderr:
        assert "helper stalled" in raised.value.output
    assert len(raised.value.output) <= 4000


@pytest.mark.parametrize("dependency", ["direct", "transitive", "network", "ipc", "pid", "link", "volumes"])
def test_apply_refuses_implicit_controller_recreation(controller_path, dependency):
    import json
    engine = load("engine")
    definitions = {"api": {}, "init-db": {}, "controller": {}}
    if dependency == "direct":
        definitions["api"]["depends_on"] = {"controller": {"condition": "service_started"}}
    elif dependency == "transitive":
        definitions["api"]["depends_on"] = {"init-db": {}}
        definitions["init-db"]["depends_on"] = {"controller": {}}
    elif dependency in ("network", "ipc", "pid"):
        definitions["api"]["network_mode" if dependency == "network" else dependency] = "service:controller"
    elif dependency == "link":
        definitions["api"]["links"] = ["controller:updates"]
    else:
        definitions["api"]["volumes_from"] = ["controller:ro"]

    class Runner(FakeRunner):
        def run(self, args, timeout_seconds):
            result = super().run(args, timeout_seconds)
            if "config" in args:
                return {"exit": 0, "output": json.dumps({"services": definitions})}
            return result

    runner = Runner()
    with pytest.raises(engine.SelfReplacementError):
        engine.apply(runner, project="moonmind-test", project_dir="/repo",
            compose_files=("docker-compose.yaml",), services=("api",),
            images=("image",), own_service="controller")
    assert not any("pull" in args or "up" in args for args, _ in runner.commands)


def test_apply_preserves_application_dependencies_without_replacing_controller(controller_path):
    import json
    engine = load("engine")
    class Runner(FakeRunner):
        def run(self, args, timeout_seconds):
            result = super().run(args, timeout_seconds)
            if args[:2] == ("docker", "ps"):
                return {"exit": 0, "output": ""}
            if "config" in args:
                return {"exit": 0, "output": json.dumps({"services": {
                    "api": {"depends_on": {"init-db": {"condition": "service_completed_successfully"}}},
                    "init-db": {}, "controller": {}}})}
            return result
    runner = Runner()
    engine.apply(runner, project="moonmind-test", project_dir="/repo",
        compose_files=("docker-compose.yaml",), services=("api",),
        images=("image",), own_service="controller")
    up = next(args for args, _ in runner.commands if "up" in args)
    assert "--no-deps" not in up and "--remove-orphans" not in up
    assert up[-1] == "api"


@pytest.mark.parametrize("output", ["", "truncated", "{}", '{"services": []}'])
def test_unobserved_dependencies_never_admit_application_mutation(controller_path, output):
    engine = load("engine")
    class Runner(FakeRunner):
        def run(self, args, timeout_seconds):
            super().run(args, timeout_seconds)
            return {"exit": 0, "output": output}
    runner = Runner()
    with pytest.raises(engine.StageError, match="controller-dependencies"):
        engine.apply(runner, project="moonmind-test", project_dir="/repo",
            compose_files=("docker-compose.yaml",), services=("api",),
            images=("image",), own_service="controller")
    assert not any("pull" in args or "up" in args for args, _ in runner.commands)


def test_retired_service_cleanup_preserves_controller_and_non_targets(controller_path):
    import json
    engine = load("engine")
    def labels(service, **extra):
        return {"com.docker.compose.project": "moonmind", "com.docker.compose.service": service,
                "com.docker.compose.oneoff": "False", "com.docker.compose.config-hash": "hash", **extra}
    containers = {
        "a" * 64: labels("temporal-worker-llm"),
        "b" * 64: labels("controller"),  # rollback configuration predates controller
        "c" * 64: labels("postgres"),  # configured, but not selected for update
        "d" * 64: labels("retired", **{"com.docker.compose.project": "other"}),
        "e" * 64: labels("retired", **{"com.docker.compose.oneoff": "True"}),
        "f" * 64: labels("handoff", **{"moonmind.controller.managed": "true"}),
        "1" * 64: {},
    }
    class Runner(FakeRunner):
        def run(self, args, timeout_seconds):
            super().run(args, timeout_seconds)
            if "ps" in args:
                return {"exit": 0, "output": "\n".join(containers)}
            if "inspect" in args:
                return {"exit": 0, "output": json.dumps(containers[args[-1]])}
            return {"exit": 0, "output": ""}
    runner = Runner()
    engine.remove_retired_services(runner, project="moonmind", configured_services={"api", "postgres"}, own_service="controller")
    removed = [args for args, _ in runner.commands if args[:2] == ("docker", "rm")]
    assert removed == [("docker", "rm", "a" * 64)]
    assert all("--volumes" not in args and "-v" not in args for args, _ in runner.commands)


@pytest.mark.parametrize("failure", ["ps", "inspect", "stop", "rm"])
def test_retired_cleanup_failure_is_explicit(controller_path, failure):
    engine = load("engine")
    class Runner(FakeRunner):
        def run(self, args, timeout_seconds):
            if failure in args:
                return {"exit": 1, "output": "failed"}
            if "ps" in args:
                return {"exit": 0, "output": "a" * 64}
            return {"exit": 0, "output": '{"com.docker.compose.project":"moonmind", "com.docker.compose.service":"retired", "com.docker.compose.oneoff":"False", "com.docker.compose.config-hash":"hash"}'}
    with pytest.raises(engine.ApplyError, match="orphan-cleanup"):
        engine.remove_retired_services(Runner(), project="moonmind", configured_services={"api"}, own_service="controller")


def test_apply_cleans_retired_services_after_staging_before_up(controller_path):
    import json
    engine = load("engine")
    class Runner(FakeRunner):
        def run(self, args, timeout_seconds):
            super().run(args, timeout_seconds)
            if "config" in args:
                return {"exit": 0, "output": json.dumps({"services": {
                    "api": {}, "postgres": {}, "optional": {"profiles": ["optional"]}}})}
            if args[:2] == ("docker", "ps"):
                return {"exit": 0, "output": "\n".join(x * 64 for x in "abc")}
            if "inspect" in args:
                service = {"a": "retired-worker", "b": "postgres", "c": "optional"}[args[-1][0]]
                return {"exit": 0, "output": json.dumps({
                    "com.docker.compose.project": "moonmind", "com.docker.compose.service": service,
                    "com.docker.compose.oneoff": "False", "com.docker.compose.config-hash": "hash"})}
            return {"exit": 0, "output": ""}
    runner = Runner()
    engine.apply(runner, project="moonmind", project_dir="/repo",
        compose_files=("docker-compose.yaml",), services=("api",),
        images=("image",), own_service="controller")
    commands = [args for args, _ in runner.commands]
    config = next(args for args in commands if "config" in args)
    assert config[-5:] == ("--profile", "*", "config", "--format", "json")
    assert all("--profile" not in args for args in commands if "up" in args or "pull" in args)
    pull = next(i for i, args in enumerate(commands) if "pull" in args)
    stop = next(i for i, args in enumerate(commands) if args[:2] == ("docker", "stop"))
    up = next(i for i, args in enumerate(commands) if "up" in args)
    assert pull < stop < up
    assert [args for args in commands if args[:2] == ("docker", "rm")] == [("docker", "rm", "a" * 64)]
