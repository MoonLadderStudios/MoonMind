"""Fail-closed evidence and isolation for the hosted, provider-free recovery row."""

from __future__ import annotations

import asyncio
import copy
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

from moonmind.omnigent.harness_platform.catalog_service import _normalize_harness
from moonmind.omnigent.host_services.docker_backend import DockerCommandBackend
from moonmind.omnigent.host_services.github_credentials import github_projection_script
from moonmind.omnigent.settings import resolved_expected_host_owner
from tools.ci import run_credential_free_host_recovery as driver

SHA = "1" * 40
IMAGE_ID = "sha256:" + "2" * 64
HOST_REF = "127.0.0.1:5000/moonmind-test-host@" + IMAGE_ID
SERVER_DIGEST = "sha256:" + "5" * 64
HARNESS_IDENTITY = {
    "omnigentVersion": "1.2.3",
    "omnigentBuildDigest": "sha256:" + "4" * 64,
    "harnessImplementationRef": _normalize_harness(
        {"id": "opencode-native", "capabilities": {}},
        omnigent_version="1.2.3",
        omnigent_build_digest="sha256:" + "4" * 64,
    ).implementation.implementation_ref(),
}


async def project_with_runtime_backend(root, stamp, action, *, token=None):
    """Execute the image's projection producer across its real redaction boundary."""
    return await DockerCommandBackend().run(
        [
            "sh",
            "-ceu",
            github_projection_script(str(root), action=action),
            "--",
            str(os.getuid()),
            str(os.getgid()),
            "github.com",
            json.dumps(stamp, sort_keys=True),
        ],
        input_bytes=token,
        timeout_seconds=10,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["generic", "profile"])
async def test_exact_projection_stamp_survives_runtime_redaction(tmp_path, lane):
    from tests.integration.omnigent.test_exact_docker_n_way_concurrency import (
        _exact_image_github_projection_owner,
    )

    run_ref = "credential-recovery-" + uuid4().hex[:12]
    stamp = {
        "ownerRef": _exact_image_github_projection_owner(run_ref, lane),
        "revision": 1,
        "reservationId": str(uuid4()),
    }
    token = b"synthetic-projection-value"
    root = tmp_path / lane
    for action in ("reserve", "publish", "inspect"):
        code, output, error = await project_with_runtime_backend(
            root, stamp, action, token=token if action == "publish" else None
        )
        assert code == 0
        assert not error
        assert token.decode() not in output + error
        assert json.loads(output) == stamp
    assert b"    oauth_token: " + token + b"\n" in (root / "hosts.yml").read_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["generic", "profile"])
async def test_credential_shaped_projection_owner_is_still_redacted(tmp_path, lane):
    run_ref = "credential-recovery-" + uuid4().hex[:12]
    stamp = {
        "ownerRef": f"test:{run_ref}:{lane}",
        "revision": 1,
        "reservationId": str(uuid4()),
    }
    code, output, error = await project_with_runtime_backend(tmp_path, stamp, "reserve")
    assert code == 0
    assert not error
    assert json.loads(output) == {
        **stamp,
        "ownerRef": f"test:{run_ref}:[REDACTED]",
    }
    state = json.loads((tmp_path / ".projection-reservation.json").read_text())
    assert state["reservation"] == stamp


def receipt():
    from tests.integration.omnigent.test_exact_docker_n_way_concurrency import (
        _credential_recovery_receipt,
    )

    before = {
        "containerId": "a" * 64,
        "hostImageId": IMAGE_ID,
        "stateVolume": "mm-omnigent-state-fixture",
        "hostId": "fixture-host",
        "sessionId": "fixture-session",
        "bridgeId": "fixture-bridge",
        "runnerId": "old-runner",
        "messageItemIds": [],
    }
    return _credential_recovery_receipt(
        source_commit=SHA,
        image_ref=HOST_REF,
        host_class=SimpleNamespace(
            omnigentVersion=HARNESS_IDENTITY["omnigentVersion"],
            omnigentBuildDigest=HARNESS_IDENTITY["omnigentBuildDigest"],
            declaredHarnessImplementations=[
                SimpleNamespace(
                    implementationRef=HARNESS_IDENTITY["harnessImplementationRef"],
                )
            ],
        ),
        before_facts=before,
        after_facts={**before, "containerId": "b" * 64, "runnerId": "new-runner"},
        workspace_digest="sha256:" + "3" * 64,
    )


def write_evidence(root, row=None, *, skipped=False):
    (root / driver.RECEIPT).write_text(json.dumps(row or receipt()))
    skip = '<skipped message="missing Docker"/>' if skipped else ""
    (root / driver.JUNIT).write_text(
        f'<testsuites><testsuite><testcase name="{driver.TEST_NAME}">{skip}'
        "</testcase></testsuite></testsuites>"
    )


def validate(root):
    return driver.validate_evidence(
        root,
        source_commit=SHA,
        host_image_ref=HOST_REF,
        host_image_id=IMAGE_ID,
        expected_harness_identity=HARNESS_IDENTITY,
    )


def test_real_identity_transition_is_accepted(tmp_path):
    write_evidence(tmp_path)
    validate(tmp_path)


@pytest.mark.parametrize("field", list(HARNESS_IDENTITY))
@pytest.mark.parametrize("value", [None, "", [], "unverified credential metadata"])
def test_receipt_metadata_is_required_and_typed(tmp_path, field, value):
    row = receipt()
    if value is None:
        row.pop(field)
    else:
        row[field] = value
    write_evidence(tmp_path, row)
    with pytest.raises(driver.RecoveryError, match="selected host artifact/harness"):
        validate(tmp_path)


@pytest.mark.parametrize(
    "field,value",
    [
        ("omnigentVersion", "9.8.7"),
        ("omnigentBuildDigest", "sha256:" + "f" * 64),
        (
            "harnessImplementationRef",
            "omnigent-harness-implementation:sha256:" + "f" * 64,
        ),
    ],
)
def test_well_formed_metadata_must_match_expected_artifact(tmp_path, field, value):
    row = receipt()
    row[field] = value
    write_evidence(tmp_path, row)
    with pytest.raises(driver.RecoveryError, match="selected host artifact/harness"):
        validate(tmp_path)


