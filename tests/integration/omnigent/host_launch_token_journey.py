"""Run a turn on an Omnigent host that holds only its own launch token.

Executed by an environment holding the pinned Omnigent's dependencies, not by
pytest:

    omnigent/.venv/bin/python tests/integration/omnigent/host_launch_token_journey.py

The pinned Omnigent cannot yet issue a launch token for a host MoonMind starts,
so the journey runs a temporary copy of it with the reference patch in
``fixtures/omnigent-host-registration.patch``. Delete the patch once the pinned
source has the endpoint; the journey then runs that source unchanged.

The server, host, runner and turn are real. Only the model is simulated.
"""

from __future__ import annotations

import io
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from contextlib import suppress
from pathlib import Path

import httpx
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

REPOSITORY = Path(__file__).resolve().parents[3]
PATCH = Path(__file__).parent / "fixtures/omnigent-host-registration.patch"
PRINCIPAL = "moonmind-service"
# The shortest lifetime the endpoint allows, so the first expiry really passes.
TOKEN_TTL_S = 60
HOST_TOKEN_HEADER = "X-Omnigent-Host-Token"
UNSUPPORTED_PIN = "ed93f7d4f6649f1c9f38ced8b193a37e126e2815"
ORIGIN = {"Origin": "omnigent://internal"}


def report(check: str) -> None:
    print(f"PASS {check}", flush=True)


def prepare_source(target: Path) -> bool:
    """Copy the pinned source, and report whether the patch was needed."""
    shutil.copytree(
        REPOSITORY / "omnigent",
        target,
        ignore=shutil.ignore_patterns(".git", ".venv", "node_modules"),
        symlinks=True,
    )
    applied = subprocess.run(
        ["git", "apply", str(PATCH)],
        cwd=target,
        # Inside another checkout, git would skip every file and still succeed.
        env={**os.environ, "GIT_CEILING_DIRECTORIES": str(target.parent)},
        capture_output=True,
        text=True,
    )
    if applied.returncode:
        print(f"Reference patch not applied:\n{applied.stderr}", flush=True)
    return applied.returncode == 0


def reachable_address() -> str:
    """A non-loopback address: Omnigent treats loopback runners as local."""
    address = socket.gethostbyname(socket.gethostname())
    if address.startswith("127."):
        # Some machines map their own name to loopback; ask the routing table.
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            address = probe.getsockname()[0]
    return address


def free_port(address: str) -> int:
    with socket.socket() as listener:
        listener.bind((address, 0))
        return listener.getsockname()[1]


