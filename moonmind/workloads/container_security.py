"""Docker hardening flags shared by every MoonMind-owned container launch."""

from __future__ import annotations


def structured_container_security_args() -> list[str]:
    """Return the non-overridable Docker hardening flags for owned containers.

    This is the single definition of the ``--privileged=false`` / capability
    drop / ``no-new-privileges`` protections. The container-job backend and the
    Omnigent host-service probes all launch through it so their hardening
    cannot drift apart.
    """

    return [
        "--privileged=false",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
    ]