@pytest.mark.parametrize("native_available", [False, True])
def test_expected_harness_identity_is_observed_from_exact_image_offline(
    monkeypatch, tmp_path, native_available
):
    import contextlib
    import importlib.metadata
    import io
    import runpy
    import sys
    from types import ModuleType

    registry = ModuleType("omnigent.harness_plugins")
    registry.valid_harnesses = lambda: (
        {"opencode-native"} if native_available else set()
    )
    registry.harness_capabilities = lambda: {
        "opencode-native": SimpleNamespace(as_dict=dict)
    }
    monkeypatch.setitem(sys.modules, "omnigent.harness_plugins", registry)
    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "1.2.3")
    application_image = "sha256:" + "a" * 64
    probes = []

    def command(args):
        assert args[:6] == [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
        ]
        assert args[7] == (IMAGE_ID if not probes else application_image)
        probes.append(args[7])
        assert not {"--env", "--mount", "--publish", "--privileged"}.intersection(args)
        probe = tmp_path / "artifact-probe.py"
        probe.write_text(args[9])
        monkeypatch.setattr(sys, "argv", [str(probe), *args[10:]])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            runpy.run_path(str(probe), run_name="__main__")
        return SimpleNamespace(stdout=output.getvalue())

    monkeypatch.setattr(driver, "_command", command)
    if not native_available:
        with pytest.raises(driver.RecoveryError, match="native recovery harness"):
            driver.observe_harness_identity(
                IMAGE_ID,
                HARNESS_IDENTITY["omnigentBuildDigest"],
                moonmind_image=application_image,
            )
    else:
        assert (
            driver.observe_harness_identity(
                IMAGE_ID,
                HARNESS_IDENTITY["omnigentBuildDigest"],
                moonmind_image=application_image,
            )
            == HARNESS_IDENTITY
        )
        assert probes == [IMAGE_ID, application_image]


@pytest.mark.parametrize(
    "field,value",
    [
        ("sourceCommit", "f" * 40),
        ("hostImageRef", "other@" + IMAGE_ID),
        ("inputReplayed", True),
        ("runnerReconnected", False),
        ("workspaceDigest", ""),
    ],
)
def test_receipt_cannot_assert_another_candidate_or_weaken_recovery(
    tmp_path, field, value
):
    row = receipt()
    row[field] = value
    write_evidence(tmp_path, row)
    with pytest.raises(driver.RecoveryError):
        validate(tmp_path)


@pytest.mark.parametrize(
    "field,value",
    [
        ("containerId", "a" * 64),
        ("hostImageId", "sha256:" + "f" * 64),
        ("stateVolume", "different"),
        ("hostId", "different"),
        ("sessionId", "different"),
        ("bridgeId", "different"),
        ("runnerId", "old-runner"),
        ("runnerId", ""),
        ("messageItemIds", ["sent-input"]),
    ],
)
def test_receipt_checks_observed_values_not_boolean_claims(tmp_path, field, value):
    row = receipt()
    row["after"][field] = value
    write_evidence(tmp_path, row)
    with pytest.raises(driver.RecoveryError):
        validate(tmp_path)


def test_skipped_row_is_not_passing_evidence(tmp_path):
    write_evidence(tmp_path, skipped=True)
    with pytest.raises(driver.RecoveryError, match="executed"):
        validate(tmp_path)


def test_missing_receipt_is_unavailable(tmp_path):
    with pytest.raises(driver.RecoveryError, match="unavailable"):
        validate(tmp_path)


def test_invocation_clears_old_receipt_and_cannot_pass_without_new_evidence(
    tmp_path, monkeypatch
):
    write_evidence(tmp_path)

    def skip_test(command, **kwargs):
        assert not (tmp_path / driver.RECEIPT).exists()
        assert not (tmp_path / driver.JUNIT).exists()
        return type("Result", (), {"returncode": 0})()

    monkeypatch.setattr(driver.subprocess, "run", skip_test)
    with pytest.raises(driver.RecoveryError, match="unavailable"):
        driver.run_test(
            ["docker", "run"],
            tmp_path,
            source_commit=SHA,
            host_image_ref=HOST_REF,
            host_image_id=IMAGE_ID,
            expected_harness_identity=HARNESS_IDENTITY,
        )


def test_compose_reuses_canonical_owners_with_test_only_network_and_credentials():
    root = Path(__file__).resolve().parents[3]
    source = yaml.safe_load((root / "docker-compose.yaml").read_text())
    document = driver.compose_document(
        source, root, "test-server@" + IMAGE_ID, moonmind_image=IMAGE_ID
    )
    assert set(document["services"]) == {
        "postgres",
        "omnigent-db-init",
        "omnigent-agent-init",
        "omnigent-machine-client-init",
        "omnigent",
        "sandbox-egress-proxy",
        "temporal",
    }
    assert document["networks"] == {"test": {"internal": True}}
    for name, service in document["services"].items():
        if name != "sandbox-egress-proxy":
            assert service["networks"] == ["test"]
        assert "env_file" not in service
        assert "container_name" not in service
        assert service["restart"] == "no"
    proxy = document["services"]["sandbox-egress-proxy"]
    canonical_proxy = source["services"]["sandbox-egress-proxy"]
    assert proxy["image"] == IMAGE_ID
    assert proxy["entrypoint"] == canonical_proxy["entrypoint"]
    assert proxy["healthcheck"] == canonical_proxy["healthcheck"]
    assert proxy["networks"] == {"test": {"aliases": ["omnigent-egress-proxy"]}}
    assert proxy["volumes"] == []
    assert proxy["ports"] == []
    assert proxy["environment"] == {"MOONMIND_PACKAGE_REGISTRY_EGRESS_ENABLED": "false"}
    init = document["services"]["omnigent-db-init"]
    assert init["command"] == source["services"]["omnigent-db-init"]["command"]
    agent = document["services"]["omnigent-agent-init"]
    assert agent["command"] == source["services"]["omnigent-agent-init"]["command"]
    server = document["services"]["omnigent"]
    assert server["image"] == agent["image"] == "test-server@" + IMAGE_ID
    assert server["ports"] == []
    assert server["environment"]["OMNIGENT_AUTH_PROVIDER"] == "header"
    assert server["environment"]["OMNIGENT_AUTH_HEADER"] == "Authorization"
    assert server["environment"]["OMNIGENT_AUTH_HEADER_STRIP_PREFIX"] == (
        "Bearer moonmind-test-"
    )
    temporal = document["services"]["temporal"]
    assert temporal["image"] == source["services"]["temporal"]["image"]
    assert temporal["ports"] == []
    assert temporal["depends_on"] == {"postgres": {"condition": "service_healthy"}}
    assert temporal["environment"]["POSTGRES_SEEDS"] == "postgres"
    assert temporal["environment"]["POSTGRES_PWD"] == (
        document["services"]["postgres"]["environment"]["POSTGRES_PASSWORD"]
    )
    assert driver.DATABASE_URL.endswith(
        "@postgres:5432/"
        + document["services"]["postgres"]["environment"]["POSTGRES_DB"]
    )


