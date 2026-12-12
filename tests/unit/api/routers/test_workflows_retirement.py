"""Queue-era routes are retired while workflow skills remain available."""

from api_service.main import app


def test_queue_controls_and_automation_history_are_retired():
    paths = set(app.openapi()["paths"])
    assert not any(
        path.startswith(("/api/workflows/runs", "/api/workflows/codex/"))
        for path in paths
    )
    assert not any(path.startswith("/api/v1/operations/codex/") for path in paths)
    assert not any(path.startswith("/api/v1/operations/automation/") for path in paths)
    assert "/api/workflows/skills" in paths
