"""Run MoonMind steps on an Omnigent that requires a login, with no API token.

Executed by MoonMind's own environment, not by pytest. ``OMNIGENT_PYTHON`` names
the interpreter that holds the pinned Omnigent's dependencies:

    OMNIGENT_PYTHON=omnigent/.venv/bin/python \\
        python tests/integration/omnigent/machine_client_journey.py

The one-shot provisioning step, the Compose start command, the server, host,
runner and MoonMind's step execution are real. The model is simulated, and the
principal's Omnigent account is created by a test administrator.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import uuid
from contextlib import closing
from pathlib import Path

import yaml
from host_launch_token_journey import PRINCIPAL, REPOSITORY, Journey, report

from moonmind.omnigent import machine_client, machine_client_init
from moonmind.omnigent.bridge_artifacts import LocalOmnigentArtifactGateway
from moonmind.omnigent.execute import run_omnigent_execution
from moonmind.omnigent.machine_client import bearer_token
from moonmind.omnigent.settings import (
    resolved_api_token,
    resolved_expected_host_owner,
    resolved_host_runner_token,
    resolved_server_url,
)
from moonmind.schemas.agent_runtime_models import AgentExecutionRequest, AgentRunResult
from moonmind.workflows.adapters.omnigent_client import OmnigentHttpClient

TOKEN_TTL_S = 20
AGENT = """\
name: machine-client
description: Machine client journey.
executor:
  harness: openai-agents
  model: simulated