def test_login_stack_provisions_the_machine_identity_and_hands_over_no_token(tmp_path):
    root = Path(__file__).resolve().parents[3]
    source = yaml.safe_load((root / "docker-compose.yaml").read_text())
    document = driver.compose_document(
        source,
        root,
        "test-server@" + IMAGE_ID,
        moonmind_image=IMAGE_ID,
        admin_password="test-admin",
    )
    init = document["services"]["omnigent-machine-client-init"]
    server = document["services"]["omnigent"]
    for name in ("omnigent-machine-client-init", "omnigent"):
        service, canonical = document["services"][name], source["services"][name]
        assert service["command"] == canonical["command"]
        assert service.get("depends_on") == canonical.get("depends_on")
        assert "network_mode" not in service
    assert init["user"] == "0:0"
    assert init["environment"]["OMNIGENT_MACHINE_SUB"] == driver.MACHINE_PRINCIPAL
    assert not [name for name in server["environment"] if "MACHINE" in name]
    assert not [name for name in server["environment"] if "HEADER" in name]
    assert not [v for v in server["volumes"] if driver.SECRETS_VOLUME in v]
    assert {v.split(":")[0] for v in init["volumes"]} <= set(document["volumes"])

    command = driver.journey_command(
        image=IMAGE_ID,
        network="moonmind-test-fixture_test",
        name="moonmind-test-fixture-driver",
        work=tmp_path,
        dependencies=tmp_path / "deps",
        source_commit=SHA,
        host_image_ref=HOST_REF,
        server_image_digest=SERVER_DIGEST,
        token=None,
        project="moonmind-test-fixture",
    )
    assert not [arg for arg in command if "_TOKEN=" in arg]
    assert (
        "type=volume,src=moonmind-test-fixture_moonmind-secrets,dst=/app/var/secrets"
    ) in command
    environment = dict(
        command[index + 1].split("=", 1)
        for index, arg in enumerate(command)
        if arg == "--env"
    )
    # The journey must run on this stack, not skip for want of a token.
    from moonmind.omnigent.concurrency_qualification import (
        unsatisfied_exact_docker_environment,
    )

    assert unsatisfied_exact_docker_environment(environment) == ()
    assert resolved_expected_host_owner(env=environment) == driver.MACHINE_PRINCIPAL


def test_compose_render_does_not_modify_canonical_document():
    root = Path(__file__).resolve().parents[3]
    source = yaml.safe_load((root / "docker-compose.yaml").read_text())
    original = copy.deepcopy(source)
    driver.compose_document(
        source, root, "test-server@" + IMAGE_ID, moonmind_image=IMAGE_ID
    )
    assert source == original


@pytest.mark.parametrize("transport", ["http", "websocket"])
def test_fixture_identity_matches_pinned_upstream_auth_and_strict_registration(
    tmp_path, monkeypatch, transport
):
    import importlib.util
    import sys

    import httpx
    from starlette.requests import HTTPConnection

    from moonmind.omnigent.harness_platform.failures import HarnessPlatformError
    from moonmind.omnigent.host_services.registration import (
        OmnigentHostRegistrationService,
    )
    from moonmind.workflows.adapters.omnigent_client import OmnigentHttpClient

    root = Path(__file__).resolve().parents[3]
    # CI and local qualification initialize this exact repository gitlink.
    # Execute the real extraction owner, including its environment trimming;
    # a hand-written facsimile missed this whitespace mismatch.
    source = root / "omnigent/omnigent/server/auth.py"
    assert source.is_file(), "initialize the pinned Omnigent test fixture"
    spec = importlib.util.spec_from_file_location("recovery_upstream_auth", source)
    auth = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, auth)
    spec.loader.exec_module(auth)
    document = driver.compose_document(
        yaml.safe_load((root / "docker-compose.yaml").read_text()),
        root,
        "test-server@" + IMAGE_ID,
        moonmind_image=IMAGE_ID,
    )
    for name, value in document["services"]["omnigent"]["environment"].items():
        monkeypatch.setenv(name, value)
    provider = auth.UnifiedAuthProvider(source="header", local_single_user=False)
    owner = "1234567890abcdef1234567890abcdef"
    token = "moonmind-test-" + owner

    def authenticated_owner(header, header_name=b"authorization"):
        headers = [] if header is None else [(header_name, header.encode())]
        # This fixture verifies real header extraction; account-database
        # authority is exercised by the upstream server's separate auth tests.
        return provider._check_header(
            HTTPConnection({"type": transport, "headers": headers})
        )

    assert authenticated_owner("Bearer " + token) == owner
    command = driver.test_command(
        image=IMAGE_ID,
        network="moonmind-test-fixture_test",
        name="moonmind-test-fixture-driver",
        work=tmp_path,
        dependencies=tmp_path / "deps",
        source_commit=SHA,
        host_image_ref=HOST_REF,
        server_image_digest=SERVER_DIGEST,
        token=token,
        project="moonmind-test-fixture",
    )
    assert f"MOONMIND_OMNIGENT_EXPECTED_HOST_OWNER={owner}" in command
    registration = OmnigentHostRegistrationService(client=None, expected_owner=owner)
    client = OmnigentHttpClient(base_url="http://test-omnigent", api_token=token)

    def verify(observed_owner):
        return registration._verify_targeted_host(
            client._parse_json_response(
                httpx.Response(
                    200,
                    json={
                        "host_id": "fixture-host",
                        "name": "fixture-host",
                        "owner": observed_owner,
                        "status": "online",
                        "configured_harnesses": {"opencode-native": True},
                    },
                )
            ),
            expected_host_id="fixture-host",
            correlation_name="fixture-host",
            harness_id="opencode-native",
            credentialless=True,
        )

    assert verify(authenticated_owner("Bearer " + token))["harnessReady"]
    assert authenticated_owner(None) is None
    assert authenticated_owner("Bearer " + token, b"x-untrusted-identity") is None
    for wrong in (
        None,
        "Bearer moonmind-test-foreign-owner",
        "Bearer foreign-namespace",
    ):
        with pytest.raises(HarnessPlatformError, match="owner mismatch"):
            verify(authenticated_owner(wrong))


def test_candidate_command_does_not_overlay_application_source(tmp_path):
    command = driver.test_command(
        image=IMAGE_ID,
        network="moonmind-test-fixture_test",
        name="moonmind-test-fixture-driver",
        work=tmp_path,
        dependencies=tmp_path / "deps",
        source_commit=SHA,
        host_image_ref=HOST_REF,
        server_image_digest=SERVER_DIGEST,
        token="ephemeral-fixture",
        project="moonmind-test-fixture",
    )
    assert (
        f"MOONMIND_CREDENTIAL_RECOVERY_SERVER_IMAGE_DIGEST={SERVER_DIGEST}" in command
    )
    assert f"MOONMIND_CREDENTIAL_RECOVERY_SERVER_IMAGE_DIGEST={IMAGE_ID}" not in command
    assert command[command.index("--entrypoint") + 1] == "python"
    assert IMAGE_ID in command
    assert not any("dst=/app" in arg for arg in command)
    assert not any(
        "OPENAI_API_KEY" in arg or "ANTHROPIC_API_KEY" in arg for arg in command
    )
    assert "--confcutdir=/test-driver" in command
    assert any(arg.endswith("::" + driver.TEST_NAME) for arg in command)


def test_host_recovery_owner_step_cannot_be_skipped_or_swallowed():
    # AGENTS.md: required checks are never weakened to hide defects. The job
    # reports success when its owning step is skipped or allowed to fail.
    root = Path(__file__).resolve().parents[3]
    workflow = yaml.safe_load(
        (root / ".github/workflows/pytest-unit-tests.yml").read_text()
    )
    owning = [
        step
        for step in workflow["jobs"]["omnigent-host-recovery"]["steps"]
        if "tools/ci/run_credential_free_host_recovery.py" in step.get("run", "")
    ]
    assert len(owning) == 1
    assert "continue-on-error" not in owning[0]
    assert "if" not in owning[0]


