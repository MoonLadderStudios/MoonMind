from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from api_service.services.oauth_session_service import (
    get_oauth_session_workflow_status,
)


def _temporal_adapter(*, description=None, error=None):
    describe = AsyncMock(return_value=description, side_effect=error)
    client = SimpleNamespace(
        get_workflow_handle=lambda workflow_id: SimpleNamespace(describe=describe)
    )
    return SimpleNamespace(get_client=AsyncMock(return_value=client)), describe


@pytest.mark.asyncio
async def test_get_oauth_session_workflow_status_returns_remote_status() -> None:
    adapter, describe = _temporal_adapter(
        description=SimpleNamespace(status=SimpleNamespace(name="RUNNING")),
    )

    result = await get_oauth_session_workflow_status(
        "oas_running", temporal_client_adapter=adapter
    )

    assert result == "RUNNING"
    describe.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_get_oauth_session_workflow_status_returns_none_when_missing() -> None:
    not_found = RuntimeError("missing")
    not_found.status = SimpleNamespace(name="NOT_FOUND")
    adapter, _describe = _temporal_adapter(error=not_found)

    assert (
        await get_oauth_session_workflow_status(
            "oas_missing", temporal_client_adapter=adapter
        )
        is None
    )


@pytest.mark.asyncio
async def test_get_oauth_session_workflow_status_fails_closed_when_unavailable() -> (
    None
):
    adapter, _describe = _temporal_adapter(error=RuntimeError("unavailable"))

    with pytest.raises(RuntimeError, match="Failed to inspect OAuth session workflow"):
        await get_oauth_session_workflow_status(
            "oas_unavailable", temporal_client_adapter=adapter
        )