prompt: Reply as asked.
"""


class MachineClientJourney(Journey):
    def __init__(self, work: Path) -> None:
        super().__init__(work)
        self.source = REPOSITORY / "omnigent"
        # Not resolved: a virtual environment's interpreter is a link.
        self.python = os.path.abspath(os.environ["OMNIGENT_PYTHON"])
        self.artifacts = work / "artifacts"
        self.handoff = work / "server/moonmind/machine-client.env"
        self.cookie = work / "server/artifacts/accounts-cookie-secret"
        self.issued: set[str] = set()
        self.sensitive: set[str] = {self.admin_password}
        self.diagnostics: list[str] = []

    # -- the stack ---------------------------------------------------------

    def start_server(self, *, principal: str = PRINCIPAL, ttl: int = 3600) -> None:
        """Provision, then start Omnigent with the command Compose gives it."""
        env = self.server_environment(OMNIGENT_MACHINE_TOKEN_TTL=str(ttl))
        self.diagnostics.append(
            machine_client_init.provision(
                {**env, "OMNIGENT_MACHINE_SUB": principal},
                secret_file=machine_client.machine_client_secret_file(),
                handoff_file=self.handoff,
            )
        )
        digest = re.search("SECRET_HASH=([0-9a-f]{64})", self.handoff.read_text())
        assert digest
        self.sensitive |= {
            digest[1],
            self.cookie.read_text().strip(),
            machine_client.machine_client_secret_file().read_text().strip(),
        }
        agent = self.work / "server/machine-client.yaml"
        agent.write_text(AGENT)
        subprocess.run(
            [
                self.python,
                str(REPOSITORY / "tools/register_omnigent_agent.py"),
                str(agent),
            ],
            env=env,
            check=True,
            capture_output=True,
        )
        services = yaml.safe_load((REPOSITORY / "docker-compose.yaml").read_text())
        shell, flag, script = services["services"]["omnigent"]["command"]
        entrypoint = self.source / "deploy/docker/entrypoint.py"
        for shipped, local in (
            (str(machine_client_init.HANDOFF_FILE), str(self.handoff)),
            ("python /app/entrypoint.py", f"{self.python} {entrypoint}"),
        ):
            assert shipped in script
            script = script.replace(shipped, local)
        launch = "import os, sys; os.execv(sys.argv[1], sys.argv[1:])"
        self.start("server", ["-c", launch, shell, flag, script], env)
        self.wait("the server", lambda: self.http.get(self.url + "/health").is_success)

    async def start_machine_host(self, host_id: str) -> None:
        """Start a host with the credential MoonMind's launcher would write."""
        credential = await bearer_token(resolved_host_runner_token())
        self.issued.add(credential)
        env = self.environment(
            self.work / "host",
            OMNIGENT_HOST_ID=host_id,
            OMNIGENT_HOST_NAME="machine-client",
            OMNIGENT_API_TOKEN=credential,
            OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN=credential,
            OPENAI_BASE_URL=self.model_url + "/v1",
            OPENAI_API_KEY="simulated",
        )
        (self.work / "host/workspace").mkdir()
        cli = "from omnigent.cli import cli; cli()"
        self.start(
            "host", ["-c", cli, "host", "--server", self.url, "--non-interactive"], env
        )

    # -- MoonMind ----------------------------------------------------------

    def client(self) -> OmnigentHttpClient:
        return OmnigentHttpClient(
            base_url=resolved_server_url(), api_token=resolved_api_token()
        )

    def remember_tokens(self) -> None:
        self.issued.update(resolved_api_token().recent_values())

    async def run_step(self, host_id: str, *, model_seconds: float = 0) -> tuple:
        marker = f"REPLY-{uuid.uuid4().hex}"
        answer = {"text": marker, "delay": model_seconds}
        self.http.post(
            self.model_url + "/mock/configure",
            json={"key": marker, "match": marker, "responses": [answer]},
        ).raise_for_status()
        result = await run_omnigent_execution(
            AgentExecutionRequest(
                agentKind="external",
                agentId="omnigent",
                correlationId=f"workflow-{marker}",
                idempotencyKey=f"step-{marker}",
                parameters={
                    "omnigent": {
                        "agent": {"agentName": "machine-client"},
                        "session": {
                            "hostType": "external",
                            "hostId": host_id,
                            "workspace": str(self.work / "host/workspace"),
                        },
                        "prompt": {"text": f"Reply with {marker}"},
                    }
                },
            ),
            artifact_gateway=LocalOmnigentArtifactGateway(root=self.artifacts),
        )
        self.remember_tokens()
        self.diagnostics.append(result.model_dump_json())
        return result, marker

    async def complete_step(self, host_id: str, **options: float) -> None:
        result, marker = await self.run_step(host_id, **options)
        assert result.failure_class is None, result.model_dump_json(indent=2)
        assert result.metadata["normalizedStatus"] == "completed", result.metadata
        captured = [
            path.read_text(errors="replace")
            for path in self.artifacts.rglob("*")
            if path.is_file()
        ]
        assert any(
            marker in text and '"assistant"' in text for text in captured
        ), "the reply was not captured"

    async def refused_step(self, host_id: str) -> AgentRunResult:
        # A process that starts now holds no token from before the refusal.
        machine_client.machine_token_source.cache_clear()
        result, _marker = await self.run_step(host_id)
        assert result.failure_class == "integration_error", result
        assert "administrator" in str(result.summary), result.summary
        return result

    def assert_nothing_leaked(self) -> int:
        texts = {
            str(path): path.read_text(errors="replace")
            for path in self.work.rglob("*")
            if path.is_file()
            and (path.suffix == ".log" or path.is_relative_to(self.artifacts))
        }
        texts["results"] = "\n".join(self.diagnostics)
        assert len(self.issued) >= 5 and len(texts) > 5
        for where, text in texts.items():
            for value in self.sensitive | self.issued:
                assert value not in text, f"a credential is in {where}"
        return len(texts)

    # -- the journey -------------------------------------------------------

    async def run_as_machine_client(self) -> None:
        self.start_model()
        self.start_server(ttl=TOKEN_TTL_S)
        self.create_principal_account()
        assert "OMNIGENT_API_TOKEN" not in os.environ
        client, host_id = self.client(), uuid.uuid4().hex
        await self.start_machine_host(host_id)
        first = await bearer_token(resolved_api_token())

        async def host() -> dict:
            hosts = await client.list_hosts()
            return next((h for h in hosts if h["host_id"] == host_id), {})

        deadline = time.monotonic() + 90
        while (await host()).get("status") != "online":
            assert time.monotonic() < deadline, "the host did not come online"
            await asyncio.sleep(0.5)
        assert (await host())["owner"] == resolved_expected_host_owner() == PRINCIPAL
        report("a host registers under the owner MoonMind derives from the principal")

        await self.complete_step(host_id)
        report("a step launches, runs and completes without OMNIGENT_API_TOKEN")

        started = time.monotonic()
        await self.complete_step(host_id, model_seconds=TOKEN_TTL_S * 1.5)
        assert time.monotonic() - started > TOKEN_TTL_S
        assert self.call("GET", "/v1/sessions", first).status_code == 401
        assert len(self.issued) > 1
        report("a step outlasts its first token, which Omnigent now refuses")

        self.stop("host")
        self.stop("server")
        self.start_server()
        machine_client.machine_token_source.cache_clear()
        client = self.client()
        await client.list_hosts()
        self.remember_tokens()
        before = await bearer_token(resolved_api_token())
        await asyncio.sleep(machine_client._REPEAT_SECONDS + 1)
        self.stop("server")
        self.cookie.unlink()
        self.start_server()
        await client.list_hosts()
        self.remember_tokens()
        assert await bearer_token(resolved_api_token()) != before
        report("a token Omnigent stops accepting early is replaced on the 401")

        database = self.work / "server/omnigent.db"
        with closing(sqlite3.connect(database)) as connection, connection:
            changed = connection.execute(
                "UPDATE users SET is_admin = 1 WHERE id = ?", (PRINCIPAL,)
            )
            assert changed.rowcount == 1
        promoted = await self.refused_step(host_id)
        self.stop("server")
        self.start_server()
        configured = await self.refused_step(host_id)
        print(f"  promoted:   {promoted.summary}\n  at startup: {configured.summary}")
        report("an administrator principal is refused with the cause named")

        for name in list(self.processes):
            self.stop(name)
        scanned = self.assert_nothing_leaked()
        report(
            f"no secret, digest or token ({len(self.issued)} issued) is in "
            f"{scanned} logs, artifacts and results"
        )


