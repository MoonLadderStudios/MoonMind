import pytest

from tools.ci import release_journeys


def image(revision):
    layers = [
        "RUN install dependencies",
        "COPY pyproject.toml /app/pyproject.toml # buildkit",
    ]
    return {
        "materials": [
            {"uri": "pkg:docker/node@26-bookworm", "digest": {"sha256": "c" * 64}}
        ],
        "image": {
            "os": "linux",
            "architecture": "amd64",
            "rootfs": {"diff_ids": ["sha256:" + c * 64 for c in "12"]},
            "history": [{"created_by": item} for item in layers],
            "config": {
                "Cmd": ["/app/api_service/entrypoint.sh"],
                "Labels": {
                    "org.opencontainers.image.revision": revision,
                    "org.opencontainers.image.version": revision[:6],
                },
            },
        },
    }


BASE = "a" * 40
HEAD = "b" * 40


def test_known_release_runs_owned_journeys_and_the_exact_candidate():
    candidate = image(HEAD)
    candidate["image"]["rootfs"]["diff_ids"][-1] = "sha256:" + "3" * 64
    paths = [
        "tools/single_user_journey_cutover.py",
        "api_service/api/routers/example.py",
    ]
    selected = release_journeys.select(
        paths, image(BASE), candidate, BASE, HEAD, read=lambda data: data
    )
    assert selected.exact_artifact and selected.integration_upgrade_journey
    assert selected.integration_fresh_journey
    assert not selected.integration_controller_journey


@pytest.mark.parametrize(
    "drift", ["runtime", "builder", "config", "layout", "source", "arch", "metadata"]
)
def test_unknown_or_different_runtime_runs_all_installed_journeys(drift):
    evidence = image(HEAD)
    candidate = evidence["image"]
    if drift == "runtime":
        candidate["rootfs"]["diff_ids"][0] = "sha256:" + "3" * 64
    elif drift == "builder":
        evidence["materials"][0]["digest"]["sha256"] = "e" * 64
    elif drift == "config":
        candidate["config"]["Cmd"] = ["/new-entrypoint"]
    elif drift == "layout":
        candidate["history"][-1]["created_by"] = "RUN another installer"
    elif drift == "source":
        candidate["config"]["Labels"]["org.opencontainers.image.revision"] = BASE
    elif drift == "arch":
        candidate["architecture"] = "arm64"
    elif drift == "metadata":
        candidate["history"] = []
    selected = release_journeys.select(
        ["docs/Guide.md"], image(BASE), evidence, BASE, HEAD, read=lambda data: data
    )
    assert selected.integration_fresh_journey and selected.integration_upgrade_journey
    assert selected.integration_controller_journey and selected.exact_artifact


@pytest.mark.parametrize("path", ["frontend/src/components/button.tsx", "tools/ci/release_journeys.py"])
def test_dashboard_or_journey_selector_changes_keep_all_installed_journeys(path):
    selected = release_journeys.select(
        [path],
        image(BASE),
        image(HEAD),
        BASE,
        HEAD,
        read=lambda _: pytest.fail("full selection needs no lookup"),
    )
    assert selected.integration_fresh_journey and selected.integration_upgrade_journey
    assert selected.integration_controller_journey and selected.exact_artifact
