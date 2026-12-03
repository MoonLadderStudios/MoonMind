import json

import pytest

from api_service.ui_assets import (
    InvalidDevServerUrlError,
    ui_assets,
)
from api_service.ui_boot import generate_boot_payload

def test_ui_assets_uses_vite_dev_server_when_configured(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MOONMIND_UI_DEV_SERVER_URL", "http://127.0.0.1:5173/")
    monkeypatch.setenv("VITE_MANIFEST_PATH", "non-existent-manifest.json")

    html = ui_assets("dashboard")

    assert 'src="http://127.0.0.1:5173/@vite/client"' in html
    assert 'src="http://127.0.0.1:5173/entrypoints/dashboard.tsx"' in html
    assert "/static/workflow_console/dist/" not in html

def test_ui_assets_rejects_invalid_vite_dev_server_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MOONMIND_UI_DEV_SERVER_URL", "vite.local:5173")

    with pytest.raises(InvalidDevServerUrlError):
        ui_assets("workflow-list")

def test_generate_boot_payload_matches_the_client_boot_schema():
    assert json.loads(generate_boot_payload(page="dashboard")) == {
        "page": "dashboard",
        "apiBase": "/api",
    }
