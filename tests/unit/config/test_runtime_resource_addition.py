"""Scoped resource package diff before any mutation."""

import json

import pytest

from api_service.services.registry_authorization import PrivateImageAuthorizationPolicy
from moonmind.config.runtime_resources_install import plan_private_image_addition
from moonmind.schemas.container_job_models import OwnerIdentity

IMAGE = "ghcr.io/example/preparer@sha256:" + "a" * 64
SOURCE = {
    "sourceRef": "new-image",
    "image": IMAGE,
    "registryCredentialRef": "db://registry",
}
OWNER = OwnerIdentity(principalId="operator", principalType="user")
POLICY = PrivateImageAuthorizationPolicy.model_validate(
    {
        "grants": [
            {
                "credentialRef": "db://registry",
                "registry": "ghcr.io",
                "repositories": ["example/preparer"],
                "principals": ["user:operator"],
                "digests": ["sha256:" + "a" * 64],
            }
        ]
    }
)


def test_valid_addition_is_read_only_and_preserves_existing(tmp_path):
    old = {
        "schemaVersion": 1,
        "imageSources": [{"sourceRef": "old", "image": "alpine:3"}],
        "environment": {"LORE_PROJECT": "existing"},
    }
    base = tmp_path / "base.json"
    base.write_text(json.dumps(old))
    proposed = tmp_path / "new.json"
    proposed.write_text(
        json.dumps(
            {
                **old,
                "imageSources": [*old["imageSources"], SOURCE],
                "environment": {**old["environment"], "PROJECT_IMAGE": "new-image"},
            }
        )
    )
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    plan = plan_private_image_addition(
        base, proposed, owner=OWNER, policy=POLICY, session_key="PROJECT_IMAGE"
    )
    assert plan.source_ref == "new-image"
    assert plan.image == IMAGE
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_rejects_removed_source_or_unadmitted_digest(tmp_path):
    base = tmp_path / "base.json"
    base.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "imageSources": [{"sourceRef": "old", "image": "alpine:3"}],
            }
        )
    )
    proposed = tmp_path / "new.json"
    for sources in (
        [SOURCE],
        [
            {"sourceRef": "old", "image": "alpine:3"},
            {**SOURCE, "image": IMAGE.replace("a" * 64, "b" * 64)},
        ],
    ):
        proposed.write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "imageSources": sources,
                    "environment": {"PROJECT_IMAGE": "new-image"},
                }
            )
        )
        with pytest.raises(ValueError):
            plan_private_image_addition(
                base, proposed, owner=OWNER, policy=POLICY, session_key="PROJECT_IMAGE"
            )


def test_already_installed_exact_package_is_noop(tmp_path):
    base = tmp_path / "base.json"
    base.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "imageSources": [SOURCE],
                "environment": {"PROJECT_IMAGE": "new-image"},
            }
        )
    )
    plan = plan_private_image_addition(
        base, base, owner=OWNER, policy=POLICY, session_key="PROJECT_IMAGE"
    )
    assert plan.package_consumers == ()


def test_stage_only_retains_without_changing_activation_pointer(tmp_path):
    from moonmind.config.runtime_resources_install import install_runtime_resources

    root = tmp_path / "deployment"
    root.mkdir()
    old = tmp_path / "old.json"
    old.write_text(json.dumps({"schemaVersion": 1}))
    installed = install_runtime_resources(old, root)
    activation = installed.parents[2] / "activation.env"
    original = activation.read_bytes()
    new = tmp_path / "new.json"
    new.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "imageSources": [SOURCE],
                "environment": {"PROJECT_IMAGE": "new-image"},
            }
        )
    )
    staged = install_runtime_resources(new, root, activate=False)
    assert staged.is_file() and staged != installed
    assert activation.read_bytes() == original
    from moonmind.config.runtime_resources_activation import pointer, switch

    package_root = staged.parents[2]
    old_digest, new_digest = installed.parent.name, staged.parent.name
    switch(package_root, old_digest, new_digest)
    assert pointer(package_root) == new_digest
    switch(package_root, old_digest, new_digest)
    with pytest.raises(ValueError):
        switch(package_root, "f" * 64, old_digest)
    assert pointer(package_root) == new_digest
    switch(package_root, new_digest, old_digest)
    assert activation.read_bytes() == original
