from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

import pytest

from tools import verify_test_shard_ownership
from tools.verify_test_shard_ownership import (
    CONTROLLER_JOURNEY_PATHS,
    OPERATOR_RUN_SUITES,
    RELIABILITY_MATRIX_OWNER,
    RELIABILITY_SHARD_NAMES,
    CollectedNode,
    PluginUnavailable,
    collect_group_node_ids,
    controller_journey_paths,
    hermetic_phase_nodes,
    owners,
    verify,
    verify_physical_partitions,
    verify_physical_hermetic_partitions,
    verify_physical_reliability_partitions,
    verify_audited_test_domains,
    verify_operator_run_suites,
)
from tools.verify_test_shard_ownership import (
    _run_collection_command as _real_run_collection_command,
)


def _node(path: str, *markers: str) -> CollectedNode:
    return CollectedNode(path, path, frozenset(markers))


def test_test_only_domain_map_is_checked_against_real_consumer_ownership(tmp_path):
    from tools.select_test_suites import AUDITED_HERMETIC_TEST_PATHS

    nodes = []
    for path in AUDITED_HERMETIC_TEST_PATHS:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def helper(): pass\n")
        nodes.append(_node(path, "integration_ci"))
    assert verify_audited_test_domains(nodes, repo_root=tmp_path) == []
    consumer = "tests/unit/test_new_consumer.py"
    (tmp_path / consumer).parent.mkdir(parents=True)
    (tmp_path / consumer).write_text(
        "from tests.integration.omnigent.test_generic_bound_native_chat import helper\n"
    )
    nodes.append(_node(consumer, "unit_fast"))
    assert any(
        consumer in error
        for error in verify_audited_test_domains(nodes, repo_root=tmp_path)
    )


def test_each_backend_shard_has_one_owner() -> None:
    nodes = [
        _node("tests/unit/services/test_a.py", "unit_fast"),
        _node("tests/unit/api/test_a.py", "component"),
        _node("tests/unit/workflows/temporal/test_a.py", "temporal_boundary"),
        _node("tests/unit/api/routers/test_agent_runs.py", "component", "slow"),
        _node("tests/integration/reliability/test_a.py", "reliability_journey"),
        _node("tests/integration/api/test_a.py", "integration", "integration_ci"),
    ]

    assert verify(nodes) == []
    assert owners(nodes[3]) == {"unit-slow"}
    # Reliability nodes share one logical owner (the matrix job). Physical
    # exact-once across groups 1-4 is proven through the actual
    # pytest-split CLI, not through a static per-file mapping.
    assert owners(nodes[4]) == {RELIABILITY_MATRIX_OWNER}
    assert len(RELIABILITY_SHARD_NAMES) == 4


def test_parameterized_and_new_reliability_cases_keep_the_matrix_owner() -> None:
    """Parameterized expansions of one file and newly added files stay on
    the matrix owner. Duration history only balances load: it never moves a
    case off the corpus or skips it."""
    first = CollectedNode(
        nodeid="tests/integration/reliability/test_a.py::test_x[param-1]",
        path="tests/integration/reliability/test_a.py",
        markers=frozenset({"reliability_journey"}),
    )
    second = CollectedNode(
        nodeid="tests/integration/reliability/test_a.py::test_x[param-2]",
        path="tests/integration/reliability/test_a.py",
        markers=frozenset({"reliability_journey"}),
    )
    assert owners(first) == owners(second) == {RELIABILITY_MATRIX_OWNER}
    assert verify([first, second]) == []

    fresh = _node(
        "tests/integration/reliability/test_brand_new_4377.py",
        "reliability_journey",
    )
    assert owners(fresh) == {RELIABILITY_MATRIX_OWNER}
    assert verify([fresh]) == []


def test_verifier_reports_missing_duplicate_and_marker_conflicts() -> None:
    errors = verify(
        [
            _node("tests/unit/test_missing.py"),
            _node("tests/unit/test_conflict.py", "unit_fast", "slow"),
            _node(
                "tests/integration/reliability/test_overlap.py",
                "integration_ci",
                "reliability_journey",
            ),
        ]
    )

    assert any("no CI owner" in error for error in errors)
    assert any("unit_fast conflicts" in error for error in errors)
    assert any("multiple CI owners" in error for error in errors)
    assert any("integration_ci conflicts" in error for error in errors)


@pytest.mark.parametrize(
    "markers", [(), ("integration",), ("integration", "temporal_boundary")]
)
def test_integration_test_without_execution_owner_is_reported(markers) -> None:
    node = _node("tests/integration/test_recovery.py", *markers)

    assert verify([node]) == [f"{node.nodeid}: no CI owner"]


