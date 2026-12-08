from __future__ import annotations  # Ensure this is at the very top

from collections.abc import AsyncGenerator  # Use collections.abc for Python 3.9+
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

from moonmind.config.settings import settings

DATABASE_URL = settings.database.POSTGRES_URL

def create_application_engine(
    database_url: str, *, pool_size: int, max_overflow: int
) -> AsyncEngine:
    return create_async_engine(
        database_url,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
    )

engine = create_application_engine(
    DATABASE_URL,
    pool_size=settings.database.POSTGRES_POOL_SIZE,
    max_overflow=settings.database.POSTGRES_MAX_OVERFLOW,
)
async_session_maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

async def get_async_session() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_maker() as session:
        yield session

@asynccontextmanager
async def get_async_session_context() -> AsyncGenerator[AsyncSession, None]:
    """Context manager for an async database session.
    The caller is responsible for commit/rollback based on operations.
    """
    async with async_session_maker() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
