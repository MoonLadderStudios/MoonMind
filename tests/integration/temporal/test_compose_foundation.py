import inspect
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml
from temporalio.testing import WorkflowEnvironment

from api_service.docker import cache_temporal_test_server

REPO_ROOT = Path(__file__).resolve().parents[3]

pytestmark = [pytest.mark.integration, pytest.mark.integration_ci]


class UniqueKeySafeLoader(yaml.SafeLoader):
    """PyYAML loader that rejects duplicate mapping keys."""


def _construct_mapping_with_unique_keys(loader, node, deep=False):
    seen_keys = set()
    for key_node, _value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen_keys:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key ({key!r})",
                key_node.start_mark,
            )
        seen_keys.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


UniqueKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping_with_unique_keys,
)


def _load_compose() -> dict:
    compose_path = REPO_ROOT / "docker-compose.yaml"
    return yaml.load(
        compose_path.read_text(encoding="utf-8"),
        Loader=UniqueKeySafeLoader,
    )


def test_docker_proxy_preserves_policy_and_socket_boundary():
    compose = _load_compose()
    proxy = compose["services"]["docker-proxy"]
    assert proxy["image"] == compose["services"]["api"]["image"]
    assert proxy["user"] == "0:0"
    assert proxy["entrypoint"] == ["python", "/app/docker/docker-proxy/start.py"]
    assert proxy["volumes"] == ["/var/run/docker.sock:/var/run/docker.sock:ro"]
    assert not proxy.get("ports")
    assert proxy["networks"] == ["docker-proxy-network"]
    assert compose["networks"]["docker-proxy-network"]["internal"] is True
    assert all(
        proxy["environment"][name] == 1
        for name in (
            "CONTAINERS",
            "IMAGES",
            "EXEC",
            "BUILD",
            "SESSION",
            "NETWORKS",
            "VOLUMES",
            "POST",
        )
    )


def _require_docker_compose() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI is not available")

    compose_version = subprocess.run(
        ["docker", "compose", "version"],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if compose_version.returncode != 0:
        pytest.skip("docker compose plugin is not available")

def _render_omnigent_compose_env(extra_env: dict[str, str]) -> dict[str, str]:
    _require_docker_compose()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
    }
    for name in ("DOCKER_CONFIG", "DOCKER_CONTEXT", "DOCKER_HOST"):
        if name in os.environ:
            env[name] = os.environ[name]
    env.update(extra_env)

    result = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            "/dev/null",
            "-f",
            "docker-compose.yaml",
            "config",
            "--format",
            "json",
        ],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    config = json.loads(result.stdout)
    return {
        str(key): str(value)
        for key, value in config["services"]["omnigent"]["environment"].items()
    }

def _env_map(environment: object) -> dict[str, str]:
    if isinstance(environment, dict):
        return {str(k): str(v) for k, v in environment.items()}
    if not isinstance(environment, list):
        return {}
    mapped: dict[str, str] = {}
    for item in environment:
        text = str(item)
        if "=" not in text:
            continue
        key, value = text.split("=", 1)
        mapped[key] = value
    return mapped

def _network_names(service_config: dict) -> set[str]:
    networks = service_config.get("networks", {})
    if isinstance(networks, list):
        return {str(network) for network in networks}
    if isinstance(networks, dict):
        return {str(network) for network in networks}
    return set()

def _network_aliases(service_config: dict, network_name: str) -> set[str]:
    networks = service_config.get("networks", {})
    if not isinstance(networks, dict):
        return set()
    network_config = networks.get(network_name)
    if not isinstance(network_config, dict):
        return set()
    return {str(alias) for alias in network_config.get("aliases", [])}


def _label_map(service_config: dict) -> dict[str, str]:
    labels = service_config.get("labels", {})
    if isinstance(labels, dict):
        return {str(key): str(value) for key, value in labels.items()}
    if isinstance(labels, list):
        return {
            key: value
            for key, value in (
                str(label).split("=", 1) for label in labels if "=" in str(label)
            )
        }
    return {}


def test_reloadable_runtime_services_record_checked_out_source_revision():
    services = _load_compose()["services"]
    runtime_services = {
        "api",
        *(
            service
            for service in services
            if service.startswith("temporal-worker-")
            and service != "temporal-worker-deployment-control"
        ),
    }

    for service in runtime_services:
        assert _label_map(services[service])["moonmind.runtime_source_revision"] == (
            "${MOONMIND_RUNTIME_SOURCE_REVISION:-untracked}"
        )


def test_temporal_compose_topology_and_private_exposure():
    compose = _load_compose()
    services = compose["services"]

    assert compose["networks"]["control-plane-network"] == {
        "name": "${MOONMIND_CONTROL_PLANE_NETWORK:-moonmind_control-plane-network}"
    }

    # temporal-db is now a network alias on the postgres service, not its own service.
    assert "postgres" in services
    postgres_aliases = []
    for _net_name, net_cfg in (services["postgres"].get("networks", {}) or {}).items():
        if isinstance(net_cfg, dict):
            postgres_aliases.extend(net_cfg.get("aliases", []))
    assert "temporal-db" in postgres_aliases

    assert "temporal" in services
    assert "temporal-namespace-init" in services

    temporal_service = services["temporal"]
    # Temporal now publishes port 7233 via ports (host-accessible for local dev).
    assert temporal_service.get("ports") == ["7233:7233"]
    # Temporal sits on the control-plane network with alias temporal-internal.
    temporal_networks = temporal_service.get("networks", {})
    if isinstance(temporal_networks, dict):
        assert "control-plane-network" in temporal_networks
    elif isinstance(temporal_networks, list):
        assert "control-plane-network" in temporal_networks


def test_omnigent_hosts_use_image_owned_tools_without_tool_bundle():
    # MoonLadderStudios/MoonMind#4558: the shared host image owns gh/moonmind.
    # No initializer service, tools mounts, or version-named tools volume
    # remains on the shared-host path; the manifest stays the single pin
    # source consumed by the image build.
    compose = _load_compose()
    services = compose["services"]
    assert "omnigent-tools-init" not in services
    assert "omnigent-tools" not in compose.get("volumes", {})
    tool_manifest = json.loads(
        (REPO_ROOT / "services/omnigent/tools/manifest.lock.json").read_text(
            encoding="utf-8"
        )
    )
    tools_by_name = {tool["name"]: tool for tool in tool_manifest["tools"]}
    assert tools_by_name["gh"]["version"] == "2.76.2"
    assert tool_manifest["bundleVersion"] == "gh-2.76.2-container-v1"
    assert tools_by_name["docker"]["version"] == "container-v1"
    assert tools_by_name["docker"]["path"] == "bin/moonmind"
    dockerfile = (REPO_ROOT / "services/omnigent/moonmind-host/Dockerfile").read_text(
        encoding="utf-8"
    )
    assert "install_moonmind_tools.py" in dockerfile
    assert "services/omnigent/tools/manifest.lock.json" in dockerfile
    assert "temporal-worker-agent-runtime" in services
    assert "omnigent-tools-init" not in services[
        "temporal-worker-agent-runtime"
    ].get("depends_on", {})