@pytest.mark.parametrize("location", ["root", "before", "after"])
def test_raw_inspect_or_unknown_fields_are_not_accepted(tmp_path, location):
    row = receipt()
    target = row if location == "root" else row[location]
    target["Config"] = {"Env": ["TOKEN=must-not-be-published"]}
    write_evidence(tmp_path, row)
    with pytest.raises(driver.RecoveryError, match="unrecognized"):
        validate(tmp_path)


@pytest.mark.parametrize(
    "path",
    [
        "tools/ci/run_credential_free_host_recovery.py",
        "tests/unit/tools/test_run_credential_free_host_recovery.py",
        "tests/integration/omnigent/test_exact_docker_n_way_concurrency.py",
        "tests/integration/reliability/test_interrupted_step_replacement_journey.py",
        "moonmind/omnigent/bridge_store.py",
        "moonmind/omnigent/workspace_publication.py",
        "moonmind/omnigent/host_services/launcher.py",
        "moonmind/omnigent/machine_client.py",
        "moonmind/omnigent/machine_client_init.py",
        "tests/integration/omnigent/machine_client_journey.py",
        "tools/register_omnigent_agent.py",
        "services/omnigent/agents/opencode-native-ui/config.yaml",
    ],
)
def test_recovery_boundary_changes_select_the_real_artifact_owner(path):
    from tools.select_test_suites import is_exact_artifact_owned

    assert is_exact_artifact_owned(path)


def test_readiness_uses_exact_candidate_inside_the_private_test_network():
    command = driver.readiness_command(
        image=IMAGE_ID,
        network="moonmind-test-fixture_test",
        token="ephemeral-fixture",
    )
    assert command[command.index("--network") + 1] == "moonmind-test-fixture_test"
    assert command[command.index("--entrypoint") + 1] == "python"
    assert IMAGE_ID in command
    assert "--read-only" in command
    assert not {"--publish", "-p", "--mount", "--privileged"}.intersection(command)
    assert "OMNIGENT_API_TOKEN=ephemeral-fixture" in command
    assert command[-1] == driver.READINESS_SCRIPT


@pytest.mark.parametrize("ready", [False, True, "invalid_json", "wrong_shape"])
def test_actual_readiness_script_checks_authenticated_internal_http(
    monkeypatch, tmp_path, ready
):
    import runpy
    import time
    import urllib.error
    import urllib.request
    from types import SimpleNamespace

    requests = []
    clock = [0.0]
    monkeypatch.setenv("OMNIGENT_API_TOKEN", "ephemeral-fixture")
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + 90)
    )

    class Response:
        status = 200

        def read(self, limit):
            assert limit == 1024 * 1024
            if ready == "invalid_json":
                return b"<html>proxy status page</html>"
            if ready == "wrong_shape":
                return b'{"status": "ok"}'
            return b'{"data": []}'

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def open_request(request, *, timeout):
        requests.append(request)
        assert timeout == 2
        assert request.full_url == "http://omnigent:8000/v1/agents"
        assert request.host == "omnigent-egress-proxy:3129"
        assert request.selector == "http://omnigent:8000/v1/agents"
        assert request.get_header("Authorization") == "Bearer ephemeral-fixture"
        if ready and len(requests) > 1:
            return Response()
        raise urllib.error.URLError("still starting")

    def opener(proxy_handler):
        assert proxy_handler.proxies == {}
        return SimpleNamespace(open=open_request)

    monkeypatch.setattr(urllib.request, "build_opener", opener)
    script = tmp_path / "readiness.py"
    script.write_text(driver.READINESS_SCRIPT)
    if ready is True:
        runpy.run_path(str(script))
        assert len(requests) == 2
    else:
        with pytest.raises(SystemExit, match="internal service did not become ready"):
            runpy.run_path(str(script))
        assert len(requests) == 2


