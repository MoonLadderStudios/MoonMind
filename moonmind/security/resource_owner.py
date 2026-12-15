"""The one owner of a connection, secret, provider profile or schedule.

Ownership is an opaque id compared for equality. With login off every request
and every stored row belongs to the single operator, whose id is the retained
deployment subject, so account-free data needs no reattribution.
"""

from __future__ import annotations

import hashlib
from typing import Any
from uuid import UUID

#: Owner of everything while login is off.
OPERATOR_OWNER_ID = "00000000-0000-0000-0000-000000000000"


def admitted_owner_id(access: Any) -> str:
    """Owner of the resources an admitted caller may reach.

    A caller without an owner id is internal code or a retained account-era
    record; both act for the single operator.
    """

    return str(getattr(access, "owner_id", None) or OPERATOR_OWNER_ID)


def recorded_owner_id(owner_id: object) -> str:
    """Owner a stored value names, or the single operator.

    Admitted owners are UUIDs. Anything else, such as ``system``, was recorded
    before resources had owners and names no one.
    """

    try:
        return str(UUID(str(owner_id or "").strip()))
    except ValueError:
        return OPERATOR_OWNER_ID


def owner_scope(owner_id: str) -> tuple[str, str | None]:
    """Connection scope holding exactly this owner's connections."""

    return ("workspace", owner_id)


def names_owner(value: object) -> bool:
    """Whether a stored principal or scope is an admitted owner's id."""

    return recorded_owner_id(value) == value


def principal_scope(principal_ref: str) -> tuple[str, str | None]:
    """Connection scope a principal acts in.

    An owner acts in their own. A principal that names no owner, such as
    ``system``, keeps the ``system`` scope, which reaches the operator's.
    """

    principal = principal_ref.strip()
    return owner_scope(principal) if names_owner(principal) else ("system", None)


def owned_resource_id(owner_id: str, requested: str, *, limit: int) -> str:
    """Id a new resource gets when ids are unique across the instance.

    Another owner's ids carry a mark derived from the owner, always and not
    only on a collision: a chosen id can neither clash with another owner's
    nor reveal that it is taken. The operator's ids stay as requested.
    """

    if recorded_owner_id(owner_id) == OPERATOR_OWNER_ID:
        return requested
    mark = f"-{hashlib.sha256(owner_id.encode()).hexdigest()[:10]}"
    if requested.endswith(mark):
        return requested
    return f"{requested[: limit - len(mark)]}{mark}"


__all__ = [
    "OPERATOR_OWNER_ID",
    "admitted_owner_id",
    "owned_resource_id",
    "owner_scope",
    "names_owner",
    "principal_scope",
    "recorded_owner_id",
]
