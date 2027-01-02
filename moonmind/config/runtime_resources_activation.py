"""Small app-side helper called by its owning deployment controller.

The read-only probe executes inside the installed API and worker, using their
own policy and Temporal configuration. The pointer switch runs in the exact
installed app image with only the observed package bind, no network or secrets.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from pathlib import Path

from api_service.services.registry_authorization import (
    load_default_authorization_policy,
)
from moonmind.config.runtime_resources_install import (
    _atomic_write,
    _package_digest,
    plan_private_image_addition,
)
from moonmind.schemas.container_job_models import OwnerIdentity

ROOT = Path("/run/moonmind/runtime-resources")
KEY = "MOONMIND_RUNTIME_RESOURCES_DIGEST"


def retained_manifest(root: Path, digest: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("Invalid package identity")
    package = root / "packages" / digest
    if any(path.is_symlink() for path in (root, root / "packages", package)):
        raise ValueError("Linked resource package")
    if not package.is_dir() or _package_digest(package) != digest:
        raise ValueError("Missing or changed retained resource package")
    return package / "resources.json"


def pointer(root: Path) -> str:
    path = root / "activation.env"
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing or linked activation pointer")
    raw = path.read_text(encoding="utf-8")
    match = re.fullmatch(rf"{KEY}=([a-f0-9]{{64}})\n", raw)
    if not match:
        raise ValueError("Invalid activation pointer")
    return match.group(1)


def switch(root: Path, current: str, target: str) -> None:
    retained_manifest(root, current)
    retained_manifest(root, target)
    observed = pointer(root)
    if observed == target:
        return
    if observed != current:
        raise ValueError("Activation pointer changed after admission")
    path = root / "activation.env"
    previous = path.stat()
    _atomic_write(path, f"{KEY}={target}\n")
    os.chmod(path, previous.st_mode & 0o777)
    if os.geteuid() == 0:
        os.chown(path, previous.st_uid, previous.st_gid)
    if pointer(root) != target:
        raise ValueError("Activation pointer could not be verified")


async def is_idle() -> bool:
    from moonmind.config.settings import settings
    from moonmind.workflows.temporal.client import get_temporal_client

    async with asyncio.timeout(20):
        client = await get_temporal_client(
            settings.temporal.address, settings.temporal.namespace
        )
        async for _ in client.list_workflows('ExecutionStatus="Running"'):
            return False
    return True


def probe(
    current: str, target: str, key: str, principal_type: str, principal_id: str
) -> dict:
    if os.environ.get("MOONMIND_RUNTIME_RESOURCES_FILE", "").strip():
        raise ValueError("Explicit resource-file overrides cannot be activated")
    loaded = os.environ.get(KEY, "")
    if loaded not in (current, target):
        raise ValueError("Running service has an unexpected package identity")
    old = retained_manifest(ROOT, current)
    new = retained_manifest(ROOT, target)
    result = plan_private_image_addition(
        old,
        new,
        owner=OwnerIdentity(principalId=principal_id, principalType=principal_type),
        policy=load_default_authorization_policy(),
        session_key=key,
        deployment_env=os.environ,
    )
    return {
        "activeDigest": loaded,
        "pointerDigest": pointer(ROOT),
        "sourceRef": result.source_ref,
        "image": result.image,
        "idle": asyncio.run(is_idle()),
    }


def main() -> int:
    try:
        action, *args = sys.argv[1:]
        if action == "probe" and len(args) == 5:
            result = probe(*args)
        elif action == "switch" and len(args) == 2:
            switch(ROOT, *args)
            result = {"pointerDigest": pointer(ROOT)}
        else:
            raise ValueError("Unsupported activation helper request")
    except Exception:  # noqa: BLE001 - never expose configuration or credentials
        # Neither configuration nor authorization failures echo their inputs.
        print("Resource activation preflight or pointer switch failed", file=sys.stderr)
        return 1
    print("MOONMIND_RESOURCE_ACTIVATION=" + json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
