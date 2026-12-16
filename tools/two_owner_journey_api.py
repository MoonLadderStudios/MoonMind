#!/usr/bin/env python3
"""Test-only API launcher that lets a rehearsal act as a named owner.

``tools/first_run_journey_3938.sh --two-owners`` mounts this file into its
disposable API container and starts it in place of the normal command. The real
admission decides first. A request that also carries the owner cookie then acts
as that owner, the way sign-in will make it act; without the cookie it stays the
single operator. Login stays off, and nothing in the product reads the cookie.

A cookie, because a browser also sends it with page loads, event streams and
WebSockets, and because admission refuses requests that carry credential headers.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

OWNER_COOKIE = "moonmind-journey-owner"


def require_test_deployment() -> None:
    """Refuse to run in anything but a disposable ``moonmind-test`` project."""

    project = os.environ.get("MOONMIND_DEPLOYMENT_PROJECT_NAME", "")
    if not re.fullmatch(r"moonmind-test(?:-[a-z0-9][a-z0-9_-]*)?", project):
        raise RuntimeError(
            "owner selection runs only in a moonmind-test or moonmind-test-* "
            f"Compose project, not in {project!r}"
        )


def select_owner(
    admit: Callable[[Any], Awaitable[Any]],
) -> Callable[[Any], Awaitable[Any]]:
    """Wrap an admission so that an admitted request may name its owner."""

    from fastapi import HTTPException, Request

    async def require_operator(request: Request) -> Any:
        admission = await admit(request)
        owner = request.cookies.get(OWNER_COOKIE)
        if owner is None:
            return admission
        try:
            return replace(admission, owner_id=owner)
        except ValueError as exc:
            # Falling back to the operator would let a denial check pass or
            # fail for the wrong reason.
            raise HTTPException(
                status_code=400, detail={"code": "journey_owner_invalid"}
            ) from exc

    return require_operator


def install_owner_selection() -> None:
    require_test_deployment()
    # The image does not install ``api_service``; like the uvicorn command,
    # find it in the working directory.
    sys.path.insert(0, os.getcwd())
    if "api_service.auth_providers" in sys.modules:
        raise RuntimeError(
            "owner selection must be installed before the application is imported"
        )
    from api_service import operator_admission

    operator_admission.require_operator = select_owner(
        operator_admission.require_operator
    )


def main() -> None:
    install_owner_selection()
    import uvicorn

    # The same server arguments as api_service/entrypoint.sh.
    uvicorn.run("api_service.main:app", host="0.0.0.0", port=8000, proxy_headers=False)


if __name__ == "__main__":
    main()
