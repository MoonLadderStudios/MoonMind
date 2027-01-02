"""Independent physical extent sharing of identical private Git packfiles.

Only the service-owned reference's packs are candidates. The kernel compares
bytes before sharing extents, and neither repository depends on the other's
inode or lifetime. Unsupported filesystems keep ordinary private allocations.
"""
from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import struct
from dataclasses import dataclass
from pathlib import Path

_PACK = re.compile(r"pack-[0-9a-f]{40}(?:[0-9a-f]{24})?\.pack")
# Linux uapi file_dedupe_range: same-byte ranges, independent inodes.
_FIDEDUPERANGE = 0xc0189436


@dataclass
class PackReuseReceipt:
    hits: int = 0
    reused_bytes: int = 0
    fallback: str = ""


def scoped_pack_key(binding, owner: str, source: str, volume: str) -> str:
    """Hash only verified admission metadata, never credential material."""
    values = [
        binding.endpoint, binding.route_id, binding.principal_ref,
        binding.scope_type, binding.scope_ref, binding.connection_id,
        binding.policy_revision, binding.connection_revision,
        binding.credential_revision, owner, source, volume,
    ]
    if (
        not owner or binding.role != "source_read" or "read" not in binding.operations
        or not all(values[i] for i in (0, 1, 2, 3, 5, 10, 11))
    ):
        raise ValueError("pack reuse requires a scoped repository identity")
    return hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def _regular(fd: int) -> os.stat_result:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError(errno.EINVAL, "unsafe cache or pack inode")
    return info


def _dedupe(src: int, dst: int, length: int) -> int:
    # file_dedupe_range (24 bytes), one file_dedupe_range_info (32 bytes).
    # Linux filesystems can process a shorter range than requested.
    offset = 0
    while offset < length:
        data = bytearray(
            struct.pack("=QQHHI", offset, min(length-offset, 16*1024**2), 1, 0, 0)
        )
        data.extend(struct.pack("=qQQiI", dst, offset, 0, 0, 0))
        try:
            fcntl.ioctl(src, _FIDEDUPERANGE, data, True)
        except OSError:
            break
        _, _, count, status, _ = struct.unpack_from("=qQQiI", data, 24)
        if status != 0 or not count or count > length-offset:
            break
        offset += count
    return offset


def reuse_git_packs(reference: Path, checkout: Path) -> PackReuseReceipt:
    """Caller must hold the service reference's shared lease."""
    receipt = PackReuseReceipt()
    source = reference / "objects" / "pack"
    packs = checkout / ".git" / "objects" / "pack"
    try:
        if any(path.is_symlink() for path in (
            reference, source.parent, source, checkout, checkout / ".git",
            packs.parent, packs,
        )):
            receipt.fallback = "unsafe_checkout_or_reference"
            return receipt
        if not source.is_dir() or not packs.is_dir():
            return receipt
        for pack in sorted(packs.iterdir()):
            if not _PACK.fullmatch(pack.name):
                continue
            stored = source / pack.name
            if not stored.exists():
                continue
            src = os.open(stored, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                fd = os.open(pack, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    original = _regular(fd)
                    if _regular(src).st_size != original.st_size:
                        continue
                    # Git packfiles are read-only. Open a private staging
                    # inode for dedupe, restoring its mode even on error.
                    mode = stat.S_IMODE(original.st_mode)
                    os.fchmod(fd, mode | stat.S_IWUSR)
                    try:
                        writable = os.open(pack, os.O_RDWR | os.O_NOFOLLOW)
                        try:
                            writable_info = _regular(writable)
                            if (writable_info.st_dev, writable_info.st_ino) != (
                                original.st_dev, original.st_ino
                            ):
                                raise OSError(errno.EINVAL, "pack changed")
                            shared = _dedupe(src, writable, original.st_size)
                        finally:
                            os.close(writable)
                    finally:
                        os.fchmod(fd, mode)
                    if shared:
                        receipt.hits += 1
                        receipt.reused_bytes += shared
                    else:
                        receipt.fallback = "different_or_unsupported"
                finally:
                    os.close(fd)
            finally:
                os.close(src)
    except OSError:
        receipt.fallback = "unavailable"
    return receipt
