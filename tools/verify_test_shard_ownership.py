#!/usr/bin/env python3
"""Verify that every collected test node under ``tests/`` has one CI owner.

MoonLadderStudios/MoonMind#3324 defines the shard commands mirrored here.
Pytest remains the classification authority: this tool collects nodes through
the repository conftest hooks and evaluates their final marker sets.

Reliability coverage has two layers (MoonLadderStudios/MoonMind#4366):

- Logical ownership: every reliability journey node is owned by the single
  ``reliability-matrix`` aggregate (the backend-matrix job fans out to four
  isolated shards).
- Physical partitioning: the union of the four pytest-split ``--group``
  collections (the actual plugin CLI, same flags as CI) must equal the
  collected unsharded reliability universe, with pairwise intersections
  empty. This exercises the real collection behavior rather than copying the
  splitting algorithm into a second scheduler.
"""

from __future__ import annotations

import re
import argparse
import ast
import json
import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest
import yaml

from tools.ci.run_credential_free_host_recovery import (
    TEST_FILE, TEST_NAME, SEED_READER_TEST_FILE, SEED_READER_TEST_NAME,
)
from tools.select_test_suites import AUDITED_HERMETIC_TEST_PATHS

PROVIDER_MARKERS = {"provider_verification", "requires_credentials"}
EXTERNAL_RESOURCE_MARKERS = PROVIDER_MARKERS | {"requires_gpu", "requires_deployment"}

# Nodes that need a live provider, GPU host or operator deployment cannot run
# in credential-free PR CI. Their files are listed with the gate that runs
# them, so a new one is a visible decision rather than a silent exemption.
OPERATOR_RUN_SUITES = {
    "tests/provider/codex/test_codex_long_command_canary.py": (
        "codex-conformance-canary.yml schedule or dispatch"
    ),
    "tests/provider/omnigent/test_omnigent_smoke.py": (
        "omnigent-live-conformance.yml via tools/run_omnigent_live_conformance.py"
    ),
    "tests/provider/omnigent/test_omnigent_concurrency.py": (
        "omnigent-concurrency-qualification.yml protected_live dispatch"
    ),
    "tests/provider/github/test_github_issue_lifecycle_4186_provider.py": (
        "operator run with GITHUB_TOKEN or GH_TOKEN and a disposable "
        "GITHUB_TEST_REPOSITORY"
    ),
    "tests/integration/omnigent/test_exact_docker_n_way_concurrency.py": (
        "omnigent-concurrency-qualification.yml exact-image rows"
    ),
    "tests/integration/security/test_restricted_egress_live.py": (
        "operator run on a deployment with MOONMIND_RUN_EGRESS_CONFORMANCE=1"
    ),
    "tests/integration/workloads/test_nvidia_container_qualification_journey.py": (
        "operator run on a deployment-owned NVIDIA GPU host"
    ),
}


def controller_journey_paths(workflow_path: Path) -> frozenset[str]:
    """Read the existing host-runner selection, rather than copy its file list."""
    workflow = yaml.safe_load(workflow_path.read_text())
    paths: set[str] = set()
    for step in workflow["jobs"]["integration-ci"]["steps"]:
        if "controller-journey" not in str(step.get("if", "")):
            continue
        command = ""
        for line in step.get("run", "").splitlines():
            if not command and not re.match(
                r"""^\s*(?:python[\d.]*|["'][^"']*python[\d.]*["'])\s+-m\s+pytest(?:\s|$)""",
                line,
            ):
                continue
            continued = line.rstrip().endswith("\\")
            command += " " + (line.rstrip()[:-1] if continued else line)
            if continued:
                continue
            try:
                args = shlex.split(command, comments=True)
            except ValueError as exc:
                raise ValueError(
                    f"Malformed controller pytest command in {workflow_path}"
                ) from exc
            paths.update(
                arg
                for arg in args
                if arg.startswith("tests/integration/host_update/")
                and arg.endswith(".py")
            )
            command = ""
        if command:
            raise ValueError(f"Unfinished controller pytest command in {workflow_path}")
    return frozenset(paths)


CONTROLLER_JOURNEY_PATHS = controller_journey_paths(
    REPO_ROOT / ".github/workflows/pytest-unit-tests.yml"
)


def hermetic_phase_nodes(script_path: Path) -> frozenset[str]:
    """Include exact pytest phases run on either side of a storage restart."""
    nodes: set[str] = set()
    for line in script_path.read_text().splitlines():
        if line.lstrip().startswith(
            ('"pytest ', '"python tools/ci/write_backend_matrix_summary.py run -- ')
        ):
            nodes.update(
                re.findall(r"tests/integration/[^\s\"']+\.py::[^\s\"']+", line)
            )
    return frozenset(nodes)


