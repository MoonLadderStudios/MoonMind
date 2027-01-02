"""Version-one ordered review set submission contract.

Only explicit workspace files are read, with a per-file and total bound. The
submission service validates all bytes before linking a set to its workflow.
"""

from __future__ import annotations

import hashlib
import json
import struct
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_REVIEW_FILE_BYTES = 32 * 1024 * 1024
MAX_REVIEW_SET_BYTES = 128 * 1024 * 1024
MAX_REVIEW_ITEMS = 32
MAX_REVIEW_SETS_PER_RUN = 32
REVIEW_OUTPUT = "reviewOutput"
REVIEW_SET_LINK = "review.set"
REVIEW_ITEM_LINK = "review.item"


class ReviewSubmissionError(ValueError):
    """An agent-addressable invalid set or unsafe source."""


def review_requested(parameters: dict) -> bool:
    return parameters.get(REVIEW_OUTPUT) is True


def workspace_file_path(value: str) -> str:
    # No path expansion, relative traversal (including encoded separators),
    # absolute paths, URL, NUL/control characters, or credential metadata dirs.
    parts = value.split("/")
    if (
        not value
        or len(value) > 512
        or any(x in value for x in ("\\", ":", "%"))
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
        or any(
            part in {"", ".", "..", ".git", ".ssh", ".aws", ".env"} for part in parts
        )
        or any(part.startswith(".env.") for part in parts)
    ):
        raise ValueError("must be a safe relative workspace file path")
    return value


class ReviewItemInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=512)
    label: str = Field(min_length=1, max_length=120)
    note: str | None = Field(default=None, max_length=2000)
    preview_path: str | None = Field(default=None, alias="previewPath", max_length=512)

    @field_validator("path", "preview_path")
    @classmethod
    def check_path(cls, value: str | None) -> str | None:
        return workspace_file_path(value) if value is not None else value


class ReviewSetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    submission_id: str = Field(alias="submissionId", pattern=r"^[A-Za-z0-9_-]{8,80}$")
    title: str = Field(min_length=1, max_length=200)
    note: str | None = Field(default=None, max_length=4000)
    kind: Literal["images", "audio", "3d", "documents"]
    items: list[ReviewItemInput] = Field(min_length=1, max_length=MAX_REVIEW_ITEMS)
    previous_set_ref: str | None = Field(
        default=None,
        alias="previousSetRef",
        pattern=r"^art_[A-Za-z0-9_-]+$",
        max_length=200,
    )


_KIND_TYPES = {
    "images": {"image/png", "image/jpeg", "image/webp", "image/gif", "image/avif"},
    "audio": {"audio/wav", "audio/mpeg", "audio/ogg", "audio/flac", "audio/mp4"},
    "3d": {"model/gltf-binary"},
    "documents": {"text/markdown", "text/plain", "application/pdf"},
}
_EXECUTABLE_SUFFIXES = {
    ".exe",
    ".dll",
    ".so",
    ".dylib",
    ".msi",
    ".com",
    ".bat",
    ".cmd",
    ".sh",
    ".ps1",
    ".apk",
    ".app",
    ".js",
    ".mjs",
    ".py",
}


def viewer_type(path: str, content: bytes) -> str | None:
    suffix = PurePosixPath(path).suffix.lower()
    if suffix == ".png" and content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if suffix in {".jpg", ".jpeg"} and content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if suffix == ".webp" and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    if suffix == ".gif" and content[:6] in {b"GIF87a", b"GIF89a"}:
        return "image/gif"
    if (
        suffix == ".avif"
        and content[4:8] == b"ftyp"
        and content[8:12] in {b"avif", b"avis"}
    ):
        return "image/avif"
    if suffix == ".wav" and content[:4] == b"RIFF" and content[8:12] == b"WAVE":
        return "audio/wav"
    if suffix == ".mp3" and (
        content[:3] == b"ID3"
        or len(content) > 1
        and content[0] == 0xFF
        and content[1] & 0xE0 == 0xE0
    ):
        return "audio/mpeg"
    if suffix == ".ogg" and content.startswith(b"OggS"):
        return "audio/ogg"
    if suffix == ".flac" and content.startswith(b"fLaC"):
        return "audio/flac"
    if suffix == ".m4a" and content[4:8] == b"ftyp":
        return "audio/mp4"
    if suffix == ".glb" and len(content) >= 12 and content[:4] == b"glTF":
        version, size = struct.unpack_from("<II", content, 4)
        if version != 2 or size != len(content) or len(content) < 20:
            return None
        json_size, chunk_type = struct.unpack_from("<I4s", content, 12)
        end = 20 + json_size
        if (
            chunk_type != b"JSON"
            or json_size % 4
            or end > size
            or json_size > 4 * 1024 * 1024
        ):
            return None
        try:
            document = json.loads(content[20:end])
            if document["asset"]["version"] != "2.0":
                return None
            # A GLB viewable copy must not cause a later viewer to retrieve
            # external resources. Binary payloads remain byte-for-byte intact.
            pending = [document]
            while pending:
                nested = pending.pop()
                if isinstance(nested, dict):
                    uri = nested.get("uri")
                    if uri is not None and (
                        not isinstance(uri, str) or not uri.startswith("data:")
                    ):
                        return None
                    pending.extend(nested.values())
                elif isinstance(nested, list):
                    pending.extend(nested)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return None
        if end != size:
            if end + 8 > size:
                return None
            binary_size, binary_type = struct.unpack_from("<I4s", content, end)
            if (
                binary_type != b"BIN\0"
                or binary_size % 4
                or end + 8 + binary_size != size
            ):
                return None
        return "model/gltf-binary"
    if suffix == ".pdf" and content.startswith(b"%PDF-"):
        return "application/pdf"
    if suffix in {".md", ".markdown", ".txt"} and b"\0" not in content:
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            return None
        return "text/plain" if suffix == ".txt" else "text/markdown"
    return None