class Journey:
    def __init__(self, work: Path) -> None:
        self.work = work
        self.source = work / "omnigent"
        self.python = sys.executable
        self.address = reachable_address()
        self.url = f"http://{self.address}:{free_port(self.address)}"
        self.model_url = f"http://127.0.0.1:{free_port('127.0.0.1')}"
        self.machine_secret = secrets.token_urlsafe(24)
        self.admin_password = secrets.token_urlsafe(16)
        self.cookie_key = secrets.token_hex(32)
        self.processes: dict[str, subprocess.Popen[bytes]] = {}
        self.http = httpx.Client(timeout=30, headers=ORIGIN)

    # -- processes ---------------------------------------------------------

    def environment(self, home: Path, **values: str) -> dict[str, str]:
        home.mkdir(parents=True, exist_ok=True)
        paths = (
            self.source,
            *(self.source / "sdks" / n for n in ("python-client", "ui")),
        )
        return {
            "PATH": os.environ["PATH"],
            "LANG": "C.UTF-8",
            "HOME": str(home),
            "PYTHONPATH": os.pathsep.join(map(str, paths)),
            **values,
        }

    def start(self, name: str, command: list[str], env: dict[str, str]) -> None:
        with (self.work / f"{name}.log").open("ab") as log:
            self.processes[name] = subprocess.Popen(
                [self.python, *command],
                cwd=env["HOME"],
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
            )

    def stop(self, name: str) -> None:
        process = self.processes.pop(name)
        process.terminate()
        try:
            process.wait(20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def wait(self, what: str, condition, timeout: float = 90):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for name, process in self.processes.items():
                assert process.poll() is None, f"{name} exited while waiting for {what}"
            with suppress(httpx.TransportError):
                if result := condition():
                    return result
            time.sleep(0.5)
        raise AssertionError(f"timed out waiting for {what}")

    def start_model(self) -> None:
        script = self.source / "tests/server/integration/mock_llm_server.py"
        port = self.model_url.rsplit(":", 1)[1]
        self.start("model", [str(script), port], self.environment(self.work / "model"))
        self.wait(
            "the model", lambda: self.http.get(self.model_url + "/stats").is_success
        )

    def server_environment(self, **identity: str) -> dict[str, str]:
        home = self.work / "server"
        (home / "artifacts").mkdir(parents=True, exist_ok=True)
        return self.environment(
            home,
            DATABASE_URL=f"sqlite:///{home}/omnigent.db",
            ARTIFACT_DIR=str(home / "artifacts"),
            HOST=self.address,
            PORT=self.url.rsplit(":", 1)[1],
            OMNIGENT_AUTH_ENABLED="1",
            OMNIGENT_ADMIN_CREDENTIALS_PATH=str(home / "admin"),
            OMNIGENT_ACCOUNTS_BASE_URL=self.url,
            OMNIGENT_ACCOUNTS_AUTO_OPEN="0",
            OMNIGENT_ACCOUNTS_INIT_ADMIN_USERNAME="admin",
            OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD=self.admin_password,
            **identity,
        )

    def start_server(self) -> None:
        from omnigent.server.device_grant_store import hash_secret

        env = self.server_environment(
            OMNIGENT_ACCOUNTS_COOKIE_SECRET=self.cookie_key,
            OMNIGENT_MACHINE_CLIENT_ID="moonmind",
            OMNIGENT_MACHINE_CLIENT_SECRET_HASH=hash_secret(
                self.machine_secret, bytes.fromhex(self.cookie_key)
            ),
            OMNIGENT_MACHINE_SUB=PRINCIPAL,
            OMNIGENT_HOST_TOKEN_TTL_S=str(TOKEN_TTL_S),
        )
        self.start("server", [str(self.source / "deploy/docker/entrypoint.py")], env)
        self.wait("the server", lambda: self.http.get(self.url + "/health").is_success)

    def start_host(self, registration: dict) -> None:
        """Start the host the way MoonMind's launcher does, with one credential."""
        env = self.environment(
            self.work / "host",
            OMNIGENT_HOST_ID=registration["host_id"],
            OMNIGENT_HOST_NAME=registration["name"],
            OMNIGENT_HOST_TOKEN=registration["token"],
            OPENAI_BASE_URL=self.model_url + "/v1",
            OPENAI_API_KEY="simulated",
        )
        (self.work / "host/workspace").mkdir()
        cli = "from omnigent.cli import cli; cli()"
        self.start(
            "host", ["-c", cli, "host", "--server", self.url, "--non-interactive"], env
        )

    # -- requests ----------------------------------------------------------

    def call(self, method: str, path: str, token: str | None = None, **kwargs):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        headers.update(kwargs.pop("headers", {}))
        # Login sets a cookie that Omnigent reads before any bearer.
        self.http.cookies.clear()
        return self.http.request(method, self.url + path, headers=headers, **kwargs)

    def sign_in(self) -> str:
        login = {"username": "admin", "password": self.admin_password}
        return (
            self.call("POST", "/auth/login", json=login)
            .raise_for_status()
            .json()["token"]
        )

    def create_principal_account(self) -> None:
        """Omnigent starts a runner only for a session whose owner has an account."""
        invite = self.call("POST", "/auth/invite", self.sign_in(), json={})
        account = {
            "invite": invite.raise_for_status().json()["token"],
            "username": PRINCIPAL,
            "password": secrets.token_urlsafe(16),
        }
        self.call("POST", "/auth/register", json=account).raise_for_status()

    def machine_token(self) -> str:
        grant = {
            "grant_type": "client_credentials",
            "client_id": "moonmind",
            "client_secret": self.machine_secret,
        }
        response = self.call("POST", "/oauth/token", data=grant)
        return response.raise_for_status().json()["access_token"]

    def connection_status(self, host_id: str, token: str) -> int:
        """Open a host tunnel and return its HTTP status: 101 is accepted."""
        url = f"{self.url.replace('http', 'ws', 1)}/v1/hosts/{host_id}/tunnel"
        headers = {**ORIGIN, HOST_TOKEN_HEADER: token}
        try:
            with connect(url, additional_headers=headers):
                return 101
        except InvalidStatus as refused:
            return refused.response.status_code

    def host_online(self, machine: str, host_id: str) -> bool:
        host = (
            self.call("GET", f"/v1/hosts/{host_id}", machine).raise_for_status().json()
        )
        return host["status"] == "online"

    def create_session(self, machine: str, host_id: str) -> str:
        spec = (
            b"name: launch-token\ndescription: Launch token journey.\nexecutor:\n"
            b"  harness: openai-agents\n  model: simulated\nprompt: Reply as asked.\n"
        )
        bundle = io.BytesIO()
        with tarfile.open(fileobj=bundle, mode="w:gz") as archive:
            entry = tarfile.TarInfo("./launch-token.yaml")
            entry.size = len(spec)
            archive.addfile(entry, io.BytesIO(spec))
        workspace = str(self.work / "host/workspace")
        created = self.call(
            "POST",
            "/v1/sessions",
            machine,
            data={"metadata": json.dumps({"host_id": host_id, "workspace": workspace})},
            files={"bundle": ("agent.tar.gz", bundle.getvalue(), "application/gzip")},
        )
        assert created.is_success, created.text
        return created.json()["session_id"]

    def run_turn(self, machine: str, session_id: str) -> None:
        marker = f"REPLY-{uuid.uuid4().hex}"
        answer = {"key": marker, "match": marker, "responses": [{"text": marker}]}
        self.http.post(
            self.model_url + "/mock/configure", json=answer
        ).raise_for_status()
        content = [{"type": "input_text", "text": f"Reply with {marker}"}]
        message = {"type": "message", "data": {"role": "user", "content": content}}
        sent = self.call(
            "POST", f"/v1/sessions/{session_id}/events", machine, json=message
        )
        assert sent.is_success, sent.text

        def answered() -> bool:
            session = self.call("GET", f"/v1/sessions/{session_id}", machine).json()
            assert session["status"] != "failed", session.get("last_task_error")
            return session["status"] == "idle" and any(
                marker in text and '"assistant"' in text
                for text in map(json.dumps, session["items"])
            )

        self.wait("the assistant's reply", answered, timeout=120)

    def host_process_environments(self) -> dict[int, str]:
        """Environments of the host and everything it started."""
        children: dict[int, list[int]] = {}
        for status in Path("/proc").glob("[0-9]*/stat"):
            with suppress(OSError):
                parent = int(status.read_text().rsplit(")", 1)[1].split()[1])
                children.setdefault(parent, []).append(int(status.parent.name))
        pending, found = [self.processes["host"].pid], {}
        while pending:
            pid = pending.pop()
            with suppress(OSError):
                found[pid] = Path(f"/proc/{pid}/environ").read_text(errors="replace")
            pending.extend(children.get(pid, []))
        return found

    # -- the journey -------------------------------------------------------

    def confirm_unpatched_pin_refuses_registration(self) -> None:
        """Prove the real pin lacks issuance with a valid machine principal."""
        self.start_server()
        self.create_principal_account()
        machine = self.machine_token()
        assert self.call("GET", "/v1/hosts", machine).status_code == 200
        response = self.call(
            "POST", "/v1/hosts", machine,
            json={"name": "external-probe", "host_id": uuid.uuid4().hex},
        )
        assert response.status_code in (404, 405), response.status_code
        report("unpatched pin refuses external host token issuance")

    def run(self, patched: bool) -> None:
        self.start_model()
        self.start_server()
        self.create_principal_account()
        machine = self.machine_token()

        registration = {"name": "step-a", "host_id": uuid.uuid4().hex}
        registered = self.call("POST", "/v1/hosts", machine, json=registration)
        if not patched and registered.status_code in (404, 405):
            # Moving the pin must not wait for the reference patch to be redone.
            print(
                "::warning::Unverified: the pinned Omnigent has no host registration "
                "endpoint and the reference patch no longer applies to it.",
                flush=True,
            )
            return
        assert registered.status_code == 201, registered.text
        host = registered.json()
        other = self.call("POST", "/v1/hosts", machine, json={"name": "step-b"}).json()
        token, first_expiry = host["token"], host["expires_at"]
        assert host["host_id"] == registration["host_id"]
        assert 0 < first_expiry - time.time() <= TOKEN_TTL_S
        report("a machine token registers a host under a chosen id")

        assert self.connection_status(other["host_id"], other["token"]) == 101
        assert self.connection_status(other["host_id"], token) == 403
        for path in ("/v1/sessions", "/v1/hosts", "/v1/me", "/auth/me", "/auth/users"):
            for headers in (
                {HOST_TOKEN_HEADER: token},
                {"Authorization": f"Bearer {token}"},
            ):
                refused = self.call("GET", path, headers=headers)
                assert refused.status_code in (401, 403), (path, refused.status_code)
        assert self.call("GET", "/v1/sessions", machine).status_code == 200
        assert self.call("GET", "/auth/me", self.sign_in()).status_code == 200
        report("the launch token is refused for another host, sessions and accounts")

        self.start_host(host)
        self.wait("the host", lambda: self.host_online(machine, host["host_id"]))
        session_id = self.create_session(machine, host["host_id"])
        self.run_turn(machine, session_id)
        report("the host runs a turn with only its launch token")

        environments = self.host_process_environments()
        assert len(environments) > 1, "the host started no runner"
        assert token in environments[self.processes["host"].pid]
        for value in (
            machine,
            self.machine_secret,
            self.admin_password,
            self.cookie_key,
        ):
            assert not any(value in text for text in environments.values())
            for path in (self.work / "host").rglob("*"):
                if path.is_file():
                    assert value.encode() not in path.read_bytes(), path
        report(f"no backend credential is in the host's {len(environments)} processes")

        time.sleep(max(0.0, first_expiry + 2 - time.time()))
        assert self.connection_status(other["host_id"], other["token"]) == 403
        self.run_turn(machine, session_id)
        report("a turn runs after the first expiry; an unused token has expired")

        self.stop("server")
        self.start_server()
        self.wait(
            "the host to return", lambda: self.host_online(machine, host["host_id"])
        )
        self.run_turn(machine, session_id)
        report("the host reconnects with the same token after the first expiry")

        token_path = f"/v1/hosts/{host['host_id']}/token"
        assert self.call("DELETE", token_path, machine).status_code == 204
        self.stop("host")
        assert self.connection_status(host["host_id"], token) == 403
        report("a revoked token cannot reconnect")


def main() -> None:
    # Every connection here is local, whatever proxy the machine uses.
    for name in [name for name in os.environ if name.lower().endswith("_proxy")]:
        del os.environ[name]
    pin = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=REPOSITORY / "omnigent", text=True
    ).strip()
    if pin == UNSUPPORTED_PIN:
        # Exercise the actual unsupported pin before preparing a patched copy.
        # No patch is applied to the checkout and no deployment is contacted.
        with tempfile.TemporaryDirectory(prefix="unpatched-host-token-") as directory:
            work = Path(directory)
            journey = Journey(work)
            journey.source = REPOSITORY / "omnigent"
            try:
                journey.confirm_unpatched_pin_refuses_registration()
            finally:
                for name in list(journey.processes):
                    journey.stop(name)
    with tempfile.TemporaryDirectory(prefix="host-launch-token-") as directory:
        work = Path(directory)
        patched = prepare_source(work / "omnigent")
        sys.path[:0] = [
            str(work / "omnigent" / part)
            for part in ("", "sdks/python-client", "sdks/ui")
        ]
        journey = Journey(work)
        try:
            journey.run(patched)
        except BaseException:
            for log in sorted(work.glob("*.log")):
                print(f"--- {log.name}\n{log.read_text(errors='replace')[-6000:]}")
            raise
        finally:
            for name in list(journey.processes):
                journey.stop(name)


if __name__ == "__main__":
    main()