@pytest.mark.parametrize(
    "path",
    [
        "tests/contract/test_api.py",
        "tests/api_service/test_assets.py",
        "tests/test_root_level.py",
        "tests/provider/test_recorded_fixture.py",
    ],
)
def test_test_outside_the_collected_roots_has_no_ci_owner(path) -> None:
    node = _node(path)

    assert verify([node]) == [f"{node.nodeid}: no CI owner"]


@pytest.mark.parametrize(
    "provider_marker",
    [
        "provider_verification",
        "requires_credentials",
        "requires_gpu",
        "requires_deployment",
    ],
)
def test_external_resource_test_needs_a_listed_operator_run_gate(
    provider_marker,
) -> None:
    listed = _node(
        "tests/integration/security/test_restricted_egress_live.py", provider_marker
    )
    unlisted = _node("tests/provider/acme/test_live.py", provider_marker)

    assert listed.path in OPERATOR_RUN_SUITES
    assert verify([listed]) == []
    assert verify([unlisted]) == [
        f"{unlisted.nodeid}: external-resource test is not listed in "
        "OPERATOR_RUN_SUITES with the gate that runs it"
    ]


def test_listed_operator_run_suite_must_still_collect_an_external_test() -> None:
    nodes = [_node(path, "requires_credentials") for path in OPERATOR_RUN_SUITES]
    assert verify_operator_run_suites(nodes) == []

    stale = "tests/provider/github/test_github_issue_lifecycle_4186_provider.py"
    errors = verify_operator_run_suites(
        [*(node for node in nodes if node.path != stale), _node(stale)]
    )
    assert errors == [
        f"{stale}: listed in OPERATOR_RUN_SUITES but collects no "
        "external-resource test; remove the entry"
    ]


def test_cli_collects_the_whole_tests_tree(monkeypatch, capsys) -> None:
    collected_args = []

    def collect(args, plugins):
        collected_args.append(args)
        plugins[0].nodes = [_node("tests/contract/test_api.py")]
        return pytest.ExitCode.OK

    monkeypatch.setattr(verify_test_shard_ownership.pytest, "main", collect)
    monkeypatch.setattr(
        verify_test_shard_ownership, "verify_audited_test_domains", lambda nodes: []
    )
    monkeypatch.setattr("sys.argv", ["verify_test_shard_ownership.py"])

    assert verify_test_shard_ownership.main() == 1
    assert collected_args[0][0] == "tests"
    assert "tests/contract/test_api.py: no CI owner" in capsys.readouterr().out


def test_host_owned_integration_nodes_have_their_actual_runner_owner() -> None:
    nodes = [_node(path, "integration") for path in CONTROLLER_JOURNEY_PATHS]
    assert nodes, "controller runner must actually select its integration tests"
    assert all(owners(node) == {"integration-controller-journey"} for node in nodes)
    exact = CollectedNode(
        nodeid=(
            "tests/integration/omnigent/test_exact_docker_n_way_concurrency.py::"
            "test_exact_host_replacement_resumes_same_session_without_provider_input"
        ),
        path="tests/integration/omnigent/test_exact_docker_n_way_concurrency.py",
        markers=frozenset({"integration"}),
    )
    assert owners(exact) == {"omnigent-exact-artifact"}
    assert verify([*nodes, exact]) == []
    assert verify([_node("tests/integration/host_update/test_new.py", "integration")])


@pytest.mark.parametrize(
    "name",
    [
        "test_seed_migrated_saved_inputs",
        "test_retrieve_migrated_saved_inputs_after_restart",
    ],
)
def test_hermetic_restart_phases_keep_the_actual_runner_owner(name) -> None:
    path = "tests/integration/temporal/test_storage_restart.py"
    node = CollectedNode(f"{path}::{name}", path, frozenset({"integration", "asyncio"}))
    assert owners(node) == {"integration-ci"}
    assert verify([node]) == []


def test_hermetic_phase_selection_follows_the_executable_wrapper(tmp_path) -> None:
    script = tmp_path / "integration.sh"
    script.write_text("""# pytest tests/integration/test_comment.py::test_unused
run_phase "" "${pipeline_compose[@]}" run --rm pytest bash -lc \\
  "pytest -q tests/integration/test_changed.py::test_seed --timeout 90"
echo "tests/integration/test_echo.py::test_unused"
""")
    assert hermetic_phase_nodes(script) == {
        "tests/integration/test_changed.py::test_seed"
    }


