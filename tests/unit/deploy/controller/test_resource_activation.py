"""Scoped activation uses the existing controller's owner and operation records."""

import json
from io import BytesIO

import pytest
from conftest import load

OLD = "a" * 64
NEW = "b" * 64
IMAGE = "ghcr.io/example/moonmind@sha256:" + "c" * 64


class FakeActivation:
    old, new = OLD, NEW

    def __init__(self, mod):
        self.mod = mod
        self.pointer = OLD
        self.processes = [OLD, OLD]
        self.active = False
        self.fail_once = False
        self.fail_readback = False
        self.actions = []

    def config(self):
        return "same-config"

    def observe(self, **kwargs):
        if self.active and kwargs.get("require_idle", True):
            raise self.mod.ActivationRefused(
                "Active workflow or unknown workflow state; retry when idle"
            )
        return {
            "pointerDigest": self.pointer,
            "activeDigests": list(self.processes),
            "sourceRef": "private-image",
            "image": IMAGE,
            "configFingerprint": self.config(),
            "configHashes": dict.fromkeys(self.mod.SERVICES, self.pointer),
            "liveHashes": dict(zip(self.mod.SERVICES, self.processes, strict=True)),
        }

    def switch(self, current, target):
        assert self.pointer in (current, target)
        self.actions.append(("switch", current, target))
        self.pointer = target

    def recreate(self):
        self.actions.append(("recreate", self.pointer))
        if self.fail_once:
            self.fail_once = False
            self.processes = [self.pointer, OLD]
            raise self.mod.ActivationRefused("worker failed")
        self.processes = [self.pointer, self.pointer]
        if self.fail_readback:
            self.processes = [self.pointer, OLD]
            self.active = True


def request(app, path, body, auth="secret"):
    raw = json.dumps(body).encode()
    status = []
    response = app(
        {
            "REQUEST_METHOD": "POST",
            "PATH_INFO": path,
            "HTTP_AUTHORIZATION": "Bearer " + auth,
            "CONTENT_LENGTH": str(len(raw)),
            "wsgi.input": BytesIO(raw),
        },
        lambda s, h: status.append(s),
    )
    return status[0], json.loads(b"".join(response))


def test_authenticated_plan_and_apply_use_same_operation_owner(
    controller_path, tmp_path
):
    server = load("server")
    mod = server.resource_activation_mod
    activation = FakeActivation(mod)
    store = server.record_mod.OperationStore(tmp_path / "state")
    baseline = store.begin(
        stack="moonmind",
        desired_image=IMAGE,
        source_revision="",
        target={"project": "moonmind", "projectDir": str(tmp_path)},
        operation_id="base",
    )
    store.confirm_installed(baseline["operationId"], image=IMAGE)
    baseline = store.load("base")
    app = server.build_app(
        store=store, secret="secret", resource_factory=lambda *a: (baseline, activation)
    )
    body = {
        "stack": "moonmind",
        "currentDigest": OLD,
        "targetDigest": NEW,
        "sessionKey": "IMAGE_SOURCE",
        "principalType": "user",
        "principalId": "operator",
    }
    path = "/v1/runtime-resources/plan"
    assert request(app, path, body, auth="wrong")[0].startswith("401")
    snapshot = {p: p.read_bytes() for p in store.state_dir.rglob("*") if p.is_file()}
    status, plan = request(app, path, body)
    assert status.startswith("200") and plan["services"] == list(mod.SERVICES)
    assert {
        p: p.read_bytes() for p in store.state_dir.rglob("*") if p.is_file()
    } == snapshot
    assert activation.actions == []
    activation.active = True
    path = "/v1/runtime-resources/apply"
    body["operationId"] = "add-image"
    assert request(app, path, body)[0].startswith("409")
    assert store.list_open() == [] and activation.actions == []
    activation.active = False
    status, record = request(app, path, body)
    assert status.startswith("202") and record["status"] == "partially_verified"
    assert activation.actions == [("switch", OLD, NEW), ("recreate", NEW)]
    assert activation.processes == [NEW, NEW]
    assert record["verification"][-1]["name"] == "managed-smoke"
    assert request(app, path, body)[0].startswith("202")
    assert len(activation.actions) == 2
    assert request(app, path, {**body, "targetDigest": "d" * 64})[0].startswith("409")