def test_api_host_port_mapping_and_optional_env_file_for_mm_969():
    compose = _load_compose()
    services = compose["services"]

    api_service = services["api"]
    # #4120 req 5: the operator-facing publish host is part of the mapping so
    # disabled local mode stays loopback-bound unless trusted ingress is set.
    assert api_service["ports"] == [
        "${MOONMIND_API_PUBLISH_HOST:-127.0.0.1}:${MOONMIND_API_HOST_PORT:-7000}:8000"
    ]
    assert api_service["restart"] == "unless-stopped"

    healthcheck = " ".join(str(part) for part in api_service["healthcheck"]["test"])
    assert "http://localhost:8000/healthz" in healthcheck

    agent_runtime_environment = services["temporal-worker-agent-runtime"][
        "environment"
    ]
    assert any(
        item.startswith("MOONMIND_CONTAINER_BACKEND_MAX_ACTIVE_JOBS=")
        for item in agent_runtime_environment
    )

    api_env = _env_map(api_service["environment"])
    assert api_env["OMNIGENT_ENABLED"] == "${OMNIGENT_ENABLED:-true}"
    assert api_env["OMNIGENT_SERVER_URL"] == (
        "${OMNIGENT_SERVER_URL:-http://omnigent:8000}"
    )
    assert api_env["OMNIGENT_IMAGE"] == (
        "${OMNIGENT_IMAGE:-ghcr.io/omnigent-ai/omnigent-server}"
    )
    assert api_env["OMNIGENT_IMAGE_TAG"] == "${OMNIGENT_IMAGE_TAG:-latest}"
    # The deprecated generic host image aliases reach the API only when the
    # deployment supplies them (shell or a controller env file), so a pin is
    # still honored with a startup warning; Compose injects no default.
    for legacy_name in (
        "OMNIGENT_HOST_IMAGE_REF",
        "OMNIGENT_HOST_IMAGE",
        "OMNIGENT_HOST_IMAGE_TAG",
    ):
        assert api_env[legacy_name] == f"${{{legacy_name}:-}}"
    assert api_env["MOONMIND_DEPLOYMENT_PROJECT_NAME"] == (
        "${MOONMIND_DEPLOYMENT_PROJECT_NAME:-${COMPOSE_PROJECT_NAME:-moonmind}}"
    )
    # Release-support evidence the Omnigent catalog reads must have a working
    # default in the canonical deployment (MoonLadderStudios/MoonMind#3710):
    # without one, every catalog response permanently reports the support
    # failures even after both gates pass.
    assert api_env["MOONMIND_OMNIGENT_ACCEPTANCE_MANIFEST"] == (
        "${MOONMIND_OMNIGENT_ACCEPTANCE_MANIFEST:-"
        "/workspace/omnigent-evidence/acceptance-manifest.json}"
    )
    assert api_env["MOONMIND_OMNIGENT_EXECUTION_SUPPORT_EVIDENCE"] == (
        "${MOONMIND_OMNIGENT_EXECUTION_SUPPORT_EVIDENCE:-"
        "/workspace/omnigent-evidence/execution-support-evidence.json}"
    )
    assert api_env["MOONMIND_OMNIGENT_EXACT_ARTIFACT_EVIDENCE"] == (
        "${MOONMIND_OMNIGENT_EXACT_ARTIFACT_EVIDENCE:-"
        "/workspace/omnigent-evidence/exact-artifact-projection.json}"
    )
    assert api_env["MOONMIND_OMNIGENT_LIVE_HEALTH_PROJECTION"] == (
        "${MOONMIND_OMNIGENT_LIVE_HEALTH_PROJECTION:-"
        "/workspace/omnigent-evidence/live-health-projection.json}"
    )
    # ...and the directory those defaults point at must actually be mounted.
    # The API now mounts the evidence dir read-write for materialization.
    assert (
        "${MOONMIND_OMNIGENT_EVIDENCE_DIR:-./var/omnigent-evidence}"
        ":/workspace/omnigent-evidence:rw"
    ) in services["api"]["volumes"]
    for worker_name in (
        "temporal-worker-agent-runtime",
        "temporal-worker-core",
    ):
        worker_env = _env_map(services[worker_name]["environment"])
        assert worker_env["OMNIGENT_ENABLED"] == "${OMNIGENT_ENABLED:-true}"
        assert worker_env["OMNIGENT_SERVER_URL"] == (
            "${OMNIGENT_SERVER_URL:-http://omnigent:8000}"
        )

    assert services["postgres"]["environment"]["POSTGRES_PASSWORD"] == (
        "${POSTGRES_PASSWORD:-password}"
    )

    runtime_service_names = [
        "temporal-worker-core",
        "temporal-worker-agent-runtime",
    ]
    for service_name in runtime_service_names:
        service_env = _env_map(services[service_name]["environment"])
        assert service_env["MOONMIND_URL"] == "${MOONMIND_URL:-http://api:8000}"

    for service in services.values():
        for env_file in service.get("env_file", []):
            if isinstance(env_file, dict) and env_file.get("path") == ".env":
                assert env_file.get("required") is False

    env_template = (REPO_ROOT / ".env-template").read_text(encoding="utf-8")
    assert any(
        line.strip() == "MOONMIND_API_HOST_PORT=7000"
        for line in env_template.splitlines()
    )