def test_controller_selection_follows_the_executable_workflow_command(tmp_path) -> None:
    workflow = tmp_path / "workflow.yml"
    workflow.write_text("""jobs:
  integration-ci:
    steps:
      - if: matrix.suite == 'controller-journey'
        run: |
          # The controller's helper uses an unrelated heredoc.
          python - <<'PY'
          print("an unrelated string with an apostrophe's context")
          PY
          "$journal_test_env/bin/python" -m pytest --confcutdir=tests/integration/host_update \\
            tests/integration/host_update/test_changed.py -q # controller's fixtures
      - run: |
          # unrelated runner's unmatched quote: '
          python - <<'PY'
          print("this isn't a pytest command")
          PY
""")

    assert controller_journey_paths(workflow) == {
        "tests/integration/host_update/test_changed.py"
    }


def test_malformed_controller_pytest_command_fails_usefully(tmp_path) -> None:
    workflow = tmp_path / "workflow.yml"
    workflow.write_text("""jobs:
  integration-ci:
    steps:
      - if: matrix.suite == 'controller-journey'
        run: python -m pytest 'unterminated
""")
    with pytest.raises(ValueError, match="Malformed controller pytest command"):
        controller_journey_paths(workflow)


def _reliability_nodes() -> list[CollectedNode]:
    return [
        CollectedNode(
            nodeid=f"tests/integration/reliability/test_a.py::test_{name}",
            path="tests/integration/reliability/test_a.py",
            markers=frozenset({"reliability_journey"}),
        )
        for name in ("one", "two", "three", "four")
    ]


def _groups_for(nodes: list[CollectedNode]) -> dict[int, set[str]]:
    universe = [node.nodeid for node in nodes]
    return {
        1: set(universe[:2]),
        2: set(universe[2:3]),
        3: set(universe[3:]),
        4: set(),
    }


def test_physical_groups_must_cover_the_universe_exactly_once() -> None:
    nodes = _reliability_nodes()
    universe = {node.nodeid for node in nodes}
    assert verify_physical_partitions(universe, _groups_for(nodes)) == []


def test_physical_groups_report_a_dropped_node() -> None:
    """Negative control: a node missing from every group fails the owning
    coverage check instead of silently dropping a test."""
    nodes = _reliability_nodes()
    universe = {node.nodeid for node in nodes}
    groups = _groups_for(nodes)
    dropped = next(iter(groups[1]))
    groups[1].discard(dropped)
    errors = verify_physical_partitions(universe, groups)
    assert any(dropped in error and "missing" in error for error in errors)


def test_physical_groups_report_a_duplicated_node() -> None:
    """Negative control: a node selected by two groups fails instead of
    running (and mutating hermetic state) twice."""
    nodes = _reliability_nodes()
    universe = {node.nodeid for node in nodes}
    groups = _groups_for(nodes)
    duplicated = next(iter(groups[1]))
    groups[2].add(duplicated)
    errors = verify_physical_partitions(universe, groups)
    assert any(duplicated in error for error in errors)


def test_physical_check_uses_the_plugin_cli_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The verifier exercises the actual pytest-split CLI collection rather
    than copying its algorithm into a second scheduler."""
    seen: list[list[str]] = []

    def fake_run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        group = argv[argv.index("--group") + 1]
        node = f"tests/integration/reliability/test_a.py::test_{group}"
        return subprocess.CompletedProcess(argv, 0, stdout=node + "\n", stderr="")

    monkeypatch.setattr(
        "tools.verify_test_shard_ownership._run_collection_command", fake_run
    )
    nodes = [
        CollectedNode(
            nodeid=f"tests/integration/reliability/test_a.py::test_{group}",
            path="tests/integration/reliability/test_a.py",
            markers=frozenset({"reliability_journey"}),
        )
        for group in ("1", "2", "3", "4")
    ]
    errors, skipped = verify_physical_reliability_partitions(nodes)
    assert errors == []
    assert skipped is False
    assert len(seen) == 4
    for argv in seen:
        assert "--splits" in argv and "4" in argv
        assert "--splitting-algorithm" in argv and "least_duration" in argv
        # Like the CI reliability rows, the reliability split uses no hints.
        assert "--durations-path" not in argv


def test_physical_check_skips_when_the_plugin_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing plugin is a skipped physical check with a warning, never a
    silently green exact-once proof."""

    def fake_run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv, 4, stdout="", stderr="unrecognized arguments: --splits"
        )

    monkeypatch.setattr(
        "tools.verify_test_shard_ownership._run_collection_command", fake_run
    )
    errors, skipped = verify_physical_reliability_partitions(_reliability_nodes())
    assert errors == []
    assert skipped is True