def test_readiness_sends_authenticated_absolute_request_through_proxy(
    tmp_path, monkeypatch
):
    import http.client
    import http.server
    import runpy
    import socket
    import threading

    observed = []

    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            observed.append((self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"data": []}')

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def connect(connection):
        assert connection.host == "omnigent-egress-proxy"
        assert connection.port == 3129
        connection.sock = socket.create_connection(server.server_address, timeout=2)

    monkeypatch.setattr(http.client.HTTPConnection, "connect", connect)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("http_proxy", "http://unused.invalid:1")
    monkeypatch.setenv("OMNIGENT_API_TOKEN", "ephemeral-fixture")
    script = tmp_path / "readiness.py"
    script.write_text(driver.READINESS_SCRIPT)
    try:
        runpy.run_path(str(script))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert observed == [("http://omnigent:8000/v1/agents", "Bearer ephemeral-fixture")]


@pytest.mark.parametrize("proxy_image_matches", [False, True])
def test_main_checks_exact_server_then_probes_before_recovery(
    tmp_path, monkeypatch, proxy_image_matches
):
    from types import SimpleNamespace

    pin = "f" * 40
    server_ref = "127.0.0.1:5000/moonmind-test-server@" + SERVER_DIGEST
    observed = []

    def image(ref):
        return {
            "Id": IMAGE_ID,
            "RepoDigests": [ref],
            "Config": {
                "Labels": {
                    "org.opencontainers.image.revision": (
                        SHA if ref == IMAGE_ID else pin
                    ),
                    "moonmind.source.revision": SHA,
                    "moonmind.omnigent.build_digest": HARNESS_IDENTITY[
                        "omnigentBuildDigest"
                    ],
                }
            },
        }

    def command(args, **_kwargs):
        output = ""
        if args[0] == "git":
            output = (
                pin if "HEAD:omnigent" in args or args[2].endswith("/omnigent") else SHA
            )
        elif args[:2] == ["docker", "compose"]:
            assert "port" not in args
            if "ps" in args:
                output = (
                    "proxy-container"
                    if args[-1] == "sandbox-egress-proxy"
                    else "server-container"
                )
            if "up" in args:
                assert args[-3:] == ["omnigent", "sandbox-egress-proxy", "temporal"]
        elif args[:2] == ["docker", "inspect"]:
            container = args[-1]
            assert container in {"server-container", "proxy-container"}
            observed.append(
                "proxy-image" if container == "proxy-container" else "server-image"
            )
            image_id = (
                "sha256:" + "f" * 64
                if container == "proxy-container" and not proxy_image_matches
                else IMAGE_ID
            )
            output = json.dumps([{"Id": container, "Image": image_id}])
        elif args[-1] == driver.READINESS_SCRIPT:
            assert observed == ["server-image", "proxy-image"]
            assert IMAGE_ID in args
            assert args[args.index("--network") + 1].startswith(
                "moonmind-test-recovery-"
            )
            observed.append("readiness")
        elif args[-1] == driver.MACHINE_PRINCIPAL:
            assert observed[-1] == "seed-reader"
            assert driver.PRINCIPAL_ACCOUNT_SCRIPT in args
            observed.append("principal-account")
        elif args[-1] == driver.TEMPORAL_READINESS_SCRIPT:
            assert observed[-1] in {"readiness", "principal-account"}
            assert args[args.index("--network") + 1].startswith(
                "moonmind-test-recovery-"
            )
            observed.append("temporal")
        elif args[:6] == ["docker", "run", "--rm", "--network", "none", "--entrypoint"]:
            assert args[7] == IMAGE_ID
            assert args[args.index("--network") + 1] == "none"
            output = (
                json.dumps(HARNESS_IDENTITY)
                if "from moonmind." in args[9]
                else json.dumps(
                    {
                        "version": "1.2.3",
                        "harness": {"id": "opencode-native", "capabilities": {}},
                    }
                )
            )
        return SimpleNamespace(stdout=output, stderr="", returncode=0)

    def run_test(args, _root, **_identity):
        assert (
            f"MOONMIND_CREDENTIAL_RECOVERY_SERVER_IMAGE_DIGEST={SERVER_DIGEST}" in args
        )
        assert (
            f"MOONMIND_CREDENTIAL_RECOVERY_SERVER_IMAGE_DIGEST={IMAGE_ID}" not in args
        )
        assert observed == ["server-image", "proxy-image", "readiness", "temporal"]
        assert IMAGE_ID in args
        assert args[args.index("--network") + 1].startswith("moonmind-test-recovery-")
        assert _identity["expected_harness_identity"] == HARNESS_IDENTITY
        observed.append("recovery")
        return receipt()

    def run_journey(args, root, **identity):
        assert (
            f"MOONMIND_CREDENTIAL_RECOVERY_SERVER_IMAGE_DIGEST={SERVER_DIGEST}" in args
        )
        login = observed[-2:] == ["principal-account", "temporal"]
        assert login or observed[-1] == "recovery"
        assert login != any(arg.startswith("OMNIGENT_API_TOKEN=") for arg in args)
        assert any(arg.endswith("::" + driver.JOURNEY_TEST_NAME) for arg in args)
        assert (root / "driver" / driver.JOURNEY_TEST_FILE).is_file()
        assert identity == {
            "source_commit": SHA,
            "host_image_ref": HOST_REF,
            "host_image_id": IMAGE_ID,
        }
        observed.append("login-journey" if login else "journey")
        return journey_receipt()

    monkeypatch.setattr(driver.shutil, "which", lambda _name: "/test/docker")
    monkeypatch.setattr(driver, "_image", image)
    monkeypatch.setattr(driver, "_command", command)
    monkeypatch.setattr(driver, "run_test", run_test)
    monkeypatch.setattr(driver, "run_journey", run_journey)
    def run_seed_reader(args, root):
        assert observed[-1] == "journey"
        assert "CANDIDATE_IMAGE=" + HOST_REF in args
        assert (root / "driver" / driver.SEED_READER_TEST_FILE).is_file()
        assert (root / "driver/tools/ci/write_backend_matrix_summary.py").is_file()
        assert (root / "driver/poetry.lock").is_file()
        for name in (driver.SEED_READER_RECEIPT, driver.SEED_READER_ENVIRONMENT):
            (root / name).write_text('{"validated": true}')
        observed.append("seed-reader")
        return {"status": "passed"}
    monkeypatch.setattr(driver, "run_seed_reader", run_seed_reader)
    monkeypatch.setattr(driver, "validate_seed_receipt", lambda *_args: {"validated": True})
    monkeypatch.setattr(driver, "_cleanup", lambda *_args: None)
    assert driver.main(
        [
            "--moonmind-image",
            IMAGE_ID,
            "--server-image",
            server_ref,
            "--host-image",
            HOST_REF,
            "--pr-head",
            SHA,
            "--base-commit",
            SHA,
            "--dependencies",
            str(tmp_path / "deps"),
            "--output-dir",
            str(tmp_path / "evidence"),
        ]
    ) == (0 if proxy_image_matches else 1)
    assert observed == ["server-image", "proxy-image"] + (
        [
            "readiness", "temporal", "recovery", "journey", "seed-reader",
            "principal-account", "temporal", "login-journey",
        ]
        if proxy_image_matches
        else []
    )
    if proxy_image_matches:
        evidence = tmp_path / "evidence"
        report = json.loads((evidence / "credential-recovery-result.json").read_text())
        assert report["status"] == "passed"
        for name in (driver.SEED_READER_RECEIPT, driver.SEED_READER_ENVIRONMENT):
            assert json.loads((evidence / name).read_text()) == {"validated": True}
        assert report["interruptedStep"] == journey_receipt()
        assert report["machineIdentityStep"] == journey_receipt()
        assert json.loads((evidence / driver.JOURNEY_RECEIPT).read_text()) == (
            journey_receipt()
        )
    if not proxy_image_matches:
        report = json.loads(
            (tmp_path / "evidence/credential-recovery-result.json").read_text()
        )
        assert report["status"] == "unavailable"
        assert "running proxy differs from the built artifact" in report["detail"]


def test_failed_recovery_row_reports_the_pytest_failure(tmp_path, monkeypatch):
    def failing_test(command, **kwargs):
        (tmp_path / driver.JUNIT).write_text(
            f'<testsuites><testsuite><testcase name="{driver.TEST_NAME}">'
            '<failure message="AssertionError: runner did not reconnect">'
            "test_exact_docker_n_way_concurrency.py:1031: AssertionError"
            "</failure></testcase></testsuite></testsuites>"
        )
        return type("Result", (), {"returncode": 1})()

    monkeypatch.setattr(driver.subprocess, "run", failing_test)
    with pytest.raises(driver.RecoveryError) as raised:
        driver.run_test(
            ["docker", "run"],
            tmp_path,
            source_commit=SHA,
            host_image_ref=HOST_REF,
            host_image_id=IMAGE_ID,
            expected_harness_identity=HARNESS_IDENTITY,
        )
    assert "exit 1" in str(raised.value)
    assert "runner did not reconnect" in str(raised.value)
    assert "concurrency.py:1031" in str(raised.value)


def test_actions_failure_output_names_neither_the_test_owner_nor_the_admin(
    tmp_path, monkeypatch, capsys
):
    from types import SimpleNamespace

    admin_password = "f" * 32
    token = "moonmind-test-" + admin_password

    def command(args, **_kwargs):
        if args[:2] == ["docker", "info"]:
            raise driver.RecoveryError(f"daemon refused {token}\n100% unavailable")
        logs = f"{token} signed in\nadmin uses {admin_password}\n"
        return SimpleNamespace(
            stdout=logs if "logs" in args else "", stderr="", returncode=0
        )

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(driver.shutil, "which", lambda _name: "/test/docker")
    monkeypatch.setattr(driver.uuid, "uuid4", lambda: SimpleNamespace(hex="f" * 32))
    monkeypatch.setattr(driver, "_command", command)
    monkeypatch.setattr(driver, "_cleanup", lambda *_args: None)
    assert (
        driver.main(
            [
                "--moonmind-image",
                IMAGE_ID,
                "--server-image",
                HOST_REF,
                "--host-image",
                HOST_REF,
                "--pr-head",
                SHA,
                "--base-commit",
                SHA,
                "--dependencies",
                str(tmp_path / "deps"),
                "--output-dir",
                str(tmp_path / "evidence"),
            ]
        )
        == 1
    )
    lines = capsys.readouterr().out.splitlines()
    # Actions hides the token everywhere else once it reads this command.
    lines.remove(f"::add-mask::{token}")
    assert not [line for line in lines if admin_password in line]
    assert "[test-owner] signed in" in lines
    assert "admin uses [test-admin]" in lines
    assert [line for line in lines if line.startswith("::error")] == [
        "::error title=Credential-free recovery setup failed::"
        "daemon refused [test-owner]%0A100%25 unavailable"
    ]


def journey_receipt():
    from tests.integration.reliability.test_interrupted_step_replacement_journey import (
        COMPLETED_AFTER_UPDATE,
        SAVED_BEFORE_UPDATE,
        _exact_journey_receipt,
    )

    def launch(step, ordinal, name):
        return {
            "container": f"mm-omnigent-host-{name}",
            "hostId": f"fixture-host-{name}",
            "step": step,
            "ordinal": ordinal,
            "imageId": IMAGE_ID,
        }

    launches = [
        launch("prepare", 1, "prepare"),
        launch("analyze", 1, "analyze"),
        launch("implement", 1, "lost"),
        launch("implement", 2, "successor"),
    ]
    return _exact_journey_receipt(
        source_commit=SHA,
        image_ref=HOST_REF,
        journey={
            "workflowId": "interrupted-step-fixture",
            "rows": [
                {"logicalStepId": step, "status": "completed"}
                for step in driver.JOURNEY_STEPS
            ],
            "launches": launches,
            "deliveries": [
                (item["step"], item["ordinal"], item["container"], "started", f"s-{i}")
                for i, item in enumerate(launches)
            ]
            + [("implement", 1, launches[2]["container"], "observed", "s-2")],
            "restoredBytes": SAVED_BEFORE_UPDATE,
            "completedBytes": SAVED_BEFORE_UPDATE + COMPLETED_AFTER_UPDATE,
        },
        lost_snapshot={
            "runnerOnline": False,
            "hostOnline": False,
            "hostResumable": False,
        },
    )


def write_journey_evidence(root, row=None, *, skipped=False):
    (root / driver.JOURNEY_RECEIPT).write_text(json.dumps(row or journey_receipt()))
    skip = '<skipped message="missing Docker"/>' if skipped else ""
    (root / driver.JOURNEY_JUNIT).write_text(
        f'<testsuites><testsuite><testcase name="{driver.JOURNEY_TEST_NAME}">{skip}'
        "</testcase></testsuite></testsuites>"
    )


def validate_journey(root):
    return driver.validate_journey_evidence(
        root, source_commit=SHA, host_image_ref=HOST_REF, host_image_id=IMAGE_ID
    )


def test_interrupted_step_successor_on_a_new_exact_host_is_accepted(tmp_path):
    write_journey_evidence(tmp_path)
    row = validate_journey(tmp_path)
    assert row["predecessor"]["executionOrdinal"] == 1
    assert row["successor"]["executionOrdinal"] == 2


def test_skipped_interrupted_step_journey_is_not_passing_evidence(tmp_path):
    write_journey_evidence(tmp_path, skipped=True)
    with pytest.raises(driver.RecoveryError, match="executed"):
        validate_journey(tmp_path)


def test_missing_interrupted_step_receipt_is_unavailable(tmp_path):
    with pytest.raises(driver.RecoveryError, match="unavailable"):
        validate_journey(tmp_path)


@pytest.mark.parametrize("field", ["containerName", "hostId", "sessionId"])
def test_successor_must_run_on_a_new_host_and_session(tmp_path, field):
    row = journey_receipt()
    row["successor"][field] = row["predecessor"][field]
    write_journey_evidence(tmp_path, row)
    with pytest.raises(driver.RecoveryError, match=f"new {field}"):
        validate_journey(tmp_path)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda row: row.update(sourceCommit="2" * 40), "stale"),
        (lambda row: row.update(hostImageRef="other@" + IMAGE_ID), "host ref"),
        (
            lambda row: row["successor"].update(hostImageId="sha256:" + "9" * 64),
            "host image",
        ),
        (
            lambda row: row.update(restoredWorkspaceDigest="sha256:" + "8" * 64),
            "restore",
        ),
        (
            lambda row: row.update(
                completedWorkspaceDigest=row["savedWorkspaceDigest"]
            ),
            "complete the step",
        ),
        (lambda row: row["steps"][1].update(status="failed"), "every step"),
        (lambda row: row["steps"].pop(0), "every step"),
        (lambda row: row["hostLoss"].update(hostResumable=None), "host loss"),
        (lambda row: row["successor"].update(executionOrdinal=1), "attempt"),
        (lambda row: row.update(logicalStepId="analyze"), "interrupted step"),
    ],
)
def test_journey_receipt_checks_observed_successor_facts(tmp_path, mutate, message):
    row = journey_receipt()
    mutate(row)
    write_journey_evidence(tmp_path, row)
    with pytest.raises(driver.RecoveryError, match=message):
        validate_journey(tmp_path)