def test_managed_runtime_cleanup_defaults_match_api_and_agent_runtime_worker():
    compose = _load_compose()
    api_env = _env_map(compose["services"]["api"]["environment"])
    worker_env = _env_map(
        compose["services"]["temporal-worker-agent-runtime"]["environment"]
    )
    expected = {
        "MOONMIND_AGENT_RUNTIME_STORE": "${MOONMIND_AGENT_RUNTIME_STORE:-/work/agent_jobs}",
        "MOONMIND_AGENT_RUNTIME_ARTIFACTS": "${MOONMIND_AGENT_RUNTIME_ARTIFACTS:-/work/agent_jobs/artifacts}",
        "MOONMIND_MANAGED_RUNTIME_JANITOR_ENABLED": "${MOONMIND_MANAGED_RUNTIME_JANITOR_ENABLED:-true}",
        "MOONMIND_MANAGED_RUNTIME_JANITOR_DRY_RUN": "${MOONMIND_MANAGED_RUNTIME_JANITOR_DRY_RUN:-false}",
        "MOONMIND_MANAGED_RUNTIME_WORKSPACE_RETENTION_DAYS": "${MOONMIND_MANAGED_RUNTIME_WORKSPACE_RETENTION_DAYS:-7}",
        "MOONMIND_MANAGED_RUNTIME_ARTIFACT_RETENTION_DAYS": "${MOONMIND_MANAGED_RUNTIME_ARTIFACT_RETENTION_DAYS:-7}",
        "MOONMIND_MANAGED_RUNTIME_RECORD_RETENTION_DAYS": "${MOONMIND_MANAGED_RUNTIME_RECORD_RETENTION_DAYS:-}",
        "MOONMIND_MANAGED_RUNTIME_JANITOR_GRACE_SECONDS": "${MOONMIND_MANAGED_RUNTIME_JANITOR_GRACE_SECONDS:-3600}",
        "MOONMIND_MANAGED_RUNTIME_JANITOR_MAX_DELETE_PATHS": "${MOONMIND_MANAGED_RUNTIME_JANITOR_MAX_DELETE_PATHS:-100}",
        "MOONMIND_MANAGED_RUNTIME_JANITOR_MAX_DELETE_BYTES": "${MOONMIND_MANAGED_RUNTIME_JANITOR_MAX_DELETE_BYTES:-}",
        "MOONMIND_MANAGED_RUNTIME_JANITOR_LOCK_PATH": "${MOONMIND_MANAGED_RUNTIME_JANITOR_LOCK_PATH:-/work/agent_jobs/.janitor.lock}",
    }

    assert {key: api_env[key] for key in expected} == expected
    assert {key: worker_env[key] for key in expected} == expected

    docker_storage_expected = {
        "MOONMIND_DOCKER_STORAGE_JANITOR_ENABLED": "${MOONMIND_DOCKER_STORAGE_JANITOR_ENABLED:-true}",
        "MOONMIND_DOCKER_STORAGE_HIGH_WATERMARK_PERCENT": "${MOONMIND_DOCKER_STORAGE_HIGH_WATERMARK_PERCENT:-80}",
        "MOONMIND_DOCKER_STORAGE_CRITICAL_WATERMARK_PERCENT": "${MOONMIND_DOCKER_STORAGE_CRITICAL_WATERMARK_PERCENT:-90}",
        "MOONMIND_DOCKER_STORAGE_IMAGE_MIN_AGE_HOURS": "${MOONMIND_DOCKER_STORAGE_IMAGE_MIN_AGE_HOURS:-24}",
        "MOONMIND_DOCKER_STORAGE_BUILD_CACHE_MIN_AGE_HOURS": "${MOONMIND_DOCKER_STORAGE_BUILD_CACHE_MIN_AGE_HOURS:-24}",
    }
    assert {
        key: worker_env[key] for key in docker_storage_expected
    } == docker_storage_expected


def test_documented_compose_startup_config_succeeds_without_env_file(tmp_path):
    _require_docker_compose()

    # Never hide/move the operator-owned REPO_ROOT/.env. Docker-backed runs
    # execute this test as root against a rw bind mount while tmp_path lives
    # on the container overlay: a hide/restore shutil.move then recreates
    # .env as root:root (mode/mtime preserved, birth reset) and every later
    # host `docker compose` invocation fails with permission denied.
    # Rendering an isolated empty project directory proves the same
    # documented-defaults claim without touching operator state, and stays
    # safe under parallel xdist workers.
    result = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(REPO_ROOT / "docker-compose.yaml"),
            "--project-directory",
            str(tmp_path),
            "config",
        ],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr

def test_omnigent_trusted_origins_render_local_and_public_defaults():
    local_env = _render_omnigent_compose_env(
        {
            "OMNIGENT_PORT": "8010",
            "HOSTNAME": "cs30",
            "COMPUTERNAME": "ASUS-LAPTOP",
        }
    )

    assert local_env["OMNIGENT_ACCOUNTS_BASE_URL"] == "http://localhost:8010"
    assert local_env["OMNIGENT_WS_ALLOWED_ORIGINS"] == (
        "http://localhost:8010,http://127.0.0.1:8010,"
        "http://host.docker.internal:8010,http://cs30:8010,"
        "http://ASUS-LAPTOP:8010"
    )

    public_env = _render_omnigent_compose_env(
        {"OMNIGENT_ACCOUNTS_BASE_URL": "https://omnigent.example.test"}
    )

    assert public_env["OMNIGENT_ACCOUNTS_BASE_URL"] == "https://omnigent.example.test"
    assert public_env["OMNIGENT_WS_ALLOWED_ORIGINS"] == (
        "https://omnigent.example.test"
    )

    explicit_env = _render_omnigent_compose_env(
        {
            "OMNIGENT_ACCOUNTS_BASE_URL": "https://omnigent.example.test",
            "OMNIGENT_WS_ALLOWED_ORIGINS": (
                "https://omnigent.example.test,https://admin.example.test"
            ),
        }
    )

    assert explicit_env["OMNIGENT_WS_ALLOWED_ORIGINS"] == (
        "https://omnigent.example.test,https://admin.example.test"
    )


def test_workflow_worker_service_serves_every_workflow_lane_in_one_process():
    compose = _load_compose()
    services = compose["services"]

    assert "temporal-worker-core" in services
    assert "temporal-worker-workflow-merge-automation" not in services

    workflow_worker = services["temporal-worker-core"]
    # MoonMind#3937: the merge-automation lane is a second SDK Worker in the
    # one worker_runtime process, not a supervised second interpreter.
    assert workflow_worker["entrypoint"] == [
        "/bin/sh",
        "/app/services/temporal/scripts/start-worker.sh",
    ]

    workflow_env = _env_map(workflow_worker["environment"])
    assert workflow_env["TEMPORAL_WORKFLOW_TASK_QUEUE"] == (
        "${TEMPORAL_WORKFLOW_TASK_QUEUE:-mm.workflow}"
    )
    assert workflow_env["TEMPORAL_USER_WORKFLOW_V2_TASK_QUEUE"] == (
        "${TEMPORAL_USER_WORKFLOW_V2_TASK_QUEUE:-mm.workflow.user.v2}"
    )
    assert workflow_env["TEMPORAL_MERGE_AUTOMATION_WORKFLOW_TASK_QUEUE"] == (
        "${TEMPORAL_MERGE_AUTOMATION_WORKFLOW_TASK_QUEUE:-mm.workflow.merge_automation}"
    )
    assert workflow_env["TEMPORAL_WORKFLOW_WORKER_CONCURRENCY"] == (
        "${TEMPORAL_WORKFLOW_WORKER_CONCURRENCY:-8}"
    )
    assert workflow_env["TEMPORAL_MERGE_AUTOMATION_WORKFLOW_WORKER_CONCURRENCY"] == (
        "${TEMPORAL_MERGE_AUTOMATION_WORKFLOW_WORKER_CONCURRENCY:-2}"
    )
    # Workers poll ordinary queues; no Worker Versioning switch remains.
    assert "TEMPORAL_WORKER_VERSIONING_ENABLED" not in workflow_env
    assert "TEMPORAL_WORKER_DEPLOYMENT_NAME" not in workflow_env
    assert workflow_env["MOONMIND_DEPLOYMENT_MODE"] == (
        "${MOONMIND_DEPLOYMENT_MODE:-auto}"
    )
    assert workflow_env["TEMPORAL_WORKFLOW_READINESS_URL"] == (
        "${TEMPORAL_WORKFLOW_READINESS_URL:-http://temporal-worker-core:8080/readyz}"
    )
    healthcheck = " ".join(
        str(part) for part in workflow_worker["healthcheck"]["test"]
    )
    assert "http://localhost:8080/readyz" in healthcheck


