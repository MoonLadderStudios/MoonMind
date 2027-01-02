"""Isolated API process for account-retirement startup/restart evidence.

Use the production startup and mounted application. External Temporal schedule
maintenance is outside this database/access journey and has its own tests.
"""

import os
import socket
from contextlib import asynccontextmanager

import uvicorn
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api_service import main
from api_service.db import base


async def external_schedule_maintenance(*_args):
    pass


async def temporal_reachable(*_args, **_kwargs):
    return True


main.temporal_reachable = temporal_reachable
for name in (
    "reconcile_provider_profile_isolation_at_startup",
    "ensure_provider_profile_managers_started",
    "ensure_managed_session_reconcile_schedule_started",
    "ensure_managed_runtime_workspace_cleanup_schedule_started",
    "ensure_omnigent_oauth_host_janitor_schedule_started",
    "ensure_recurring_workflow_schedules_reconciled",
):
    setattr(main, name, external_schedule_maintenance)

engine = create_async_engine(
    os.environ["GH4354_DATABASE_URL"],
    connect_args={"server_settings": {"search_path": os.environ["GH4354_SCHEMA"]}},
)
base.async_session_maker = async_sessionmaker(engine, expire_on_commit=False)

# The isolated journey uses the production artifact repository/service with a
# durable local store, so process restarts exercise real evidence authorization.
if os.environ.get("GH4354_ARTIFACT_ROOT"):
    from api_service.api.routers import container_jobs
    from moonmind.workflows.temporal.artifacts import (
        LocalTemporalArtifactStore,
        TemporalArtifactRepository,
        TemporalArtifactService,
    )

    def artifact_service(session, **kwargs):
        return TemporalArtifactService(
            TemporalArtifactRepository(session),
            store=LocalTemporalArtifactStore(os.environ["GH4354_ARTIFACT_ROOT"]),
            **kwargs,
        )

    container_jobs.get_temporal_artifact_service = artifact_service


@asynccontextmanager
async def lifespan(_app):
    await main.startup_event()
    yield
    await engine.dispose()


main.app.router.lifespan_context = lifespan

if __name__ == "__main__":
    # The test parent hands off the already-bound loopback socket; Uvicorn
    # must use that listener rather than open a port another worker can take.
    with socket.socket(fileno=int(os.environ["GH4354_LISTEN_FD"])) as listener:
        config = uvicorn.Config(main.app, proxy_headers=False, log_level="warning")
        uvicorn.Server(config).run(sockets=[listener])
