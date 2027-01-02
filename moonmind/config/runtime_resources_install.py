"""Install a deployment-owned resource package with recoverable build inputs."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

from api_service.services.registry_authorization import (
    PrivateImageAuthorizationPolicy,
    PrivateImageAuthorizationService,
)
from moonmind.config.container_backend_settings import (
    LocalImageRecipe,
    resolve_container_backend_settings,
)
from moonmind.config.runtime_resources import load_runtime_resources
from moonmind.schemas.container_job_models import (
    OwnerIdentity,
    normalize_image_reference,
)


def _copy_context(source: Path, target: Path) -> None:
    """Copy a self-contained build context; never follow external links."""
    for entry in source.rglob("*"):
        if entry.is_symlink() or not (entry.is_file() or entry.is_dir()):
            raise ValueError(
                "Resource build contexts must contain ordinary files and directories."
            )
    shutil.copytree(source, target, copy_function=shutil.copy2)


def _package_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("Installed resource package contains a linked path.")
        metadata = json.dumps(
            [
                path.relative_to(root).as_posix(),
                path.stat().st_mode & 0o777,
                "directory" if path.is_dir() else "file",
            ]
        ).encode()
        digest.update(len(metadata).to_bytes(8, "big"))
        digest.update(metadata)
        if path.is_file():
            contents = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    contents.update(chunk)
            digest.update(contents.digest())
    return digest.hexdigest()


def _atomic_write(path: Path, contents: str) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=".resources-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def install_runtime_resources(
    source: Path, project_dir: Path, *, activate: bool = True
) -> Path:
    """Atomically select installed resources, retaining every previous package.

    The stable mount root is never renamed. API and worker bind mounts see the
    same new file, and a build already using an older package keeps its inputs.
    No image, network, container, or upstream service is mutated by installation.
    """
    source = source.resolve(strict=True)
    manifest = source / "resources.json" if source.is_dir() else source
    resources = load_runtime_resources(
        {"MOONMIND_RUNTIME_RESOURCES_FILE": str(manifest)}
    )
    settings = resolve_container_backend_settings(
        {"MOONMIND_RUNTIME_RESOURCES_FILE": str(manifest)}
    )
    if not project_dir.resolve(strict=True).is_dir():
        raise ValueError("The deployment project directory is unavailable.")
    setting = "MOONMIND_RUNTIME_RESOURCES_DIRECTORY"
    configured = (
        os.environ[setting]
        if setting in os.environ
        else dotenv_values(project_dir / ".env").get(setting)
    )
    destination = project_dir.resolve() / (configured or "deploy/runtime-resources")
    destination = destination.expanduser().absolute()
    # Installed data is deployment authority; do not redirect it through links.
    for path in (destination.parent, destination, destination / "packages"):
        if path.is_symlink():
            raise ValueError("The deployment resource directory must not be linked.")
    packages = destination / "packages"
    packages.mkdir(parents=True, exist_ok=True)
    # Parse again from the admitted file so absent optional envelope fields keep
    # their ordinary defaults; the loader rejected duplicate/unknown fields.
    payload = {
        "schemaVersion": 1,
        "imageSources": [dict(row) for row in resources.image_sources],
        "cacheSources": list(resources.cache_sources),
        "serviceConnections": list(resources.service_connections),
        "environment": dict(resources.environment),
    }
    with tempfile.TemporaryDirectory(prefix=".install-", dir=packages) as temporary:
        staged = Path(temporary) / "package"
        staged.mkdir()
        for index, row in enumerate(payload["imageSources"]):
            recipe = settings.image_source(row["sourceRef"])
            if isinstance(recipe, LocalImageRecipe):
                if destination.is_relative_to(recipe.context_root):
                    raise ValueError(
                        "Resource build context must not contain its installation directory."
                    )
                relative = f"contexts/{index}"
                _copy_context(recipe.context_root, staged / relative)
                row["build"] = {**row["build"], "context": relative}
        staged_manifest = staged / "resources.json"
        staged_manifest.write_text(
            json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8"
        )
        resolve_container_backend_settings(
            {"MOONMIND_RUNTIME_RESOURCES_FILE": str(staged_manifest)}
        )
        identity = _package_digest(staged)
        retained = packages / identity
        if retained.exists():
            if retained.is_symlink() or _package_digest(retained) != identity:
                raise ValueError(
                    "An installed resource package failed its integrity check."
                )
        else:
            try:
                staged.rename(retained)
            except FileExistsError:
                if retained.is_symlink() or _package_digest(retained) != identity:
                    raise ValueError(
                        "Concurrent resource installation failed its integrity check."
                    ) from None
        # Compose incorporates this identity in API/worker service configuration.
        # Its normal changed-service apply activates the same immutable package
        # in both processes. A process without that activation identity cannot
        # first-read a staged package before the controller recreates it.
        if activate:
            _atomic_write(
                destination / "activation.env",
                f"MOONMIND_RUNTIME_RESOURCES_DIGEST={identity}\n",
            )
    return retained / "resources.json"


@dataclass(frozen=True)
class PrivateImageAdditionPlan:
    source_ref: str
    image: str
    session_key: str
    # These are the declared package consumers; the controller still has to
    # compare the actual rendered/live services.
    package_consumers: tuple[str, ...]


def plan_private_image_addition(
    installed: Path,
    proposed: Path,
    *,
    owner: OwnerIdentity,
    policy: PrivateImageAuthorizationPolicy,
    session_key: str,
    deployment_env: Mapping[str, str] | None = None,
) -> PrivateImageAdditionPlan:
    """Validate the package diff without installation or credential resolution.

    Both manifests and the registry policy must come from the deployment
    owner. A plan is evidence of configuration compatibility, not authorization
    to activate or proof that a remote registry can supply the image. The
    controller must independently establish the installed identity and idle
    state at apply time.
    """
    from moonmind.config.container_backend_settings import RegistryImageSource

    def snapshot(path: Path):
        env = {**(deployment_env or {}), "MOONMIND_RUNTIME_RESOURCES_FILE": str(path)}
        return load_runtime_resources(env), resolve_container_backend_settings(env)

    old, old_settings = snapshot(installed)
    new, new_settings = snapshot(proposed)
    old_sources = {row["sourceRef"]: row for row in old.image_sources}
    new_sources = {row["sourceRef"]: row for row in new.image_sources}
    additions = new_sources.keys() - old_sources.keys()
    ref = new.environment.get(session_key)
    already_installed = (
        not additions and ref in old_sources and old.environment == new.environment
    )
    if (
        not already_installed
        and additions != {ref}
        or any(new_sources.get(k) != v for k, v in old_sources.items())
        or old.cache_sources != new.cache_sources
        or old.service_connections != new.service_connections
    ):
        raise ValueError(
            "The proposed package must preserve all existing resources and add exactly one image source."
        )
    projected_keys = (
        (deployment_env or {})
        .get("MOONMIND_MANAGED_SESSION_NON_SECRET_ENV_KEYS", "")
        .split(",")
    )
    if session_key in {key.strip() for key in projected_keys}:
        raise ValueError("The session reference is shadowed by a deployment setting.")
    if not already_installed and (
        session_key in old.environment
        or new.environment != {**old.environment, session_key: ref}
    ):
        raise ValueError(
            "The proposed package must preserve existing session settings and add only the new source reference."
        )
    for key in old_sources:
        old_recipe = old_settings.image_source(key)
        new_recipe = new_settings.image_source(key)
        if isinstance(old_recipe, LocalImageRecipe):
            if not isinstance(new_recipe, LocalImageRecipe) or _package_digest(
                old_recipe.context_root
            ) != _package_digest(new_recipe.context_root):
                raise ValueError("An existing local image context changed.")
    source = new_settings.image_source(ref)
    declaration = new_sources[ref]
    if (
        not isinstance(source, RegistryImageSource)
        or source.image != declaration["image"]
        or source.registry_credential_ref != declaration.get("registryCredentialRef")
    ):
        raise ValueError("The additive image is not the effective registry source.")
    if not already_installed and any(
        item.source_ref == ref for item in old_settings.image_sources
    ):
        raise ValueError(
            "The source reference already exists in deployment configuration."
        )
    normalized = normalize_image_reference(source.image)
    if normalized.digest is None or not source.registry_credential_ref:
        raise ValueError(
            "A private source requires an immutable digest and registry credential reference."
        )
    authorization = PrivateImageAuthorizationService(policy).authorize_reference(
        owner=owner,
        image=source.image,
        credential_ref=source.registry_credential_ref,
    )
    if not authorization.authorized:
        raise ValueError(
            "The existing registry grant does not admit the requested image."
        )
    return PrivateImageAdditionPlan(
        ref,
        source.image,
        session_key,
        () if already_installed else ("api", "temporal-worker-agent-runtime"),
    )