@pytest.mark.parametrize("combined", [False, True], ids=["separate", "combined"])
def test_worker_measurement_renders_the_canonical_queue_and_resource_contracts(
    tmp_path, combined
):
    from tools.worker_runtime_measurements import (
        CORE_SERVICE,
        FLEETS,
        comparison_override,
    )

    _require_docker_compose()
    base = tmp_path / "compose.yaml"
    base.write_bytes((REPO_ROOT / "docker-compose.yaml").read_bytes())
    command = [
        "docker", "compose", "--env-file", "/dev/null",
        "--project-name", "moonmind-test-worker-measurement", "-f", str(base),
    ]
    environment = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}

    def render(extra=()):
        result = subprocess.run(
            [*command, *extra, "config", "--format", "json"],
            env=environment, check=False, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    model = render()
    core = model["services"][CORE_SERVICE]
    overlay = tmp_path / "workers.json"
    overlay.write_text(
        json.dumps(comparison_override(model, combined=combined, debug=True))
    )
    services = render(("-f", str(overlay)))["services"]
    worker_names = {CORE_SERVICE, *(f"temporal-worker-{fleet}" for fleet in FLEETS)}
    active = {
        name for name, spec in services.items()
        if name in worker_names and not spec.get("profiles")
    }
    expected = {CORE_SERVICE} if combined else worker_names - {CORE_SERVICE}
    assert active == expected
    for name in active:
        worker = services[name]
        env = worker["environment"]
        assert env["PYTHONASYNCIODEBUG"] == "1"
        if combined:
            assert tuple(json.loads(env["TEMPORAL_WORKER_FLEETS"])) == FLEETS
        else:
            assert not env.get("TEMPORAL_WORKER_FLEETS")
            assert env["TEMPORAL_WORKER_FLEET"] == name.removeprefix("temporal-worker-")
        for key, value in core["environment"].items():
            if key not in {
                "TEMPORAL_WORKER_FLEET", "TEMPORAL_WORKER_FLEETS", "PYTHONASYNCIODEBUG"
            }:
                assert env[key] == value, key
        for key in ("image", "volumes", "depends_on", "stop_grace_period"):
            assert worker[key] == core[key], key
    if not combined:
        workflow = services["temporal-worker-workflow"]
        assert CORE_SERVICE in workflow["networks"]["control-plane-network"]["aliases"]
        assert services["temporal-worker-artifacts"]["labels"][
            "moonmind.journal-consumer"
        ] == "true"


def test_sandbox_worker_compose_egress_is_restricted_for_mm_785():
    compose = _load_compose()
    services = compose["services"]
    networks = compose["networks"]

    assert networks["sandbox-egress-network"]["internal"] is True
    assert networks["omnigent-egress-network"]["internal"] is True
    assert _network_names(services["temporal-worker-sandbox"]) == {
        "sandbox-egress-network"
    }
    assert "temporal-internal" in _network_aliases(
        services["temporal"],
        "sandbox-egress-network",
    )
    assert "moonmind-temporal-artifacts-s3" in _network_aliases(
        services["minio"],
        "sandbox-egress-network",
    )
    assert "moonmind-api-db" in _network_aliases(
        services["postgres"],
        "sandbox-egress-network",
    )

    proxy_service = services["sandbox-egress-proxy"]
    assert _network_names(proxy_service) == {
        "control-plane-network",
        "sandbox-egress-network",
        "restricted-egress-network",
        "omnigent-egress-network",
    }
    assert proxy_service["expose"] == ["3128", "3129"]
    assert "omnigent-egress-proxy" in _network_aliases(
        proxy_service,
        "omnigent-egress-network",
    )
    assert proxy_service["labels"]["moonmind.egress.enforcer"] == "docker-internal-proxy/v2"
    assert proxy_service["image"] == services["api"]["image"]
    assert proxy_service["entrypoint"] == [
        "/bin/sh", "/opt/moonmind-egress/policy.sh", "start"
    ]
    assert proxy_service["healthcheck"]["test"] == [
        "CMD", "/bin/sh", "/opt/moonmind-egress/policy.sh", "check"
    ]
    assert proxy_service["volumes"] == [
        "${MOONMIND_EGRESS_POLICY_DIRECTORY:-./docker/sandbox-egress-proxy}:"
        "${MOONMIND_EGRESS_POLICY_DIRECTORY:-/app/docker/sandbox-egress-proxy}:ro"
    ]

    sandbox_env = _env_map(services["temporal-worker-sandbox"]["environment"])
    assert sandbox_env["WORKFLOW_WORKSPACE_ROOT"] == "/work/agent_jobs"
    assert "agent_workspaces:/work/agent_jobs" in services[
        "temporal-worker-sandbox"
    ]["volumes"]
    assert sandbox_env["HTTPS_PROXY"] == (
        "${MOONMIND_SANDBOX_HTTPS_PROXY:-http://sandbox-egress-proxy:3128}"
    )
    assert sandbox_env["HTTP_PROXY"] == (
        "${MOONMIND_SANDBOX_HTTP_PROXY:-http://sandbox-egress-proxy:3128}"
    )
    assert "moonmind-api-db" in sandbox_env["NO_PROXY"]
    assert services["temporal-worker-sandbox"]["depends_on"][
        "sandbox-egress-proxy"
    ]["condition"] == "service_started"

    # The enforcer's own policy is image-owned; the deployment mount only
    # carries provider data and the frozen v1 config a live v1 gateway serves.
    squid_config = (
        REPO_ROOT / "docker" / "moonmind-egress" / "squid.conf"
    ).read_text(encoding="utf-8")
    expected_proxy_domains = {
        "." + "".join(parts)
        for parts in [
            ("github", ".com"),
            ("opencode", ".ai"),
            ("openai", ".com"),
        ]
    }
    # Package registries moved out of the static allowlist into one file-backed
    # class that MOONMIND_PACKAGE_REGISTRY_EGRESS_ENABLED can deny as a unit.
    # They are still reachable by default, so assert the capability under its
    # new owner rather than dropping the coverage.
    registry_policy = (
        REPO_ROOT / "docker" / "moonmind-egress" / "package-registry-domains.txt"
    ).read_text(encoding="utf-8").split()
    assert {
        "".join(parts)
        for parts in [
            ("registry", ".npmjs", ".org"),
            ("pypi", ".org"),
            ("files", ".pythonhosted", ".org"),
        ]
    } <= set(registry_policy)
    assert (
        'acl allowed_package_registry_domains dstdomain -n '
        '"/run/moonmind-egress/package-registry-domains.txt"'
    ) in squid_config
    assert "http_access allow allowed_package_registry_domains" in squid_config
    assert "http_access deny all" in squid_config
    assert "dns_nameservers 127.0.0.11" in squid_config
    assert "request_timeout 300 seconds" in squid_config
    assert "read_timeout 300 seconds" in squid_config
    assert "http_port omnigent-egress-proxy:3129 name=omnigent_control" in squid_config
    assert "http_access allow omnigent_listener omnigent_control omnigent_control_port" in squid_config
    assert "^/mcp/container/tools/call$" in squid_config
    assert (
        "http_access allow omnigent_listener moonmind_api moonmind_api_port "
        "moonmind_container_tool POST"
    ) in squid_config
    assert (
        "acl moonmind_execution_create urlpath_regex ^/api/executions$"
        in squid_config
    )
    assert (
        "acl moonmind_execution_describe urlpath_regex "
        "-i ^/api/executions/([a-z0-9._~:-]|%3a)+$"
    ) in squid_config
    assert (
        "acl moonmind_execution_fanout req_header "
        "X-MoonMind-Execution-Fanout ^v1$"
    ) in squid_config
    assert (
        "acl moonmind_execution_bearer req_header Authorization -i "
        "^Bearer[[:space:]]+[^[:space:]]+$"
    ) in squid_config
    assert (
        "http_access allow omnigent_listener moonmind_api moonmind_api_port "
        "moonmind_execution_create moonmind_execution_fanout "
        "moonmind_execution_bearer POST"
    ) in squid_config
    assert (
        "http_access allow omnigent_listener moonmind_api moonmind_api_port "
        "moonmind_execution_describe moonmind_execution_fanout "
        "moonmind_execution_bearer GET"
    ) in squid_config
    assert "::/0" in squid_config
    assert "acl connection_limit maxconn 128" in squid_config
    assert expected_proxy_domains <= set(squid_config.split())


PROVIDER_AUTH_VOLUMES = {"codex_auth_volume", "claude_auth_volume"}
PROVIDER_AUTH_INIT_SERVICES = {"codex-auth-init", "claude-auth-init"}
PROVIDER_CLI_ENVIRONMENT = {
    "CODEX_VOLUME_PATH",
    "CODEX_HOME",
    "CODEX_CONFIG_HOME",
    "CODEX_CONFIG_PATH",
    "CLAUDE_HOME",
    "CLAUDE_VOLUME_PATH",
    "ANTHROPIC_API_KEY",
    "CLAUDE_API_KEY",
    "MOONMIND_CODEX_MODEL",
    "MOONMIND_CODEX_EFFORT",
    "MOONMIND_CLAUDE_MODEL",
    "MOONMIND_CLAUDE_EFFORT",
}


def _named_volume_sources(service: dict) -> set[str]:
    return {
        str(entry).split(":", 1)[0]
        for entry in service.get("volumes") or []
        if ":" in str(entry)
    }


def test_sandbox_worker_holds_no_provider_credentials():
    # The sandbox runs Git in step workspaces with its whole environment, and
    # repository hooks and filters can run commands there. No handler on that
    # fleet reads the provider auth homes, API keys or model defaults; the
    # agent-runtime fleet that launches the CLIs keeps them.
    services = _load_compose()["services"]
    sandbox = services["temporal-worker-sandbox"]

    assert PROVIDER_AUTH_VOLUMES.isdisjoint(_named_volume_sources(sandbox))
    assert PROVIDER_CLI_ENVIRONMENT.isdisjoint(_env_map(sandbox["environment"]))
    assert PROVIDER_AUTH_INIT_SERVICES.isdisjoint(sandbox["depends_on"])

    agent_runtime = services["temporal-worker-agent-runtime"]
    assert PROVIDER_AUTH_VOLUMES <= _named_volume_sources(agent_runtime)
    assert PROVIDER_CLI_ENVIRONMENT <= set(_env_map(agent_runtime["environment"]))
    assert PROVIDER_AUTH_INIT_SERVICES <= set(agent_runtime["depends_on"])


def test_temporal_persistence_and_visibility_environment_defaults():
    compose = _load_compose()
    services = compose["services"]

    temporal_env = _env_map(services["temporal"]["environment"])
    assert temporal_env["DB"] == "postgres12"
    assert temporal_env["DBNAME"] == "${TEMPORAL_POSTGRES_DB:-temporal}"
    assert temporal_env["VISIBILITY_DBNAME"] == (
        "${TEMPORAL_VISIBILITY_DB:-temporal_visibility}"
    )
    assert temporal_env["NUM_HISTORY_SHARDS"] == "${TEMPORAL_NUM_HISTORY_SHARDS:-1}"
    assert temporal_env["DYNAMIC_CONFIG_FILE_PATH"] == (
        "/etc/temporal/dynamicconfig/development-sql.yaml"
    )
    assert temporal_env["SKIP_ADD_CUSTOM_SEARCH_ATTRIBUTES"] == "true"

    namespace_env = _env_map(services["temporal-namespace-init"]["environment"])
    assert namespace_env["TEMPORAL_NAMESPACE"] == "${TEMPORAL_NAMESPACE:-default}"
    assert namespace_env["TEMPORAL_RETENTION_MAX_STORAGE_GB"] == (
        "${TEMPORAL_RETENTION_MAX_STORAGE_GB:-100}"
    )
    assert namespace_env["TEMPORAL_RETENTION_ESTIMATED_GB_PER_DAY"] == (
        "${TEMPORAL_RETENTION_ESTIMATED_GB_PER_DAY:-1}"
    )

def test_local_compose_enables_temporal_workflow_editing_readiness():
    compose = _load_compose()
    services = compose["services"]

    api_env = _env_map(services["api"]["environment"])
    assert api_env["TEMPORAL_WORKFLOW_EDITING_ENABLED"] == (
        "${TEMPORAL_WORKFLOW_EDITING_ENABLED:-true}"
    )

    env_template = (REPO_ROOT / ".env-template").read_text(encoding="utf-8")
    assert any(
        line.strip() == "TEMPORAL_WORKFLOW_EDITING_ENABLED=true"
        for line in env_template.splitlines()
    )


def test_bare_app_settings_match_compose_workflow_editing_default(monkeypatch):
    from moonmind.config.settings import AppSettings

    monkeypatch.delenv("TEMPORAL_WORKFLOW_EDITING_ENABLED", raising=False)
    api_env = _env_map(_load_compose()["services"]["api"]["environment"])
    compose_default = api_env["TEMPORAL_WORKFLOW_EDITING_ENABLED"].rsplit(":-", 1)[1]

    settings = AppSettings(_env_file=None)

    assert settings.temporal_dashboard.temporal_workflow_editing_enabled is (
        compose_default.rstrip("}") == "true"
    )


def test_omnigent_server_runs_without_static_host_services():
    compose = _load_compose()
    services = compose["services"]
    volumes = compose["volumes"]

    server_service = services["omnigent"]
    assert "profiles" not in server_service
    assert server_service["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert (
        server_service["depends_on"]["omnigent-db-init"]["condition"]
        == "service_completed_successfully"
    )
    assert _network_names(server_service) == {
        "control-plane-network",
        "omnigent-egress-network",
    }

    # Codex and Claude OAuth run on on-demand hosts the launcher creates;
    # no static-connected host service, profile, or state volume remains.
    retired = {
        "omnigent-host",
        "omnigent-host-codex",
        "omnigent-host-codex-init",
        "omnigent-host-claude",
        "omnigent-host-claude-init",
    }
    assert retired.isdisjoint(services)
    declared_profiles = {
        profile
        for service in services.values()
        for profile in service.get("profiles", ())
    }
    assert {"omnigent-host", "omnigent-host-codex", "omnigent-host-claude"}.isdisjoint(
        declared_profiles
    )
    assert not any(key.startswith("x-omnigent") for key in compose)
    assert {
        "omnigent-host-state",
        "omnigent-host-claude-state",
        "omnigent-host-claude-home",
        "omnigent-host-codex-state",
        "omnigent-host-artifacts",
        "omnigent-host-cache",
    }.isdisjoint(volumes)
    assert "omnigent-server-state" not in volumes

    # On-demand hosts keep mounting the same credential volumes.
    assert volumes["codex_auth_volume"]["name"] == (
        "${CODEX_VOLUME_NAME:-codex_auth_volume}"
    )
    assert volumes["claude_auth_volume"]["name"] == (
        "${CLAUDE_VOLUME_NAME:-claude_auth_volume}"
    )
    assert volumes["codex_auth_volume"].get("external") is not True
    assert volumes["claude_auth_volume"].get("external") is not True


def test_oauth_hosts_have_no_platform_specific_compose_overlays():
    assert not (REPO_ROOT / "docker-compose.claude-host.yaml").exists()
    assert not (REPO_ROOT / "docker-compose.codex-host.yaml").exists()


def test_visibility_schema_rehearsal_service_is_wired():
    compose = _load_compose()
    services = compose["services"]
    rehearsal_service = services["temporal-visibility-rehearsal"]

    assert rehearsal_service["profiles"] == ["temporal-tools"]
    rehearsal_env = _env_map(rehearsal_service["environment"])
    assert rehearsal_env["TEMPORAL_VISIBILITY_DB"] == (
        "${TEMPORAL_VISIBILITY_DB:-temporal_visibility}"
    )
    assert rehearsal_env["TEMPORAL_NUM_HISTORY_SHARDS"] == (
        "${TEMPORAL_NUM_HISTORY_SHARDS:-1}"
    )
    assert rehearsal_env["TEMPORAL_SHARD_DECISION_ACK"] == (
        "${TEMPORAL_SHARD_DECISION_ACK:-}"
    )

def test_runtime_services_receive_temporal_namespace_and_address():
    compose = _load_compose()
    services = compose["services"]

    api_env = _env_map(services["api"]["environment"])
    assert api_env["TEMPORAL_ADDRESS"] == "${TEMPORAL_ADDRESS:-temporal-internal:7233}"
    assert api_env["TEMPORAL_NAMESPACE"] == "${TEMPORAL_NAMESPACE:-default}"

    namespace_init_env = _env_map(services["temporal-namespace-init"]["environment"])
    assert (
        namespace_init_env["TEMPORAL_ADDRESS"]
        == "${TEMPORAL_ADDRESS:-temporal-internal:7233}"
    )
    assert namespace_init_env["TEMPORAL_NAMESPACE"] == "${TEMPORAL_NAMESPACE:-default}"


def test_runtime_image_includes_agent_skill_sources():
    dockerfile = (REPO_ROOT / "api_service" / "Dockerfile").read_text(
        encoding="utf-8"
    )

    assert "COPY .agents /app/.agents/" in dockerfile
    assert "COPY pr_resolver_core /app/pr_resolver_core/" in dockerfile


def test_python_test_runtime_is_provisioned_on_demand_outside_compose_startup():
    dockerfile = (REPO_ROOT / "api_service" / "Dockerfile").read_text(
        encoding="utf-8"
    )
    cache_script = (
        REPO_ROOT / "api_service" / "docker" / "cache_temporal_test_server.py"
    ).read_text(encoding="utf-8")
    test_stage = dockerfile.index("FROM runtime-dependencies AS test-runtime")
    production_stage = dockerfile.index("FROM runtime-dependencies AS runtime-base")
    omnigent_copy = dockerfile.index("COPY omnigent/omnigent /app/omnigent/omnigent/")

    assert test_stage < production_stage < omnigent_copy
    assert "USER app" in dockerfile[test_stage:production_stage]
    test_image = dockerfile[test_stage:production_stage]
    assert (
        "COPY --chown=app:app api_service/docker/cache_temporal_test_server.py"
        in test_image
    )
    assert test_image.index("USER app") < test_image.index(
        "python /tmp/cache_temporal_test_server.py"
    )
    assert "WorkflowEnvironment.start_time_skipping," in cache_script
    assert "WorkflowEnvironment.start_local," in cache_script
    # The image pre-warms the time-skipping server that test sessions start, so
    # a selected release must be one Temporal publishes for amd64 and arm64.
    cache_main = cache_script.split('if __name__ == "__main__":')[-1]
    assert "select_time_skipping_test_server()" in cache_main
    assert (
        inspect.signature(WorkflowEnvironment.start_time_skipping)
        .parameters["test_server_download_version"]
        .default
        == cache_temporal_test_server.TIME_SKIPPING_TEST_SERVER_VERSION
    )
    assert "docker-buildx-plugin" in dockerfile[:test_stage]
    assert "docker buildx version" in dockerfile[:test_stage]

    compose = _load_compose()
    services = compose["services"]
    worker = services["temporal-worker-agent-runtime"]
    worker_env = _env_map(worker["environment"])
    api_env = _env_map(services["api"]["environment"])

    assert all("build" not in service for service in services.values())
    assert "python-test-runtime-ready" not in services
    assert "python-test-runtime-ready" not in worker["depends_on"]
    assert worker_env["MOONMIND_CONTAINER_BACKEND_ENABLED"] == (
        "${MOONMIND_CONTAINER_BACKEND_ENABLED:-true}"
    )
    assert worker_env["MOONMIND_AGENT_WORKSPACES_VOLUME_NAME"] == (
        "${MOONMIND_AGENT_WORKSPACES_VOLUME_NAME:-agent_workspaces}"
    )
    assert "WORKFLOW_WORKSPACE_DAEMON_ROOT" not in worker_env
    assert worker_env["MOONMIND_PYTHON_TEST_IMAGE"] == (
        "${MOONMIND_PYTHON_TEST_IMAGE:-}"
    )
    assert worker_env["MOONMIND_PYTHON_TEST_IMAGE_MAX_AGE_SECONDS"] == (
        "${MOONMIND_PYTHON_TEST_IMAGE_MAX_AGE_SECONDS:-604800}"
    )
    assert worker_env["MOONMIND_UNREAL_ENGINE_IMAGE"] == (
        "${MOONMIND_UNREAL_ENGINE_IMAGE:-ghcr.io/moonladderstudios/tactics-ue-base:5.8}"
    )
    assert worker_env["MOONMIND_UNREAL_ENGINE_IMAGE_PULL_POLICY"] == (
        "${MOONMIND_UNREAL_ENGINE_IMAGE_PULL_POLICY:-if-missing}"
    )
    assert worker_env["MOONMIND_UNREAL_CCACHE_VOLUME_NAME"] == (
        "${MOONMIND_UNREAL_CCACHE_VOLUME_NAME:-unreal_ccache_volume}"
    )
    assert worker_env["MOONMIND_UNREAL_UBT_VOLUME_NAME"] == (
        "${MOONMIND_UNREAL_UBT_VOLUME_NAME:-unreal_ubt_volume}"
    )
    assert worker_env["DOCKER_BUILDKIT"] == "1"
    assert api_env["MOONMIND_CONTAINER_JOBS_ENABLED"] == (
        "${MOONMIND_CONTAINER_JOBS_ENABLED:-true}"
    )
    assert worker_env["MOONMIND_CONTAINER_JOBS_ENABLED"] == (
        "${MOONMIND_CONTAINER_JOBS_ENABLED:-true}"
    )
    assert worker_env["MOONMIND_CONTROL_PLANE_NETWORK"] == (
        "${MOONMIND_CONTROL_PLANE_NETWORK:-moonmind_control-plane-network}"
    )
    assert api_env["MOONMIND_CONTROL_PLANE_NETWORK"] == (
        "${MOONMIND_CONTROL_PLANE_NETWORK:-moonmind_control-plane-network}"
    )
    deployment_env = _env_map(
        services["temporal-worker-deployment-control"]["environment"]
    )
    assert deployment_env["MOONMIND_CONTROL_PLANE_NETWORK"] == (
        "${MOONMIND_CONTROL_PLANE_NETWORK:-moonmind_control-plane-network}"
    )
    assert compose["volumes"]["agent_workspaces"]["name"] == (
        "${MOONMIND_AGENT_WORKSPACES_VOLUME_NAME:-agent_workspaces}"
    )
    assert compose["volumes"]["unreal_ccache_volume"]["name"] == (
        "${MOONMIND_UNREAL_CCACHE_VOLUME_NAME:-unreal_ccache_volume}"
    )
    assert compose["volumes"]["unreal_ubt_volume"]["name"] == (
        "${MOONMIND_UNREAL_UBT_VOLUME_NAME:-unreal_ubt_volume}"
    )
    assert services["docker-proxy"]["environment"]["BUILD"] == 1
    assert services["docker-proxy"]["environment"]["SESSION"] == 1

    test_compose = yaml.safe_load(
        (REPO_ROOT / "docker-compose.test.yaml").read_text(encoding="utf-8")
    )
    pytest_service = test_compose["services"]["pytest"]
    assert "control-plane-network" in test_compose["networks"]
    assert "local-network" not in test_compose["networks"]
    assert pytest_service["image"] == (
        "${MOONMIND_PYTHON_TEST_IMAGE:-moonmind-python-tests:local}"
    )
    assert pytest_service["build"]["target"] == "test-runtime"


def test_omnigent_shared_postgres_compose_topology_for_mm_970():
    compose = _load_compose()
    services = compose["services"]

    assert "postgres" in services
    assert not any(
        service_name != "postgres" and "postgres" in service_name
        for service_name in services
    )

    init_service = services["omnigent-db-init"]
    assert init_service["restart"] == "no"
    assert init_service["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert _network_names(init_service) == {"control-plane-network"}

    init_env = _env_map(init_service["environment"])
    assert init_env["OMNIGENT_POSTGRES_USER"] == (
        "${OMNIGENT_POSTGRES_USER:-omnigent}"
    )
    assert init_env["OMNIGENT_POSTGRES_PASSWORD"] == (
        "${OMNIGENT_POSTGRES_PASSWORD:-omnigent}"
    )
    assert init_env["OMNIGENT_POSTGRES_DB"] == "${OMNIGENT_POSTGRES_DB:-omnigent}"

    command_text = "\n".join(str(part) for part in init_service["command"])
    assert "SELECT 1 FROM pg_roles" in command_text
    assert "CREATE ROLE" in command_text
    assert "ALTER ROLE $$role_sql PASSWORD $$password_sql" in command_text
    assert "SELECT 1 FROM pg_database" in command_text
    assert "CREATE DATABASE" in command_text
    assert "GRANT ALL PRIVILEGES ON DATABASE" in command_text
    assert "DROP DATABASE" not in command_text
    assert "DROP ROLE" not in command_text

    omnigent_service = services["omnigent"]
    assert omnigent_service["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert (
        omnigent_service["depends_on"]["omnigent-db-init"]["condition"]
        == "service_completed_successfully"
    )
    assert omnigent_service["ports"] == ["${OMNIGENT_PORT:-8000}:8000"]
    assert _network_names(omnigent_service) == {
        "control-plane-network",
        "omnigent-egress-network",
    }
    assert "omnigent-data:/data" in omnigent_service["volumes"]
    assert "omnigent-data" in compose["volumes"]

    agent_init = services["omnigent-agent-init"]
    assert agent_init["restart"] == "no"
    assert agent_init["depends_on"]["omnigent-db-init"]["condition"] == (
        "service_completed_successfully"
    )
    assert "omnigent-data:/data" in agent_init["volumes"]
    assert (
        omnigent_service["depends_on"]["omnigent-agent-init"]["condition"]
        == "service_completed_successfully"
    )

    omnigent_env = _env_map(omnigent_service["environment"])
    assert omnigent_service["image"] == (
        "${OMNIGENT_IMAGE_REF:-${OMNIGENT_IMAGE:-ghcr.io/omnigent-ai/omnigent-server}:"
        "${OMNIGENT_IMAGE_TAG:-latest}}"
    )
    assert omnigent_env["DATABASE_URL"] == (
        "postgresql://${OMNIGENT_POSTGRES_USER:-omnigent}:"
        "${OMNIGENT_POSTGRES_PASSWORD:-omnigent}@postgres:5432/"
        "${OMNIGENT_POSTGRES_DB:-omnigent}"
    )
    assert omnigent_env["ARTIFACT_DIR"] == "${OMNIGENT_ARTIFACT_DIR:-/data/artifacts}"
    assert omnigent_env["HOST"] == "0.0.0.0"
    assert omnigent_env["PORT"] == "8000"
    # The bundled server defaults to the single-user no-auth posture so a
    # default install needs no Omnigent credential.
    assert omnigent_env["OMNIGENT_AUTH_ENABLED"] == "${OMNIGENT_AUTH_ENABLED:-0}"
    assert omnigent_env["OMNIGENT_AUTH_PROVIDER"] == "${OMNIGENT_AUTH_PROVIDER:-}"
    assert omnigent_env["OMNIGENT_ACCOUNTS_BASE_URL"] == (
        "${OMNIGENT_ACCOUNTS_BASE_URL:-http://localhost:${OMNIGENT_PORT:-8000}}"
    )
    assert omnigent_env["OMNIGENT_WS_ALLOWED_ORIGINS"] == (
        "${OMNIGENT_WS_ALLOWED_ORIGINS:-${OMNIGENT_ACCOUNTS_BASE_URL:-http://"
        "localhost:${OMNIGENT_PORT:-8000},http://127.0.0.1:${OMNIGENT_PORT:-8000},"
        "http://host.docker.internal:${OMNIGENT_PORT:-8000},http://${HOSTNAME:-localhost}:"
        "${OMNIGENT_PORT:-8000},http://${COMPUTERNAME:-localhost}:${OMNIGENT_PORT:-8000}}}"
    )
    assert omnigent_env["OMNIGENT_ACCOUNTS_AUTO_OPEN"] == (
        "${OMNIGENT_ACCOUNTS_AUTO_OPEN:-0}"
    )
    assert omnigent_env["OMNIGENT_OIDC_ISSUER"] == "${OMNIGENT_OIDC_ISSUER:-}"
    assert "POSTGRES_USER" not in omnigent_env
    assert "POSTGRES_PASSWORD" not in omnigent_env
    assert "POSTGRES_DB" not in omnigent_env
    assert "OMNIGENT_BUILTIN_ADMIN_EMAIL" not in omnigent_env
    assert "OMNIGENT_OIDC_ENABLED" not in omnigent_env
    assert "OMNIGENT_OIDC_ISSUER_URL" not in omnigent_env


def test_omnigent_env_template_and_example_config_for_mm_970():
    env_template = (REPO_ROOT / ".env-template").read_text(encoding="utf-8")
    for expected_name in (
        "OMNIGENT_ENABLED",
        "OMNIGENT_SERVER_URL",
        "OMNIGENT_IMAGE_REF",
        "OMNIGENT_IMAGE",
        "OMNIGENT_IMAGE_TAG",
        "OMNIGENT_PORT",
        "OMNIGENT_POSTGRES_USER",
        "OMNIGENT_POSTGRES_PASSWORD",
        "OMNIGENT_POSTGRES_DB",
        "OMNIGENT_ARTIFACT_DIR",
        "OMNIGENT_AUTH_ENABLED",
        "OMNIGENT_AUTH_PROVIDER",
        "OMNIGENT_ACCOUNTS_COOKIE_SECRET",
        "OMNIGENT_ACCOUNTS_BASE_URL",
        "OMNIGENT_WS_ALLOWED_ORIGINS",
        "OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD",
        "OMNIGENT_ACCOUNTS_SESSION_TTL_HOURS",
        "OMNIGENT_ACCOUNTS_INVITE_TTL_HOURS",
        "OMNIGENT_ACCOUNTS_MAGIC_TTL_MINUTES",
        "OMNIGENT_ACCOUNTS_AUTO_OPEN",
        "OMNIGENT_OIDC_ISSUER",
        "OMNIGENT_OIDC_CLIENT_ID",
        "OMNIGENT_OIDC_CLIENT_SECRET",
        "OMNIGENT_OIDC_COOKIE_SECRET",
        "OMNIGENT_OIDC_SCOPES",
        "OMNIGENT_OIDC_SESSION_TTL_HOURS",
        "OMNIGENT_OIDC_ALLOWED_DOMAINS",
        "OMNIGENT_OIDC_LOGOUT_REDIRECT_URI",
        "OMNIGENT_OIDC_ALLOW_INVITES",
        "OMNIGENT_DOMAIN",
        "OMNIGENT_CONFIG",
        "COMPOSE_PROFILES",
    ):
        assert f"{expected_name}=" in env_template
    env_lines = env_template.splitlines()
    assert not any(line.startswith("COMPOSE_FILE=") for line in env_lines)
    assert not any(line.startswith("COMPOSE_PATH_SEPARATOR=") for line in env_lines)
    for removed_name in (
        "OMNIGENT_BUILTIN_ADMIN_EMAIL",
        "OMNIGENT_BUILTIN_ADMIN_PASSWORD",
        "OMNIGENT_BUILTIN_USER_EMAIL",
        "OMNIGENT_BUILTIN_USER_PASSWORD",
        "OMNIGENT_OIDC_ENABLED",
        "OMNIGENT_OIDC_ISSUER_URL",
        "OMNIGENT_HOST_IMAGE_REF",
        "OMNIGENT_HOST_IMAGE",
        "OMNIGENT_HOST_IMAGE_TAG",
    ):
        assert f"{removed_name}=" not in env_template

    config = yaml.safe_load(
        (REPO_ROOT / "deploy" / "omnigent" / "server-config.example.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert config["host"] == "0.0.0.0"
    assert config["port"] == 8000
    assert config["artifact_location"] == "/data/artifacts"
    assert config["admins"] == []
    assert config["allowed_domains"] == []
    assert "sandbox" not in config


def test_deployment_project_name_follows_the_running_compose_project():
    """Services that find their own deployment's containers derive its name.

    Compose interpolates COMPOSE_PROJECT_NAME with the project it is running,
    so a stack started under any project name finds its own Omnigent server.
    """

    services = _load_compose()["services"]
    derived = "${MOONMIND_DEPLOYMENT_PROJECT_NAME:-${COMPOSE_PROJECT_NAME:-moonmind}}"
    consumers = {
        name: _env_map(service.get("environment"))["MOONMIND_DEPLOYMENT_PROJECT_NAME"]
        for name, service in services.items()
        if "MOONMIND_DEPLOYMENT_PROJECT_NAME" in _env_map(service.get("environment"))
    }
    # The runtime bootstrap resolves the running server image by project.
    assert "omnigent-runtime-bootstrap" in consumers
    assert consumers == {name: derived for name in consumers}


def test_rendered_project_name_reaches_live_server_resolvers():
    """A stack started under another project name resolves its own server."""

    _require_docker_compose()
    env = {"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")}
    for name in ("DOCKER_CONFIG", "DOCKER_CONTEXT", "DOCKER_HOST"):
        if name in os.environ:
            env[name] = os.environ[name]
    result = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            "/dev/null",
            "-p",
            "moonmind-test-project-identity",
            "-f",
            "docker-compose.yaml",
            "config",
            "--format",
            "json",
        ],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    for name in ("api", "omnigent-runtime-bootstrap"):
        environment = services[name]["environment"]
        assert environment["MOONMIND_DEPLOYMENT_PROJECT_NAME"] == (
            "moonmind-test-project-identity"
        ), name
