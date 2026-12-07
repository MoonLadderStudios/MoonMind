"""Enabling the advertised temporal-tools profile never stalls an update.

The controller updates every service Compose renders and counts a target as
ready only while it runs or after it exits 0. A one-shot that a profile adds
is an operator tool the update cannot give input to, so it can exit non-zero
by default; the update would then wait out the readiness deadline, report the
service as failed and skip convergence. The profile may add only services
that stay up.
"""

import shutil
from pathlib import Path

import yaml
from conftest import load

ROOT = Path(__file__).resolve().parents[4]
STAYS_UP = {"always", "unless-stopped"}


def _option_values(command, option):
    return [command[i + 1] for i, arg in enumerate(command) if arg == option]


class _Compose:
    """Answers ``config --services`` from the files and env files it is given.

    Applies Compose's profile rule: a service without profiles always renders;
    one with profiles renders when COMPOSE_PROFILES names one of them.
    """

    def __init__(self):
        self.services = {}

    def run(self, args, timeout_seconds):
        assert tuple(args[-2:]) == ("config", "--services")
        env = {}
        for path in _option_values(args, "--env-file"):
            for line in Path(path).read_text().splitlines():
                key, _, value = line.partition("=")
                env[key.strip()] = value.strip().strip("'\"")
        active = {
            name.strip()
            for name in env.get("COMPOSE_PROFILES", "").split(",")
            if name.strip()
        }
        for path in _option_values(args, "-f"):
            self.services.update(yaml.safe_load(Path(path).read_text())["services"])
        rendered = [
            name
            for name, service in self.services.items()
            if not service.get("profiles") or active & set(service["profiles"])
        ]
        stdout = "\n".join(rendered) + "\n"
        return {"exit": 0, "stdout": stdout, "output": stdout}


def _update_target(server, repo, profiles):
    (repo / ".env").write_text(f"COMPOSE_PROFILES={profiles}\n")
    compose = _Compose()
    target = server.default_target("moonmind", repo=str(repo), runner=compose)
    return target["services"], compose.services


def test_temporal_tools_adds_only_services_that_stay_up(
    controller_path, tmp_path, monkeypatch
):
    monkeypatch.delenv("COMPOSE_PROFILES", raising=False)
    server = load("server")
    repo = tmp_path / "MoonMind"
    repo.mkdir()
    shutil.copy(ROOT / "docker-compose.yaml", repo / "docker-compose.yaml")

    default_services, _ = _update_target(server, repo, "")
    services, definitions = _update_target(server, repo, "temporal-tools")

    added = [name for name in services if name not in default_services]
    assert "temporal-admin-tools" in added
    one_shots = {
        name: definitions[name].get("restart", "no")
        for name in added
        if definitions[name].get("restart", "no") not in STAYS_UP
    }
    assert one_shots == {}, (
        "temporal-tools adds update targets that can exit instead of staying "
        f"up (restart policy by service): {one_shots}"
    )