HERMETIC_PHASE_NODES = hermetic_phase_nodes(REPO_ROOT / "tools/test_integration.sh")
EXACT_RECOVERY_NODE = f"tests/integration/omnigent/{TEST_FILE}::{TEST_NAME}"

# Logical owner for every reliability journey node: the backend-matrix
# aggregate fans out to the four physical groups below.
RELIABILITY_MATRIX_OWNER = "reliability-matrix"
# pytest-split groups are 1-based; suite reliability-shard-N runs --group N.
RELIABILITY_SHARD_COUNT = 4
RELIABILITY_SHARD_NAMES = tuple(
    f"reliability-shard-{group}" for group in range(1, RELIABILITY_SHARD_COUNT + 1)
)
SPLIT_GROUP_IDS = tuple(range(1, RELIABILITY_SHARD_COUNT + 1))
# The provider-free reliability universe the CI reliability rows run.
RELIABILITY_MARKER_EXPR = (
    "reliability_journey and not provider_verification and not requires_credentials"
)

RELIABILITY_PREFIX = "tests/integration/reliability/"


class PluginUnavailable(RuntimeError):
    """pytest-split is not installed, so the physical check cannot run."""


def _run_collection_command(
    argv: list[str], *, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a collection subprocess. Thin wrapper so tests can fake the CLI."""
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=600,
        cwd=str(cwd or REPO_ROOT),
    )


@dataclass(frozen=True)
class CollectedNode:
    nodeid: str
    path: str
    markers: frozenset[str]


class _Collector:
    def __init__(self) -> None:
        self.nodes: list[CollectedNode] = []

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        paths = {
            path: Path(path).resolve().relative_to(REPO_ROOT).as_posix()
            for path in {str(item.fspath) for item in session.items}
        }
        self.nodes = [
            CollectedNode(
                nodeid=item.nodeid,
                path=paths[str(item.fspath)],
                markers=frozenset(marker.name for marker in item.iter_markers()),
            )
            for item in session.items
        ]


def _external(node: CollectedNode) -> bool:
    return bool(node.markers & EXTERNAL_RESOURCE_MARKERS)


def _eligible(node: CollectedNode) -> bool:
    # Missing ownership markers are precisely what this audit must detect,
    # under any root: only listed operator-run nodes are outside PR CI.
    return not (_external(node) and node.path in OPERATOR_RUN_SUITES)


def owners(node: CollectedNode) -> set[str]:
    """Return the CI shard commands that select a collected node."""

    markers = node.markers
    result: set[str] = set()

    if node.path in CONTROLLER_JOURNEY_PATHS:
        result.add("integration-controller-journey")
    if node.nodeid in {EXACT_RECOVERY_NODE, f"{SEED_READER_TEST_FILE}::{SEED_READER_TEST_NAME}"}:
        result.add("omnigent-exact-artifact")

    if (
        node.path.startswith("tests/unit/")
        and not node.path.startswith(
            (
                "tests/unit/workflows/temporal/",
                "tests/unit/api/",
                "tests/unit/api_service/",
            )
        )
        and "unit_fast" in markers
    ):
        result.add("unit-fast")
    if (
        node.path.startswith("tests/unit/")
        and "slow" in markers
        and "integration" not in markers
    ):
        result.add("unit-slow")
    if (
        node.path.startswith(
            ("tests/unit/api/", "tests/unit/api_service/", "tests/component/api/")
        )
        and "component" in markers
        and not markers & {"temporal_boundary", "slow"}
    ):
        result.add("api-component")
    if (
        node.path.startswith("tests/unit/workflows/temporal/")
        and "temporal_boundary" in markers
        and "slow" not in markers
    ):
        result.add("temporal-boundary")
    if node.path.startswith(RELIABILITY_PREFIX) and "reliability_journey" in markers:
        result.add(RELIABILITY_MATRIX_OWNER)
    if "integration_ci" in markers or node.nodeid in HERMETIC_PHASE_NODES:
        result.add("integration-ci")
    return result


def verify(nodes: list[CollectedNode]) -> list[str]:
    errors: list[str] = []
    for node in nodes:
        markers = node.markers
        if "unit_fast" in markers and markers & {
            "component",
            "temporal_boundary",
            "slow",
            "provider_verification",
            "requires_credentials",
        }:
            errors.append(
                f"{node.nodeid}: unit_fast conflicts with ownership marker(s)"
            )
        if "integration_ci" in markers and "reliability_journey" in markers:
            errors.append(
                f"{node.nodeid}: integration_ci conflicts with reliability_journey"
            )
        if not _eligible(node):
            continue
        if _external(node):
            errors.append(
                f"{node.nodeid}: external-resource test is not listed in "
                "OPERATOR_RUN_SUITES with the gate that runs it"
            )
            continue
        node_owners = owners(node)
        if not node_owners:
            errors.append(f"{node.nodeid}: no CI owner")
        elif len(node_owners) > 1:
            errors.append(
                f"{node.nodeid}: multiple CI owners: {', '.join(sorted(node_owners))}"
            )
    return errors


def verify_operator_run_suites(nodes: list[CollectedNode]) -> list[str]:
    """A listed suite must still exist and still need its external resource."""
    listed = {node.path for node in nodes if not _eligible(node)}
    return [
        f"{path}: listed in OPERATOR_RUN_SUITES but collects no "
        "external-resource test; remove the entry"
        for path in sorted(set(OPERATOR_RUN_SUITES) - listed)
    ]


def verify_audited_test_domains(
    nodes: list[CollectedNode], *, repo_root: Path = REPO_ROOT
) -> list[str]:
    """Shadow the narrow test-only map against real collection and consumers."""
    domain_modules = {
        path.removesuffix(".py").replace("/", ".")
        for path in AUDITED_HERMETIC_TEST_PATHS
    }
    affected = set(AUDITED_HERMETIC_TEST_PATHS)
    for path in {node.path for node in nodes}:
        tree = ast.parse((repo_root / path).read_text())
        references = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                references.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                references.add(node.module)
                references.update(
                    node.module + "." + alias.name for alias in node.names
                )
        if any(
            ref == module or ref.startswith(module + ".")
            for ref in references
            for module in domain_modules
        ):
            affected.add(path)
    errors = []
    for path in sorted(affected):
        eligible = [node for node in nodes if node.path == path and _eligible(node)]
        if not eligible or any(owners(node) != {"integration-ci"} for node in eligible):
            errors.append(
                f"{path}: audited test-only domain has a missing or different consumer owner; broaden selection before reuse"
            )
    return errors


def collect_group_node_ids(
    group: int,
    *,
    durations_args: list[str],
    prefix: str = RELIABILITY_PREFIX,
    marker: str = RELIABILITY_MARKER_EXPR,
    count: int = RELIABILITY_SHARD_COUNT,
) -> set[str]:
    """Collect one pytest-split group through the actual plugin CLI.

    Uses the same flags as the CI reliability rows. Raises
    PluginUnavailable when pytest-split is not installed; raises
    RuntimeError when collection itself fails (a collection error must never
    silently shrink the corpus).
    """
    argv = [
        sys.executable,
        "-m",
        "pytest",
        prefix,
        "--collect-only",
        "-q",
        "-p",
        "no:cacheprovider",
        "-m",
        marker,
        "--splits",
        str(count),
        "--group",
        str(group),
        "--splitting-algorithm",
        "least_duration",
        *durations_args,
    ]
    proc = _run_collection_command(argv)
    if proc.returncode in (0, 5):
        return {line.strip() for line in proc.stdout.splitlines() if "::" in line}
    combined = proc.stdout + proc.stderr
    if "--splits" in combined and "unrecognized arguments" in combined:
        raise PluginUnavailable(
            "pytest-split is not installed; install the tests extra to run "
            "the physical reliability partition check"
        )
    raise RuntimeError(
        f"reliability group {group} collection failed with exit "
        f"{proc.returncode}:\n{combined[-2000:]}"
    )


def verify_physical_partitions(
    universe: set[str], groups: dict[int, set[str]]
) -> list[str]:
    """Check that group node IDs partition the universe exactly once."""
    errors: list[str] = []
    covered: set[str] = set()
    for group in sorted(groups):
        for nodeid in sorted(groups[group]):
            if nodeid in covered:
                errors.append(f"{nodeid}: selected by multiple reliability groups")
            covered.add(nodeid)
    for nodeid in sorted(universe - covered):
        errors.append(
            f"{nodeid}: missing from every reliability group; "
            "the shard would silently drop this test"
        )
    for nodeid in sorted(covered - universe):
        errors.append(
            f"{nodeid}: selected by a reliability group but absent from the "
            "collected reliability universe"
        )
    return errors


def verify_physical_reliability_partitions(
    nodes: list[CollectedNode],
) -> tuple[list[str], bool]:
    """Collect groups 1-4 via the plugin CLI and check exact-once coverage.

    Returns (errors, skipped): skipped is True only when pytest-split is not
    installed, which warns instead of producing a silently green proof.
    Like the CI reliability rows, it splits without duration hints.
    """
    universe = {
        node.nodeid
        for node in nodes
        if node.path.startswith(RELIABILITY_PREFIX)
        and "reliability_journey" in node.markers
        and not node.markers & PROVIDER_MARKERS
    }
    if not universe:
        return ([], False)
    try:
        groups = {
            group: collect_group_node_ids(group, durations_args=[])
            for group in SPLIT_GROUP_IDS
        }
    except PluginUnavailable as exc:
        print(f"warning: physical reliability partition check skipped: {exc}")
        return ([], True)
    return (verify_physical_partitions(universe, groups), False)


def verify_physical_hermetic_partitions(
    nodes: list[CollectedNode],
) -> tuple[list[str], bool]:
    """Exercise the same plugin and hints as both hermetic execution rows."""
    from tools.ci.hermetic_shards import durations_args

    universe = {
        node.nodeid
        for node in nodes
        if node.path.startswith("tests/integration/")
        and "integration_ci" in node.markers
    }
    if not universe:
        return [], False
    try:
        groups = {
            group: collect_group_node_ids(
                group,
                durations_args=durations_args(),
                prefix="tests/integration",
                marker="integration_ci",
                count=2,
            )
            for group in (1, 2)
        }
    except PluginUnavailable as exc:
        print(f"warning: physical hermetic partition check skipped: {exc}")
        return [], True
    return verify_physical_partitions(universe, groups), False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--slow-paths", type=Path)
    args = parser.parse_args()
    collector = _Collector()
    result = pytest.main(["tests", "--collect-only", "-q"], plugins=[collector])
    if result != pytest.ExitCode.OK:
        print(f"pytest collection failed with exit code {int(result)}")
        return 2

    errors = verify(collector.nodes)
    errors.extend(verify_operator_run_suites(collector.nodes))
    errors.extend(verify_audited_test_domains(collector.nodes))
    if errors:
        print("Backend test shard ownership verification failed:")
        for error in errors:
            print(f"  - {error}")
        return 1

    physical_errors, skipped = verify_physical_reliability_partitions(collector.nodes)
    if physical_errors:
        print("Reliability physical partition verification failed:")
        for error in physical_errors:
            print(f"  - {error}")
        return 1

    hermetic_errors, hermetic_skipped = verify_physical_hermetic_partitions(
        collector.nodes
    )
    if hermetic_errors:
        print("Hermetic physical partition verification failed:")
        for error in hermetic_errors:
            print(f"  - {error}")
        return 1
    if hermetic_skipped:
        print("Physical hermetic partition check skipped (pytest-split unavailable).")

    eligible_count = sum(_eligible(node) for node in collector.nodes)
    if args.manifest:
        args.manifest.parent.mkdir(parents=True, exist_ok=True)
        args.manifest.write_text(
            json.dumps(
                {
                    "schema": "moonmind.test-ownership/v1",
                    "revision": os.environ.get("MOONMIND_CI_REVISION", ""),
                    "runId": os.environ.get("GITHUB_RUN_ID", ""),
                    "attempt": os.environ.get("GITHUB_RUN_ATTEMPT", ""),
                    "nodes": [
                        {
                            "nodeid": node.nodeid,
                            "path": node.path,
                            "owners": sorted(owners(node)),
                            "eligible": _eligible(node),
                            "markers": sorted(node.markers),
                        }
                        for node in collector.nodes
                    ],
                },
                indent=2,
            )
            + "\n"
        )
    if args.slow_paths:
        args.slow_paths.parent.mkdir(parents=True, exist_ok=True)
        args.slow_paths.write_text(
            "\n".join(
                sorted(
                    {
                        node.path
                        for node in collector.nodes
                        if "unit-slow" in owners(node)
                    }
                )
            )
            + "\n"
        )
    print(
        f"Verified exactly one CI owner for {eligible_count} nodes; "
        f"{len(collector.nodes) - eligible_count} run only in "
        f"{len(OPERATOR_RUN_SUITES)} listed operator-run suites."
    )
    if skipped:
        print(
            "Physical reliability partition check skipped (pytest-split unavailable)."
        )
    else:
        print(
            "Verified the four pytest-split reliability groups partition "
            "the collected reliability universe exactly once."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
