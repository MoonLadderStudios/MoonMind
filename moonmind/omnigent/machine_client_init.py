"""Create MoonMind's machine-client secret and give Omnigent its digest.

Compose runs this before Omnigent starts. It is the only place that sees both
the API and worker secrets volume and Omnigent's data volume: the secret stays
on the first, and only its digest goes to the second. The digest travels in a
file because an environment entry would show in ``docker inspect``.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import shlex
import uuid
from collections.abc import Mapping
from pathlib import Path

from moonmind.omnigent import machine_client
from moonmind.omnigent.settings import configured_machine_principal

HANDOFF_FILE = Path("/data/moonmind/machine-client.env")
# Where Omnigent keeps the cookie secret it would otherwise generate itself.
_COOKIE_SECRET_NAME = "accounts-cookie-secret"


def _write(path: Path, content: str, *, replace: bool) -> None:
    """Publish a private file whole, owned like the directory that holds it."""

    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    try:
        descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
        owner = path.parent.stat()
        if os.geteuid() == 0:
            os.chown(staged, owner.st_uid, owner.st_gid)
        if replace:
            os.replace(staged, path)
        else:
            try:
                os.link(staged, path)
            except FileExistsError:
                # Another run published first; every run must use its value.
                pass
    finally:
        staged.unlink(missing_ok=True)


def _create_once(path: Path, value: str) -> str:
    if not path.exists():
        _write(path, value + "\n", replace=False)
    stored = path.read_text(encoding="utf-8").strip()
    if not stored:
        raise RuntimeError(f"{path} is empty; delete it to have it created again")
    return stored


def provision(env: Mapping[str, str], *, secret_file: Path, handoff_file: Path) -> str:
    """Set up the machine client, or remove it, and return what was done."""

    principal = configured_machine_principal(env=env)
    own_client = env.get("OMNIGENT_MACHINE_CLIENT_ID") or env.get(
        "OMNIGENT_MACHINE_CLIENT_SECRET_HASH"
    )
    if not principal or own_client:
        handoff_file.unlink(missing_ok=True)
        return "Omnigent machine identity is not in use"
    secret = _create_once(secret_file, secrets.token_urlsafe(32))
    # A cookie secret already in use signs every session and token, so it is
    # reused rather than replaced.
    cookie_secret = env.get("OMNIGENT_ACCOUNTS_COOKIE_SECRET") or _create_once(
        Path(env.get("ARTIFACT_DIR") or "/data/artifacts") / _COOKIE_SECRET_NAME,
        secrets.token_hex(32),
    )
    digest = hmac.new(
        bytes.fromhex(cookie_secret), secret.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    _write(
        handoff_file,
        f"OMNIGENT_MACHINE_CLIENT_ID={machine_client.MACHINE_CLIENT_ID}\n"
        f"OMNIGENT_MACHINE_CLIENT_SECRET_HASH={digest}\n"
        f"OMNIGENT_MACHINE_SUB={shlex.quote(principal)}\n",
        replace=True,
    )
    return f"Omnigent machine identity is ready for {principal!r}"


def main() -> None:
    print(
        provision(
            os.environ,
            secret_file=machine_client.machine_client_secret_file(),
            handoff_file=HANDOFF_FILE,
        )
    )


if __name__ == "__main__":
    main()