@dataclass(frozen=True, slots=True)
class ReviewFile:
    path: str
    content_type: str
    body: bytes

    @property
    def name(self) -> str:
        return PurePosixPath(self.path).name


@dataclass(frozen=True, slots=True)
class PreparedReviewItem:
    label: str
    note: str | None
    original: ReviewFile
    preview: ReviewFile | None


async def prepare_review_set(
    submitted: ReviewSetInput,
    read_file: Callable[[str, int], Awaitable[bytes]],
) -> list[PreparedReviewItem]:
    """Read all originals/copies under bounded workspace authority, then validate."""
    prepared: list[PreparedReviewItem] = []
    total = 0

    async def read(path: str, *, viewable: bool) -> ReviewFile:
        nonlocal total
        limit = min(MAX_REVIEW_FILE_BYTES, MAX_REVIEW_SET_BYTES - total)
        if limit <= 0:
            raise ReviewSubmissionError(f"{path}: review set exceeds total size limit")
        try:
            content = await read_file(path, limit)
        except ReviewSubmissionError:
            raise
        except FileNotFoundError as exc:
            raise ReviewSubmissionError(
                f"{path}: file not found in the authorized workspace"
            ) from exc
        except Exception as exc:
            raise ReviewSubmissionError(
                f"{path}: workspace file unavailable or unreadable"
            ) from exc
        if not isinstance(content, bytes) or not content:
            raise ReviewSubmissionError(f"{path}: empty or invalid file")
        if len(content) > limit:
            raise ReviewSubmissionError(
                f"{path}: file exceeds the {limit}-byte size limit"
            )
        total += len(content)
        if PurePosixPath(path).suffix.lower() in _EXECUTABLE_SUFFIXES:
            raise ReviewSubmissionError(f"{path}: executable file cannot be submitted")
        content_type = viewer_type(path, content)
        if viewable and content_type not in _KIND_TYPES[submitted.kind]:
            raise ReviewSubmissionError(
                f"{path}: unsupported {submitted.kind} viewer type; supply a viewable copy"
            )
        # Unviewable original remains download-only; never trust the caller's MIME.
        return ReviewFile(path, content_type or "application/octet-stream", content)

    for item in submitted.items:
        original = await read(item.path, viewable=item.preview_path is None)
        preview = (
            await read(item.preview_path, viewable=True)
            if item.preview_path is not None
            else None
        )
        if preview and preview.path == original.path:
            raise ReviewSubmissionError(
                f"{item.path}: viewable copy must be a different file"
            )
        prepared.append(PreparedReviewItem(item.label, item.note, original, preview))
    return prepared


def submission_digest(submitted: ReviewSetInput) -> str:
    return hashlib.sha256(
        json.dumps(
            submitted.model_dump(by_alias=True), sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


REVIEW_INSTRUCTIONS = """\n\nMoonMind review output contract (required):
Submit one or more ordered review sets after creating the files in your own workspace.
Use POST "$MOONMIND_URL/mcp/tools/call" with Content-Type: application/json,
X-MoonMind-Mcp-Tools: v1, and Authorization: Bearer <read privately from
$MOONMIND_REVIEW_TOOLS_BEARER_TOKEN_FILE; never print it>. Send tool "review.submit"
with arguments {submissionId, title, kind, note?, previousSetRef?, items:[{path,label,note?,previewPath?}]}.
Use a stable submissionId (8–80 letters/digits/_/-; retry the same request with the same id).
Kinds: images (PNG/JPEG/WebP/GIF/AVIF), audio (WAV/MP3/Ogg/FLAC/M4A), 3d (GLB),
documents (Markdown/plain text/PDF). Each file ≤32 MiB and all files/copies ≤128 MiB.
Use workspace-relative paths only. Attach a viewable copy for an unsupported original.
Correct any tool errors before completing. A saved report does not submit a review set;
a successful submission returns a review set reference and never pauses the run.
"""