@pytest.mark.parametrize("location", ["root", "predecessor", "successor"])
def test_journey_receipt_rejects_unknown_fields(tmp_path, location):
    row = journey_receipt()
    target = row if location == "root" else row[location]
    target["Config"] = {"Env": ["TOKEN=must-not-be-published"]}
    write_journey_evidence(tmp_path, row)
    with pytest.raises(driver.RecoveryError, match="unrecognized"):
        validate_journey(tmp_path)


def test_failed_journey_reports_its_own_pytest_failure(tmp_path, monkeypatch):
    write_journey_evidence(tmp_path)

    def failing_journey(command, **kwargs):
        assert not (tmp_path / driver.JOURNEY_RECEIPT).exists()
        assert kwargs["timeout"] > 600
        (tmp_path / driver.JOURNEY_JUNIT).write_text(
            f'<testsuites><testsuite><testcase name="{driver.JOURNEY_TEST_NAME}">'
            '<failure message="AssertionError: successor never restored"/>'
            "</testcase></testsuite></testsuites>"
        )
        return type("Result", (), {"returncode": 1})()

    monkeypatch.setattr(driver.subprocess, "run", failing_journey)
    with pytest.raises(driver.RecoveryError) as raised:
        driver.run_journey(
            ["docker", "run"],
            tmp_path,
            source_commit=SHA,
            host_image_ref=HOST_REF,
            host_image_id=IMAGE_ID,
        )
    assert "interrupted-step journey failed (exit 1)" in str(raised.value)
    assert "successor never restored" in str(raised.value)


