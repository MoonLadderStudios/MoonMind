"""Workflow package wiring for MoonMind services.

The helpers below import the Temporal services when called, so importing any
``moonmind.workflows.*`` module (for example a deployment tool) does not load
the whole Temporal package into every worker process.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from moonmind.workflows.temporal.artifacts import (
        ArtifactTransactionOwnership,
        TemporalArtifactRepository,
        TemporalArtifactService,
    )
    from moonmind.workflows.temporal.service import TemporalExecutionService


def get_temporal_execution_service(session: AsyncSession) -> TemporalExecutionService:
    """Factory helper returning the Temporal execution lifecycle service."""

    from moonmind.workflows.temporal.service import TemporalExecutionService

    return TemporalExecutionService(session)


def get_temporal_artifact_repository(
    session: AsyncSession,
) -> TemporalArtifactRepository:
    """Factory helper returning Temporal artifact repository for one session."""

    from moonmind.workflows.temporal.artifacts import TemporalArtifactRepository

    return TemporalArtifactRepository(session)


def get_temporal_artifact_service(
    session: AsyncSession,
    *,
    transaction_ownership: ArtifactTransactionOwnership | None = None,
) -> TemporalArtifactService:
    """Factory helper returning Temporal artifact service for one session.

    Omitting ``transaction_ownership`` means a standalone transaction.
    """

    from moonmind.workflows.temporal.artifacts import (
        ArtifactTransactionOwnership,
        TemporalArtifactService,
    )

    return TemporalArtifactService(
        get_temporal_artifact_repository(session),
        transaction_ownership=(
            transaction_ownership or ArtifactTransactionOwnership.STANDALONE
        ),
    )


_LAZY_EXPORTS = {
    "TemporalArtifactRepository": "moonmind.workflows.temporal.artifacts",
    "TemporalArtifactService": "moonmind.workflows.temporal.artifacts",
    "TemporalExecutionService": "moonmind.workflows.temporal.service",
}


def __getattr__(name: str):
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


__all__ = sorted(
    [
        "TemporalArtifactRepository",
        "TemporalArtifactService",
        "TemporalExecutionService",
        "get_temporal_artifact_repository",
        "get_temporal_artifact_service",
        "get_temporal_execution_service",
    ]
)
