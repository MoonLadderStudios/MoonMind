"""The rehearsal's owner selection exists only on a disposable test stack."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from api_service import auth_providers, operator_admission
from moonmind.security.operator_admission import OperatorAdmission
from moonmind.security.resource_owner import OPERATOR_OWNER_ID
from tools import two_owner_journey_api as launcher

ROOT = Path(__file__).resolve().parents[3]


def _client(admit) -> TestClient:
    app = FastAPI()
    selected = launcher.select_owner(admit)

    @app.get("/whoami")
    async def whoami(request: Request):
        admission = await selected(request)
        return {
            "owner": admission.owner_id,
            "via": admission.via,
            "admin": admission.is_admin,
        }

    return TestClient(app)


async def _admit(_request):
    return OperatorAdmission(via="loopback")


def test_the_cookie_names_the_owner_and_nothing_else_changes():
    owner = str(uuid4())
    client = _client(_admit)

    ordinary = client.get("/whoami").json()
    named = client.get("/whoami", cookies={launcher.OWNER_COOKIE: owner}).json()

    assert ordinary == {"owner": OPERATOR_OWNER_ID, "via": "loopback", "admin": False}
    assert named == {**ordinary, "owner": owner}


@pytest.mark.parametrize(
    "value", ["", "someone", "0000000A-0000-4000-8000-00000000000B"]
)
def test_an_unreadable_owner_is_refused_rather_than_ignored(value):
    response = _client(_admit).get(
        "/whoami", headers={"Cookie": f"{launcher.OWNER_COOKIE}={value}"}
    )

    assert response.status_code == 400


def test_naming_an_owner_never_replaces_real_admission():
    async def refuse(_request):
        raise HTTPException(status_code=403, detail={"code": "denied"})

    response = _client(refuse).get(
        "/whoami", cookies={launcher.OWNER_COOKIE: str(uuid4())}
    )

    assert response.status_code == 403


@pytest.mark.parametrize(
    "project", [None, "", "moonmind", "moonmind-test.prod", "prod-moonmind-test"]
)
def test_the_launcher_refuses_any_other_deployment(project):
    environment = {"PATH": "/usr/bin:/bin"}
    if project is not None:
        environment["MOONMIND_DEPLOYMENT_PROJECT_NAME"] = project

    result = subprocess.run(
        [sys.executable, "-S", str(ROOT / "tools/two_owner_journey_api.py")],
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode != 0
    assert "moonmind-test" in result.stderr


def test_it_refuses_to_start_once_the_application_holds_the_ordinary_admission(
    monkeypatch,
):
    """Importing the app first would leave every request the operator's."""

    monkeypatch.setenv("MOONMIND_DEPLOYMENT_PROJECT_NAME", "moonmind-test-unit")
    ordinary = operator_admission.require_operator

    with pytest.raises(RuntimeError, match="before the application"):
        launcher.install_owner_selection()

    assert operator_admission.require_operator is ordinary
    assert auth_providers.require_operator is ordinary


def test_every_admission_the_application_makes_uses_the_selection():
    """A fresh process, because the app binds the function when it is imported."""

    script = (
        "from tools import two_owner_journey_api as launcher\n"
        "launcher.install_owner_selection()\n"
        "from api_service import auth_providers, main, operator_admission\n"
        "from api_service.api import workflow_chat_access\n"
        "selected = operator_admission.require_operator\n"
        "assert selected.__module__ == launcher.__name__\n"
        "assert auth_providers.require_operator is selected\n"
        "assert workflow_chat_access.require_operator is selected\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env={
            **os.environ,
            "MOONMIND_DEPLOYMENT_PROJECT_NAME": "moonmind-test-unit",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr[-2000:]


def test_the_mounted_launcher_starts_the_application_of_its_working_directory(
    tmp_path,
) -> None:
    """The image installs ``moonmind`` but not ``api_service``."""

    mounted = tmp_path / "two_owner_journey_api.py"
    mounted.write_text(Path(launcher.__file__).read_text())
    (tmp_path / "uvicorn.py").write_text(
        "from api_service import operator_admission\n"
        "def run(app, **options):\n"
        "    print(app, options, operator_admission.require_operator.__qualname__)\n"
    )
    environment = {
        key: value for key, value in os.environ.items() if key != "PYTHONPATH"
    }
    started = subprocess.run(
        [sys.executable, str(mounted)],
        cwd=Path(launcher.__file__).parents[1],
        env={**environment, "MOONMIND_DEPLOYMENT_PROJECT_NAME": "moonmind-test-unit"},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert started.returncode == 0, started.stderr
    assert "api_service.main:app" in started.stdout
    assert "'proxy_headers': False" in started.stdout
    assert "select_owner" in started.stdout
