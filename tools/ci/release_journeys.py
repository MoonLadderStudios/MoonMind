"""Select installed journeys for a release with a known qualified predecessor."""

import json
import os
import re
import subprocess
import sys
from dataclasses import replace

from tools.select_test_suites import emit_outputs, for_phase, select_suites


def runtime_inputs(evidence, revision):
    """Read the installed dependency layers and BuildKit's resolved base images."""
    image = evidence["image"]
    materials = sorted(
        (item["uri"], item["digest"]["sha256"]) for item in evidence["materials"]
    )
    if not any(uri.startswith("pkg:docker/node@") for uri, _ in materials) or not all(
        re.fullmatch(r"[0-9a-f]{64}", digest) for _, digest in materials
    ):
        raise ValueError("missing builder base provenance")
    config = image["config"].copy()
    labels = config["Labels"].copy()
    if (
        image["os"] != "linux"
        or image["architecture"] != "amd64"
        or not re.fullmatch(r"[0-9a-f]{40}", revision)
        or labels.pop("org.opencontainers.image.revision", "") != revision
    ):
        raise ValueError("image platform or source revision differs")
    labels.pop("org.opencontainers.image.version", None)
    config["Labels"] = labels
    layers = image["rootfs"]["diff_ids"]
    instructions = [
        entry["created_by"]
        for entry in image["history"]
        if not entry.get("empty_layer")
    ]
    # The first project input follows OS and Python dependencies, Node and
    # the retained vendor CLI installation in api_service/Dockerfile.
    boundary = "COPY pyproject.toml /app/pyproject.toml # buildkit"
    if (
        len(instructions) != len(layers)
        or instructions.count(boundary) != 1
        or not all(re.fullmatch(r"sha256:[0-9a-f]{64}", layer) for layer in layers)
    ):
        raise ValueError("unknown image layer layout")
    first_copy = instructions.index(boundary)
    if first_copy == 0:
        raise ValueError("missing runtime dependency layers")
    return config, layers[:first_copy], materials


def inspect(ref):
    if not re.fullmatch(r"[a-z0-9][a-z0-9./_-]*@sha256:[0-9a-f]{64}", ref):
        raise ValueError("missing immutable release manifest")
    render = (
        '{"image":{{json (index .Image "linux/amd64")}},'
        '"materials":{{json (index .Provenance "linux/amd64").SLSA.buildDefinition.resolvedDependencies}}}'
    )
    result = subprocess.run(
        [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            ref,
            "--format",
            render,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=45,
    )
    return json.loads(result.stdout)


def select(paths, previous, candidate, base_sha, head_sha, read=inspect):
    selection = select_suites(paths)
    # Every installed journey exercises the dashboard. When path selection
    # already requires every row, registry inspection cannot save any work.
    if selection.frontend_static:
        selection = select_suites([])
    elif not (
        selection.integration_controller_journey
        and selection.integration_upgrade_journey
    ):
        try:
            prior = runtime_inputs(read(previous), base_sha)
            current = runtime_inputs(read(candidate), head_sha)
            if prior != current:
                raise ValueError("shared runtime inputs changed")
        except (
            AttributeError,
            KeyError,
            TypeError,
            ValueError,
            OSError,
            subprocess.SubprocessError,
        ) as error:
            print(f"Full installed journeys: {error}", file=sys.stderr)
            selection = select_suites([])
    return for_phase(
        replace(selection, integration_fresh_journey=True, exact_artifact=True),
        "artifact",
    )


if __name__ == "__main__":
    emit_outputs(
        select(
            sys.stdin,
            os.environ["RELEASE_IMAGE"],
            os.environ["QUALIFICATION_IMAGE"],
            os.environ["RELEASE_BASE"],
            os.environ["GITHUB_SHA"],
        )
    )
