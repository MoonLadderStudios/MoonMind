import pytest

from api_service.db import base
from api_service.db.base import create_application_engine
from moonmind.config.settings import settings


@pytest.mark.asyncio
async def test_create_application_engine_sets_the_pool_explicitly() -> None:
    engine = create_application_engine(
        "postgresql+asyncpg://localhost/moonmind", pool_size=7, max_overflow=3
    )
    try:
        pool = engine.sync_engine.pool
        assert pool._pre_ping is True
        assert pool.size() == 7
        assert pool._max_overflow == 3
    finally:
        await engine.dispose()


def test_application_engine_uses_the_configured_pool() -> None:
    pool = base.engine.sync_engine.pool
    assert pool.size() == settings.database.POSTGRES_POOL_SIZE
    assert pool._max_overflow == settings.database.POSTGRES_MAX_OVERFLOW