def test_interrupted_and_failed_activation_rolls_back_and_reconciles(controller_path):
    mod = load("resource_activation")
    activation = FakeActivation(mod)
    admitted = mod.plan(activation)
    activation.fail_once = True
    with pytest.raises(mod.ActivationRefused, match="previous package restored"):
        mod.apply(activation, admitted)
    assert activation.pointer == OLD and activation.processes == [OLD, OLD]
    assert activation.actions == [
        ("switch", OLD, NEW),
        ("recreate", NEW),
        ("switch", NEW, OLD),
        ("recreate", OLD),
    ]
    activation.actions.clear()
    # A crash after pointer and one consumer changed reattaches within the
    # same operation instead of treating the new pointer as a fresh baseline.
    activation.pointer = NEW
    activation.processes = [NEW, OLD]
    mod.apply(activation, admitted)
    assert activation.processes == [NEW, NEW]
    activation.actions.clear()
    mod.apply(activation, admitted)
    assert activation.actions == []


def test_unknown_after_recreation_restores_pointer_but_does_not_restart_live_work(
    controller_path,
):
    mod = load("resource_activation")
    activation = FakeActivation(mod)
    admitted = mod.plan(activation)
    activation.fail_readback = True
    with pytest.raises(mod.ActivationRefused, match="rollback could not be verified"):
        mod.apply(activation, admitted)
    assert activation.pointer == OLD
    assert activation.actions == [
        ("switch", OLD, NEW),
        ("recreate", NEW),
        ("switch", NEW, OLD),
    ]


def test_config_diff_rejects_other_consumers_and_mutable_application_image(
    controller_path,
):
    mod = load("resource_activation")

    def config(digest):
        return {
            "services": {
                service: {
                    "image": IMAGE,
                    "environment": {mod.KEY: digest, "OTHER": "unchanged"},
                }
                for service in mod.SERVICES
            }
        }

    first = mod.config_fingerprint(config(OLD), OLD, NEW, installed_image=IMAGE)
    assert first == mod.config_fingerprint(config(NEW), OLD, NEW, installed_image=IMAGE)
    wrong = config(NEW)
    wrong["services"]["db"] = {"environment": {mod.KEY: NEW}}
    with pytest.raises(mod.ActivationRefused, match="Unexpected"):
        mod.config_fingerprint(wrong, OLD, NEW, installed_image=IMAGE)
    wrong = config(NEW)
    wrong["services"]["api"]["image"] = "moonmind:latest"
    with pytest.raises(mod.ActivationRefused, match="immutable"):
        mod.config_fingerprint(wrong, OLD, NEW, installed_image=IMAGE)


