"""Whose credentials the running code may resolve.

A reference such as ``db://github-token`` names a secret only together with an
owner. Rather than thread that owner through every resolver, the code that
establishes authority states it once:

* operator-interface admission, for the request it admits;
* an Activity, through the owner recorded for its workflow at launch;
* :func:`acting_for_run`, for work done on behalf of some other run;
* :func:`acting_owner`, for work done for a known owner or for the deployment.

Anything else is deployment code and acts for the single operator.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import Any, Concatenate, ParamSpec, TypeVar

from moonmind.security.resource_owner import (
    OPERATOR_OWNER_ID,
    names_owner,
    owner_scope,
    recorded_owner_id,
)


@dataclass(frozen=True)
class _RunOwner:
    """A run whose owner is looked up only when a credential is read."""

    workflow_id: str


_ACTING_OWNER: ContextVar[str | _RunOwner | None] = ContextVar(
    "moonmind_acting_owner", default=None
)

_P = ParamSpec("_P")
_T = TypeVar("_T")

#: Bound on the Temporal parent chain walked to a recorded run.
_MAX_PARENT_DEPTH = 8


class CredentialOwnerUnavailableError(RuntimeError):
    """The owner of a run could not be read; no one else's credentials are used."""


def act_for(owner_id: str) -> None:
    """Act for an admitted owner for the rest of this request."""

    _ACTING_OWNER.set(owner_id)


def act_for_run(workflow_id: str) -> None:
    """Act for the owner of the run whose capability this request presents."""

    _ACTING_OWNER.set(_RunOwner(workflow_id))


@contextmanager
def _acting(owner: str | _RunOwner) -> Iterator[None]:
    token = _ACTING_OWNER.set(owner)
    try:
        yield
    finally:
        _ACTING_OWNER.reset(token)


def acting_owner(owner_id: str) -> AbstractContextManager[None]:
    """Resolve credentials for ``owner_id`` inside this block."""

    return _acting(owner_id)


def acting_for_run(workflow_id: str | None) -> AbstractContextManager[None]:
    """Resolve credentials for a run's owner inside this block, whoever asks.

    Without a run, the block keeps acting for whoever it already did.
    """

    run = str(workflow_id or "").strip()
    return _acting(_RunOwner(run)) if run else nullcontext()


async def current_owner_id() -> str:
    """The owner whose credentials the running code may resolve."""

    stated = _ACTING_OWNER.get()
    if isinstance(stated, _RunOwner):
        return await workflow_owner_id(stated.workflow_id)
    if stated is not None:
        return stated
    from temporalio import activity

    if not activity.in_activity():
        return OPERATOR_OWNER_ID
    return await workflow_owner_id(str(activity.info().workflow_id or ""))