def test_journey_runs_repository_journey_inside_the_candidate(tmp_path):
    command = driver.journey_command(
        image=IMAGE_ID,
        network="moonmind-test-fixture_test",
        name="moonmind-test-fixture-driver",
        work=tmp_path,
        dependencies=tmp_path / "deps",
        source_commit=SHA,
        host_image_ref=HOST_REF,
        server_image_digest=SERVER_DIGEST,
        token="moonmind-test-" + "e" * 32,
        project="moonmind-test-fixture",
    )
    assert (
        f"MOONMIND_CREDENTIAL_RECOVERY_SERVER_IMAGE_DIGEST={SERVER_DIGEST}" in command
    )
    assert f"MOONMIND_CREDENTIAL_RECOVERY_SERVER_IMAGE_DIGEST={IMAGE_ID}" not in command
    assert command[command.index("--entrypoint") + 1] == "python"
    assert IMAGE_ID in command
    assert not any("dst=/app" in arg for arg in command)
    assert "PYTHONPATH=/app:/test-driver" in command
    assert f"MOONMIND_TEST_TEMPORAL_ADDRESS={driver.TEMPORAL_ADDRESS}" in command
    assert f"MOONMIND_TEST_POSTGRES_URL={driver.DATABASE_URL}" in command
    assert "MOONMIND_OMNIGENT_CONCURRENCY_HOST_IMAGE=" + HOST_REF in command
    assert "--noconftest" in command
    assert "-s" in command, "recovery progress must remain visible before pytest exits"
    assert (
        f"/test-driver/{driver.JOURNEY_TEST_FILE}::{driver.JOURNEY_TEST_NAME}"
        in command
    )
    assert f"--junitxml={tmp_path / driver.JOURNEY_JUNIT}" in command


def test_temporal_readiness_runs_in_the_private_test_network():
    command = driver.temporal_readiness_command(
        image=IMAGE_ID, network="moonmind-test-fixture_test"
    )
    assert command[command.index("--network") + 1] == "moonmind-test-fixture_test"
    assert IMAGE_ID in command
    assert "--read-only" in command
    assert not {"--publish", "-p", "--mount", "--privileged"}.intersection(command)
    assert command[-1] == driver.TEMPORAL_READINESS_SCRIPT
    assert driver.TEMPORAL_ADDRESS in driver.TEMPORAL_READINESS_SCRIPT


@pytest.fixture
def temporal_readiness_probe(monkeypatch, tmp_path):
    """Run the embedded probe with real cancellation and a fast test clock."""
    import runpy

    script = tmp_path / "temporal_readiness.py"
    script.write_text(driver.TEMPORAL_READINESS_SCRIPT)
    with monkeypatch.context() as patch:
        patch.setattr(asyncio, "run", lambda coroutine: coroutine.close())
        ready = runpy.run_path(str(script))["ready"]
    namespace = ready.__globals__
    observed = SimpleNamespace(now=0.0, timeouts=[], sleeps=[])

    @asynccontextmanager
    async def timeout(seconds):
        observed.timeouts.append((observed.now, seconds))
        try:
            async with asyncio.timeout(0.001):
                yield
        except TimeoutError:
            observed.now += seconds
            raise

    async def sleep(seconds):
        observed.sleeps.append(seconds)
        observed.now += seconds
        await asyncio.sleep(0)

    namespace["time"] = SimpleNamespace(monotonic=lambda: observed.now)
    namespace["asyncio"] = SimpleNamespace(timeout=timeout, sleep=sleep)
    return namespace, observed


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["connect", "describe_namespace"])
@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("failure", ["hang", "error"])
async def test_temporal_readiness_bounds_sdk_calls_and_retains_namespace_proof(
    temporal_readiness_probe, capsys, stage, recover, failure
):
    namespace, observed = temporal_readiness_probe
    attempts = []
    cancelled = []
    rpc_timeouts = []
    described = []

    async def fail_if_requested(current_stage):
        if current_stage != stage or (recover and len(attempts) > 1):
            return
        if failure == "error":
            raise RuntimeError("namespace unavailable")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(current_stage)
            raise

    async def describe_namespace(request, *, timeout=None):
        assert request.namespace == "default"
        rpc_timeouts.append((observed.now, timeout))
        await fail_if_requested("describe_namespace")
        described.append(request.namespace)

    async def connect(address):
        assert address == driver.TEMPORAL_ADDRESS
        attempts.append(address)
        await fail_if_requested("connect")
        return SimpleNamespace(
            workflow_service=SimpleNamespace(describe_namespace=describe_namespace)
        )

    namespace["Client"] = SimpleNamespace(connect=connect)
    # This watchdog fails the old unbounded probe instead of hanging the suite.
    async with asyncio.timeout(2):
        if recover:
            await namespace["ready"]()
            assert len(attempts) == 2
            assert described == ["default"]
            assert observed.sleeps == [2]
        else:
            with pytest.raises(
                SystemExit, match="did not serve the default namespace"
            ) as raised:
                await namespace["ready"]()
            assert stage in str(raised.value)
            assert not described
            assert observed.now == 200
            assert len(attempts) > 1

    assert len(observed.timeouts) == len(attempts)
    assert all(
        0 < seconds <= min(10, 200 - start) for start, seconds in observed.timeouts
    )
    assert all(
        timeout is not None and 0 < timeout.total_seconds() <= min(10, 200 - start)
        for start, timeout in rpc_timeouts
    )
    diagnostics = capsys.readouterr().err
    assert stage in diagnostics
    if failure == "hang":
        assert cancelled == [stage] * (len(attempts) - int(recover))
        assert "TimeoutError" in diagnostics
        if not recover:
            assert observed.timeouts[-1][1] < 10
    else:
        assert "RuntimeError: namespace unavailable" in diagnostics