def test_plugin_unavailable_propagates_from_group_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        raise PluginUnavailable("pytest-split is not installed")

    monkeypatch.setattr(
        "tools.verify_test_shard_ownership._run_collection_command", fake_run
    )
    with pytest.raises(PluginUnavailable):
        collect_group_node_ids(1, durations_args=[])


def test_plugin_cli_partitions_a_fixture_directory_exactly_once(
    tmp_path,
) -> None:
    """End-to-end guard through the real plugin CLI on a tiny fixture
    corpus: the union of --group partitions equals the unsharded universe
    and pairwise intersections are empty. Skipped where the plugin is not
    installed (e.g. hermetic local runs); CI installs it via .[tests]."""
    import sys

    (tmp_path / "test_small_a.py").write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('p', ['one', 'two'])\n"
        "def test_alpha(p):\n    pass\n"
        "def test_beta():\n    pass\n"
    )
    base = [sys.executable, "-m", "pytest"]
    argv = base + [
        "--collect-only",
        "-q",
        "--splits",
        "2",
        "--group",
        "1",
        "--splitting-algorithm",
        "least_duration",
        "-p",
        "no:cacheprovider",
    ]
    probe = _real_run_collection_command(base + ["--help"])
    if "--splits" not in (probe.stdout + probe.stderr):
        pytest.skip("pytest-split is not installed")
    groups: dict[int, set[str]] = {}
    for group in (1, 2):
        argv[argv.index("--group") + 1] = str(group)
        proc = _real_run_collection_command(argv, cwd=tmp_path)
        assert proc.returncode in (0, 5), proc.stderr[-500:]
        groups[group] = {
            line.strip() for line in proc.stdout.splitlines() if "::" in line
        }
    universe = set().union(*groups.values())
    assert len(universe) == 3
    assert verify_physical_partitions(universe, groups) == []


def test_plugin_cli_runs_a_history_less_node_exactly_once(tmp_path) -> None:
    """MoonLadderStudios/MoonMind#4366 A2: a collected node absent from the
    durations hints still executes exactly once through the real --group
    collections (plugin fallback, not a skip or duplicate). Skipped where
    pytest-split is not installed; CI installs it via .[tests]."""
    import json
    import sys

    (tmp_path / "test_hist_a.py").write_text(
        "def test_one():\n    pass\ndef test_two():\n    pass\n"
    )
    (tmp_path / "test_brand_new.py").write_text("def test_brand_new():\n    pass\n")
    base = [sys.executable, "-m", "pytest"]
    probe = _real_run_collection_command(base + ["--help"])
    if "--splits" not in (probe.stdout + probe.stderr):
        pytest.skip("pytest-split is not installed")
    # Unsharded universe for this fixture directory.
    proc = _real_run_collection_command(
        base + ["--collect-only", "-q", "-p", "no:cacheprovider"],
        cwd=tmp_path,
    )
    assert proc.returncode in (0, 5), proc.stderr[-500:]
    universe = {line.strip() for line in proc.stdout.splitlines() if "::" in line}
    assert len(universe) == 3
    new_node = next(node for node in universe if "test_brand_new" in node)
    # Hints cover only the pre-existing nodes; the new node has no history.
    hints = {node: 10.0 for node in sorted(universe) if node != new_node}
    durations_path = tmp_path / "durations.json"
    durations_path.write_text(json.dumps(hints), encoding="utf-8")
    groups: dict[int, set[str]] = {}
    for group in (1, 2, 3, 4):
        proc = _real_run_collection_command(
            base
            + [
                "--collect-only",
                "-q",
                "-p",
                "no:cacheprovider",
                "--splits",
                "4",
                "--group",
                str(group),
                "--splitting-algorithm",
                "least_duration",
                "--durations-path",
                str(durations_path),
            ],
            cwd=tmp_path,
        )
        assert proc.returncode in (0, 5), proc.stderr[-500:]
        groups[group] = {
            line.strip() for line in proc.stdout.splitlines() if "::" in line
        }
    assert verify_physical_partitions(universe, groups) == []
    appearances = sum(new_node in nodes for nodes in groups.values())
    assert appearances == 1