async def workflow_owner_id(
    workflow_id: str,
    *,
    describe: Callable[[str], Awaitable[Any]] | None = None,
    require_user: bool = False,
) -> str:
    """The owner recorded for a run, or for the nearest recorded run above it.

    An agent step, merge gate or other child has no record of its own. A run no
    launch recorded is the deployment's own work. A record or a parent that
    cannot be read raises: guessing would lend one owner's credentials to
    another.

    An Activity asks Temporal about an unrecorded run. Other code does so only
    when it passes ``describe``. Login-mode resource boundaries set
    ``require_user`` to reject system, unknown and retired-owner records rather
    than falling back to the deployment operator.
    """

    from temporalio import activity

    from api_service.db.base import async_session_maker
    from api_service.db.models import (
        TemporalExecutionCanonicalRecord,
        TemporalExecutionRecord,
    )

    def absent() -> str:
        if require_user:
            raise CredentialOwnerUnavailableError("run has no recorded human owner")
        return OPERATOR_OWNER_ID

    async def resolve(session, owner_type, owner_id):
        if require_user and (
            str(getattr(owner_type, "value", owner_type) or "").lower() != "user"
            or not names_owner(str(owner_id))
            or str(owner_id) == OPERATOR_OWNER_ID
        ):
            return absent()
        owner = await recorded_execution_owner(session, owner_type, owner_id)
        return absent() if require_user and owner == OPERATOR_OWNER_ID else owner

    current = workflow_id.strip()
    in_activity = activity.in_activity()
    if describe is None and in_activity:

        async def describe(run: str) -> Any:
            return await activity.client().get_workflow_handle(run).describe()

    try:
        for _ in range(_MAX_PARENT_DEPTH):
            if not current:
                return absent()
            async with async_session_maker() as session:
                record = await session.get(TemporalExecutionCanonicalRecord, current)
                if record is None and not in_activity:
                    # The API also has the projection of a schedule's run. That
                    # of a child Temporal started names no owner.
                    record = await session.get(TemporalExecutionRecord, current)
                    if record is not None and record.owner_id is None:
                        record = None
                    if record is None and describe is None:
                        return absent()
                if record is not None:
                    return await resolve(
                        session, record.owner_type, record.owner_id
                    )
            described = await describe(current)
            current = str(getattr(described, "parent_id", "") or "").strip()
            if not current:
                # A schedule starts its runs without an API record.
                attributes = getattr(described, "search_attributes", None) or {}
                async with async_session_maker() as session:
                    return await resolve(
                        session,
                        _first(attributes.get("mm_owner_type")),
                        _first(attributes.get("mm_owner_id")),
                    )
    except Exception as exc:
        raise CredentialOwnerUnavailableError(
            f"owner of run {workflow_id!r} could not be read "
            f"({type(exc).__name__}); no other owner's credentials are used"
        ) from exc
    raise CredentialOwnerUnavailableError(
        f"run {workflow_id!r} has no recorded owner within "
        f"{_MAX_PARENT_DEPTH} parents; no other owner's credentials are used"
    )


async def connection_principal(
    recorded: str,
) -> tuple[str, tuple[str, str | None]]:
    """Principal and scope in which the acting owner reaches connections.

    The operator's work keeps the principal and ``system`` scope it records
    today, which reach the operator's connections. Another owner acts as
    themselves, whatever service principal compiled their work.
    """

    owner_id = await current_owner_id()
    if owner_id == OPERATOR_OWNER_ID:
        return recorded, ("system", None)
    return owner_id, owner_scope(owner_id)


def for_workflow_owner(
    function: Callable[Concatenate[str, _P], Awaitable[_T]],
) -> Callable[Concatenate[str, _P], Awaitable[_T]]:
    """Run a function of a workflow id as that run's owner, whoever calls it."""

    @wraps(function)
    async def _as_owner(workflow_id: str, *args: _P.args, **kwargs: _P.kwargs) -> _T:
        with acting_for_run(workflow_id):
            return await function(workflow_id, *args, **kwargs)

    return _as_owner


def for_deployment(
    function: Callable[_P, Awaitable[_T]],
) -> Callable[_P, Awaitable[_T]]:
    """Run shared infrastructure work, such as an image pull, as the operator."""

    @wraps(function)
    async def _as_operator(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        with acting_owner(OPERATOR_OWNER_ID):
            return await function(*args, **kwargs)

    return _as_operator


def _first(value: Any) -> Any:
    return value[0] if isinstance(value, (list, tuple)) and value else value


async def recorded_execution_owner(session: Any, owner_type: Any, owner_id: Any) -> str:
    """Map a recorded execution owner to the owner of its credentials.

    Only an admitted person owns credentials: system and service work is the
    operator's, and so is work an account-era person started, because their
    credentials became the operator's when accounts were retired.
    """

    if str(getattr(owner_type, "value", owner_type) or "").strip().lower() != "user":
        return OPERATOR_OWNER_ID
    owner = recorded_owner_id(owner_id)
    if owner == OPERATOR_OWNER_ID:
        return owner
    from api_service.migrations.account_source import source_user_ids

    retired = {str(user_id) for user_id in await source_user_ids(session)}
    return OPERATOR_OWNER_ID if owner in retired else owner


__all__ = [
    "CredentialOwnerUnavailableError",
    "act_for",
    "act_for_run",
    "acting_for_run",
    "acting_owner",
    "connection_principal",
    "current_owner_id",
    "for_deployment",
    "for_workflow_owner",
    "recorded_execution_owner",
    "workflow_owner_id",
]