@pytest.mark.asyncio
async def test_stock_catalog_admission_uses_distinct_server_and_host_identity(
    tmp_path, monkeypatch
):
    """Local helper check; the existing exact-image row owns real-server proof."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from api_service.db.models import Base
    from moonmind.omnigent.harness_platform import planner
    from tests.integration.omnigent.test_exact_docker_n_way_concurrency import (
        _admit_stock_native_catalog,
        _host_class,
    )

    admitted_harnesses = []
    compile_plan = planner.compile_execution_plan

    def record_admission(**kwargs):
        plan = compile_plan(**kwargs)
        admitted_harnesses.append(plan.payload.harnessId)
        return plan

    monkeypatch.setattr(planner, "compile_execution_plan", record_admission)

    class Inventory:
        async def get_version(self):
            return "0.10.0"

        async def list_harnesses(self):
            return [
                {
                    "id": "codex",
                    "label": "Codex",
                    "capabilities": {
                        "integration_mode": "cli-subprocess",
                        "auth": "omnigent-credential",
                    },
                }
            ]

        async def list_agents(self):
            return [
                {"id": name + "-id", "name": name + "-ui", "harness": name}
                for name in ("codex-native", "claude-native", "opencode-native")
            ]

        async def list_hosts(self):
            return []

    monkeypatch.setenv(
        "MOONMIND_CREDENTIAL_RECOVERY_SERVER_IMAGE_DIGEST", SERVER_DIGEST
    )
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/catalog.db")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        host_class = _host_class(HOST_REF)
        assert SERVER_DIGEST != host_class.omnigentBuildDigest
        agents = await _admit_stock_native_catalog(
            Inventory(),
            async_sessionmaker(engine, expire_on_commit=False),
            host_class,
            monkeypatch,
        )
        assert set(agents) == {
            "codex-native-ui",
            "claude-native-ui",
            "opencode-native-ui",
        }
        # Discovery may list other agents; this inspected image is OpenCode-only.
        assert admitted_harnesses == ["opencode-native"]
    finally:
        await engine.dispose()


@pytest.mark.parametrize(
    "status,last_task_error",
    [
        ("failed", None),
        ("failed", {"code": "runner_failed_to_start", "message": "runner failed"}),
        ("running", None),
        ("waiting", None),
        ("idle", {"code": "executor_error", "message": "task failed"}),
    ],
)
def test_credential_free_session_rejects_unhealthy_snapshot_before_receipt(
    status, last_task_error
):
    from tests.integration.omnigent.test_exact_docker_n_way_concurrency import (
        _assert_credential_free_session_healthy,
    )

    snapshot = {
        "status": status,
        "last_task_error": last_task_error,
        "pending_inputs": [],
        "items": [],
    }
    with pytest.raises(AssertionError):
        _assert_credential_free_session_healthy(snapshot)


def test_credential_free_session_accepts_idle_snapshot_without_task_error():
    from tests.integration.omnigent.test_exact_docker_n_way_concurrency import (
        _assert_credential_free_session_healthy,
    )

    _assert_credential_free_session_healthy(
        {"status": "idle", "last_task_error": None, "pending_inputs": [], "items": []}
    )


def test_seed_reader_uses_qualified_host_and_candidate_production_imports(tmp_path):
    command = driver.seed_reader_command(
        image=IMAGE_ID, network='moonmind-test-fixture_test',
        name='moonmind-test-fixture-driver', work=tmp_path,
        dependencies=tmp_path/'deps', source_commit=SHA,
        host_image_ref=HOST_REF, server_image_digest=SERVER_DIGEST,
        token='moonmind-test-' + 'e'*32, project='moonmind-test-fixture')
    assert "MOONMIND_CI_SUITE=omnigent-exact-artifact" in command
    assert "tools.ci.write_backend_matrix_summary" in command
    assert "record_environment" in command[command.index("-c") + 1]
    assert 'CANDIDATE_IMAGE=' + HOST_REF in command
    assert 'PYTHONPATH=/app:/test-driver' in command
    assert not any('dst=/app' in arg for arg in command)
    assert f'/test-driver/{driver.SEED_READER_TEST_FILE}::{driver.SEED_READER_TEST_NAME}' in command
    assert f'--junitxml={tmp_path / driver.SEED_READER_JUNIT}' in command


@pytest.mark.parametrize('outcome', ['passed', 'skipped', 'empty', 'failed'])
def test_seed_reader_requires_current_exact_passing_test(tmp_path, monkeypatch, outcome):
    def run(*args, **kwargs):
        cases = '' if outcome == 'empty' else (
            f'<testcase name="{driver.SEED_READER_TEST_NAME}">' +
            ('<skipped/>' if outcome == 'skipped' else '<failure/>' if outcome == 'failed' else '') + '</testcase>')
        (tmp_path / driver.SEED_READER_JUNIT).write_text('<testsuites><testsuite>' + cases + '</testsuite></testsuites>')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(driver.subprocess, 'run', run)
    if outcome == 'passed':
        assert driver.run_seed_reader(['driver'], tmp_path) == {'status': 'passed'}
    else:
        with pytest.raises(driver.RecoveryError):
            driver.run_seed_reader(['driver'], tmp_path)


@pytest.mark.parametrize("damage", [None, "owner", "collection", "missing"])
def test_seed_receipt_requires_exact_owner_and_collection(tmp_path, monkeypatch, damage):
    expected = f"{driver.SEED_READER_TEST_FILE}::{driver.SEED_READER_TEST_NAME}"
    def validate(path, **identity):
        assert path == tmp_path / driver.SEED_READER_RECEIPT
        assert identity == dict(revision=SHA, run_id="123", attempt="2")
        if damage == "missing":
            raise ValueError("missing receipt")
        return {"suite": "unit-fast" if damage == "owner" else "omnigent-exact-artifact",
                "expectedNodeIds": [] if damage == "collection" else [expected],
                "cases": [{"outcome": "passed"}]}
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setattr(driver, "validate_receipt", validate)
    if damage:
        with pytest.raises((driver.RecoveryError, ValueError)):
            driver.validate_seed_receipt(tmp_path, SHA)
    else:
        assert driver.validate_seed_receipt(tmp_path, SHA)["expectedNodeIds"] == [expected]

@pytest.mark.parametrize("skip", [False, True])
def test_seed_bootstrap_records_actual_pytest_environment_and_outcome(tmp_path, monkeypatch, skip):
    """Exercise the runner's real bootstrap/plugin, not synthesized JUnit evidence."""
    import shutil
    import subprocess
    import sys

    repository = Path(driver.__file__).resolve().parents[2]
    copied = tmp_path / "driver"
    for relative in ("tools/__init__.py", "tools/ci/write_backend_matrix_summary.py",
                     "pyproject.toml", "poetry.lock"):
        destination = copied / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repository / relative, destination)
    test_file = copied / "tests/test_receipt_witness.py"
    test_file.parent.mkdir()
    test_file.write_text("import pytest\ndef test_witness():\n    " +
                         ("pytest.skip('must not qualify')" if skip else "assert True") + "\n")
    receipt = tmp_path / driver.SEED_READER_RECEIPT
    environment = {
        **os.environ, "PYTHONPATH": str(copied), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "MOONMIND_CI_RECEIPT": str(receipt), "MOONMIND_CI_SUITE": "omnigent-exact-artifact",
        "MOONMIND_CI_REVISION": SHA, "MOONMIND_CI_ENVIRONMENT": "receipt-protocol-test",
        "MOONMIND_CI_EXPECTED_PYTHON": f"{sys.version_info.major}.{sys.version_info.minor}",
        "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2",
    }
    result = subprocess.run(
        [sys.executable, "-c", driver.VERIFIED_BOOTSTRAP,
         "-p", "tools.ci.write_backend_matrix_summary", "-c", "/dev/null",
         "--rootdir=" + str(copied), "--noconftest", str(test_file), "-q"],
        cwd=copied, env=environment, text=True, capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setattr(driver, "SEED_READER_TEST_FILE", "tests/test_receipt_witness.py")
    monkeypatch.setattr(driver, "SEED_READER_TEST_NAME", "test_witness")
    if skip:
        with pytest.raises(driver.RecoveryError, match="without skips"):
            driver.validate_seed_receipt(tmp_path, SHA)
    else:
        actual = driver.validate_seed_receipt(tmp_path, SHA)
        assert actual["cases"][0]["phases"]["teardown"]["outcome"] == "passed"
        assert (tmp_path / driver.SEED_READER_ENVIRONMENT).is_file()