def test_plugin_cli_partitions_with_measured_stale_and_missing_hints(tmp_path) -> None:
    """MoonLadderStudios/MoonMind#4629 AC3: with measured unequal hints that
    also name a removed test (stale) and omit a new test (missing), the real
    --group collections still cover every collected node exactly once, and
    the same hints with the expensive cases spread across groups. Skipped
    where pytest-split is not installed; CI installs it via .[tests]."""
    import json
    import sys

    (tmp_path / "test_measured.py").write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('p', ['slow-1', 'slow-2', 'cheap-1', 'cheap-2', 'cheap-3'])\n"
        "def test_case(p):\n    pass\n"
    )
    (tmp_path / "test_added_later.py").write_text("def test_new():\n    pass\n")
    base = [sys.executable, "-m", "pytest"]
    probe = _real_run_collection_command(base + ["--help"])
    if "--splits" not in (probe.stdout + probe.stderr):
        pytest.skip("pytest-split is not installed")
    hints = {
        "test_measured.py::test_case[slow-1]": 125.0,
        "test_measured.py::test_case[slow-2]": 130.0,
        "test_measured.py::test_case[cheap-1]": 0.3,
        "test_measured.py::test_case[cheap-2]": 0.0,
        "test_measured.py::test_case[cheap-3]": 0.2,
        "test_removed.py::test_gone": 400.0,
    }
    durations_path = tmp_path / "durations.json"
    durations_path.write_text(json.dumps(hints), encoding="utf-8")
    proc = _real_run_collection_command(
        base + ["--collect-only", "-q", "-p", "no:cacheprovider"], cwd=tmp_path
    )
    universe = {line.strip() for line in proc.stdout.splitlines() if "::" in line}
    assert len(universe) == 6
    groups: dict[int, set[str]] = {}
    for group in (1, 2, 3, 4):
        proc = _real_run_collection_command(
            base
            + [
                "--collect-only",
                "-q",
                "-p",
                "no:cacheprovider",
                "--splits",
                "4",
                "--group",
                str(group),
                "--splitting-algorithm",
                "least_duration",
                "--durations-path",
                str(durations_path),
            ],
            cwd=tmp_path,
        )
        assert proc.returncode in (0, 5), proc.stderr[-500:]
        groups[group] = {
            line.strip() for line in proc.stdout.splitlines() if "::" in line
        }
    assert verify_physical_partitions(universe, groups) == []
    slow_groups = {
        group for group, nodes in groups.items() for node in nodes if "[slow-" in node
    }
    assert len(slow_groups) == 2, groups
    assert json.loads(durations_path.read_text(encoding="utf-8")) == hints


def test_hermetic_physical_groups_use_exact_marker_universe(monkeypatch):
    nodes = [
        _node("tests/integration/a.py::test_a", "integration_ci"),
        _node("tests/integration/b.py::test_b", "integration_ci"),
    ]
    calls = []

    def collect(group, **kwargs):
        calls.append(kwargs)
        return {nodes[group - 1].nodeid}

    monkeypatch.setattr(
        "tools.verify_test_shard_ownership.collect_group_node_ids", collect
    )
    assert verify_physical_hermetic_partitions(nodes) == ([], False)
    assert len(calls) == 2
    assert all(
        c["prefix"] == "tests/integration"
        and c["marker"] == "integration_ci"
        and c["count"] == 2
        for c in calls
    )
    monkeypatch.setattr(
        "tools.verify_test_shard_ownership.collect_group_node_ids",
        lambda *a, **kw: {nodes[0].nodeid},
    )
    errors, _ = verify_physical_hermetic_partitions(nodes)
    assert any("multiple" in error for error in errors)
    assert any("missing" in error for error in errors)


def test_seed_reader_transport_has_existing_exact_host_owner():
    node = CollectedNode(
        nodeid='tests/integration/omnigent/test_codex_seed_reader_transport.py::test_actual_docker_reader_captures_only_selected_nonsecret_files',
        path='tests/integration/omnigent/test_codex_seed_reader_transport.py',
        markers=frozenset({'integration', 'asyncio'}),
    )
    assert owners(node) == {'omnigent-exact-artifact'}
    assert verify([node]) == []


def test_pytest_split_is_a_test_extra_dependency() -> None:
    """CI installs ``.[tests]``; the hermetic and reliability shards and the
    physical partition checks need pytest-split from that extra, and the
    committed ``poetry.lock`` owns the image install of the same extra."""
    pyproject = tomllib.loads(
        (Path(__file__).resolve().parents[3] / "pyproject.toml").read_text(
            encoding="utf-8"
        )
    )
    entry = pyproject["tool"]["poetry"]["dependencies"]["pytest-split"]
    assert isinstance(entry, dict) and entry.get("optional") is True
    assert "pytest-split" in pyproject["tool"]["poetry"]["extras"]["tests"]