def main() -> None:
    # Every connection here is local, whatever proxy the machine uses.
    for name in list(os.environ):
        if name.lower().endswith("_proxy") or name.startswith(
            ("OMNIGENT_", "MOONMIND_OMNIGENT_")
        ):
            if name != "OMNIGENT_PYTHON":
                del os.environ[name]
    with tempfile.TemporaryDirectory(prefix="machine-client-") as directory:
        work = Path(directory)
        journey = MachineClientJourney(work)
        os.environ.update(
            OMNIGENT_ENABLED="1",
            OMNIGENT_SERVER_URL=journey.url,
            OMNIGENT_AUTH_ENABLED="1",
            OMNIGENT_MACHINE_SUB=PRINCIPAL,
            # What every .env copied from the template says.
            MOONMIND_OMNIGENT_EXPECTED_HOST_OWNER="local",
        )
        # The secret's path is relative to the service's working directory.
        (work / "moonmind/var/secrets").mkdir(parents=True)
        os.chdir(work / "moonmind")
        logging.basicConfig(filename=work / "moonmind.log", level=logging.DEBUG)
        try:
            asyncio.run(journey.run_as_machine_client())
        except BaseException:
            for log in sorted(work.glob("*.log")):
                print(f"--- {log.name}\n{log.read_text(errors='replace')[-6000:]}")
            raise
        finally:
            for name in list(journey.processes):
                journey.stop(name)
            os.chdir(REPOSITORY)


if __name__ == "__main__":
    main()