def test_production_runner_selects_only_current_images_and_consumers(
    controller_path, monkeypatch
):
    mod = load("resource_activation")
    image_id = "sha256:" + "c" * 64
    source = "/deployment/runtime-resources"

    class Runner:
        def __init__(self):
            self.pointer = OLD
            self.live = OLD
            self.commands = []

        def run(self, args, timeout_seconds):
            self.commands.append(tuple(args))
            text = ""
            if args[1:3] == ("image", "inspect"):
                text = image_id
            elif args[:2] == ("docker", "ps"):
                text = ""
            elif "--quiet" in args and "ps" in args:
                text = args[-1] + "-container"
            elif args[1] == "inspect":
                text = json.dumps(
                    {
                        "image": image_id,
                        "project": "test",
                        "configHash": self.live,
                        "mounts": [
                            {
                                "Type": "bind",
                                "Destination": mod.MOUNT,
                                "Source": source,
                                "RW": False,
                            }
                        ],
                    }
                )
            elif "--hash=*" in args:
                text = "\n".join(f"{name} {self.pointer}" for name in mod.SERVICES)
            elif "config" in args:
                text = json.dumps(
                    {
                        "services": {
                            service: {
                                "image": IMAGE,
                                "environment": {mod.KEY: self.pointer},
                            }
                            for service in mod.SERVICES
                        }
                    }
                )
            elif "exec" in args:
                text = mod.PREFIX + json.dumps(
                    {
                        "activeDigest": self.live,
                        "pointerDigest": self.pointer,
                        "sourceRef": "private",
                        "image": IMAGE,
                        "idle": True,
                    }
                )
            elif args[1] == "run":
                assert args[args.index("--pull") + 1] == "never"
                assert args[args.index("--network") + 1] == "none"
                assert (
                    args[args.index("--mount") + 1]
                    == f"type=bind,source={source},target={mod.MOUNT}"
                )
                assert image_id in args
                self.pointer = args[-1]
                text = mod.PREFIX + json.dumps({"pointerDigest": self.pointer})
            elif "up" in args:
                assert args[-2:] == mod.SERVICES and "--no-deps" in args
                assert (
                    args[args.index("--pull") + 1] == "never" and "--no-build" in args
                )
                self.live = self.pointer
            else:
                pytest.fail(f"Unexpected controller command: {args}")
            return {"exit": 0, "stdout": text}

    runner = Runner()
    monkeypatch.setattr(
        mod.engine,
        "wait_for_services",
        lambda *a, **k: {"services": dict.fromkeys(mod.SERVICES, True)},
    )
    activation = mod.DockerActivation(
        runner,
        ("docker", "compose", "--project-name", "test"),
        "test",
        IMAGE,
        {
            "currentDigest": OLD,
            "targetDigest": NEW,
            "sessionKey": "IMAGE_SOURCE",
            "principalType": "user",
            "principalId": "owner",
        },
    )
    admitted = mod.plan(activation)
    assert not any(cmd[1] == "run" or "up" in cmd for cmd in runner.commands)
    mod.apply(activation, admitted)
    assert runner.pointer == runner.live == NEW
    assert sum("up" in cmd for cmd in runner.commands) == 1
    assert not any(cmd[1] == "pull" or "build" in cmd for cmd in runner.commands)


def test_unverified_activation_blocks_other_mutation_until_retry(
    controller_path, tmp_path
):
    server = load("server")
    mod = server.resource_activation_mod
    activation = FakeActivation(mod)
    store = server.record_mod.OperationStore(tmp_path / "state")
    baseline = store.begin(
        stack="moonmind",
        desired_image=IMAGE,
        source_revision="",
        target={"project": "moonmind", "projectDir": str(tmp_path)},
        operation_id="base",
    )
    store.confirm_installed(baseline["operationId"], image=IMAGE)
    baseline = store.load("base")
    app = server.build_app(
        store=store, secret="secret", resource_factory=lambda *a: (baseline, activation)
    )
    body = {
        "stack": "moonmind",
        "currentDigest": OLD,
        "targetDigest": NEW,
        "sessionKey": "IMAGE_SOURCE",
        "principalType": "user",
        "principalId": "operator",
        "operationId": "add-image",
    }
    activation.fail_readback = True
    _, record = request(app, "/v1/runtime-resources/apply", body)
    assert record["status"] == "failed" and record["resourceActivationUnverified"]
    assert request(
        app, "/v1/runtime-resources/apply", {**body, "operationId": "different"}
    )[0].startswith("409")
    assert request(
        app,
        "/v1/operations",
        {"stack": "moonmind", "desiredImage": IMAGE, "operationId": "normal-update"},
    )[0].startswith("409")
    assert activation.pointer == OLD
    # Same admitted operation can be retried once the operator can verify idle.
    activation.active = False
    activation.fail_readback = False
    store.begin_retry("add-image")
    server._apply_resource_activation(
        store, store.load("add-image"), activation=activation
    )
    assert store.load("add-image")["status"] == "partially_verified"
    assert not server.unresolved_resource_activation(store, "moonmind")
