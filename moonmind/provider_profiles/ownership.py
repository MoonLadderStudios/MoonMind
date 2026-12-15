"""Keep a run's provider routing within its owner's profiles.

One slot manager per runtime holds every owner's profiles, because capacity is
shared through it. ``provider_profile.list`` therefore returns all of them and
names the owner of the run that asked. The run keeps only its own, and tells the
manager whose profiles automatic routing may choose from.

Both facts come from the recorded Activity result, so a history recorded before
profiles had owners replays as the single operator's without a patch marker.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from moonmind.security.resource_owner import OPERATOR_OWNER_ID, recorded_owner_id

#: Key in ``provider_profile.list`` results naming a run's non-operator owner.
REQUESTER_OWNER_KEY = "requester_owner_id"
#: Key in a slot request's selector naming a non-operator owner.
SELECTOR_OWNER_KEY = "ownerId"


def requester_owner_id(listing: object) -> str:
    """Owner of the run that asked for a ``provider_profile.list`` result."""

    if not isinstance(listing, Mapping):
        return OPERATOR_OWNER_ID
    return recorded_owner_id(listing.get(REQUESTER_OWNER_KEY))


def owned_profiles(profiles: object, owner_id: str) -> list[dict[str, Any]]:
    """The listed profiles that belong to ``owner_id``."""

    if not isinstance(profiles, list):
        return []
    return [
        profile
        for profile in profiles
        if isinstance(profile, dict)
        and recorded_owner_id(profile.get("owner_id")) == owner_id
    ]


def owner_selector(
    selector: Mapping[str, Any] | None, owner_id: str
) -> dict[str, Any] | None:
    """Add a run's owner to its slot selector; the operator's stays unchanged."""

    if owner_id == OPERATOR_OWNER_ID:
        return dict(selector) if selector is not None else None
    return {**(selector or {}), SELECTOR_OWNER_KEY: owner_id}


async def load_own_profile(session: Any, profile_id: str) -> Any | None:
    """The acting owner's profile of this id, or None.

    Another owner's profile is None too, so a caller reports it exactly as it
    reports one that does not exist.
    """

    from api_service.db.models import ManagedAgentProviderProfile
    from moonmind.security.acting_owner import current_owner_id

    profile = await session.get(ManagedAgentProviderProfile, profile_id)
    if profile is None:
        return None
    owner_id = recorded_owner_id(getattr(profile, "owner_id", None))
    return profile if owner_id == await current_owner_id() else None


__all__ = [
    "REQUESTER_OWNER_KEY",
    "SELECTOR_OWNER_KEY",
    "load_own_profile",
    "owned_profiles",
    "owner_selector",
    "requester_owner_id",
]
