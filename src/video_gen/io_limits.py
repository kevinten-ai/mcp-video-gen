"""Bounded local and remote media I/O helpers."""

from __future__ import annotations

import base64
import binascii
import os
from pathlib import Path
from typing import Any

MAX_PATH_CHARS = 4_096


class DownloadTooLarge(ValueError):
    """Raised when media exceeds a local byte limit."""


def _check_declared_size(response: Any, max_bytes: int) -> None:
    declared = response.headers.get("content-length")
    if not declared:
        return
    try:
        size = int(declared)
    except (TypeError, ValueError):
        return
    if size > max_bytes:
        raise DownloadTooLarge(f"Download exceeds the {max_bytes}-byte maximum")


async def stream_to_new_file(
    response: Any, destination: Path, *, max_bytes: int
) -> int:
    """Stream to an exclusive file and remove partial output on failure."""
    _check_declared_size(response, max_bytes)
    created = False
    written = 0
    try:
        with destination.open("xb") as output:
            created = True
            async for chunk in response.aiter_bytes():
                written += len(chunk)
                if written > max_bytes:
                    raise DownloadTooLarge(
                        f"Download exceeds the {max_bytes}-byte maximum"
                    )
                output.write(chunk)
        if written == 0:
            raise ValueError("Download was empty")
        return written
    except Exception:
        if created:
            destination.unlink(missing_ok=True)
        raise


def decode_base64_limited(data: str, *, max_bytes: int, label: str) -> bytes:
    if not isinstance(data, str) or not data:
        raise ValueError(f"{label} Base64 must be a non-empty string")
    max_encoded_chars = 4 * ((max_bytes + 2) // 3)
    if len(data) > max_encoded_chars:
        raise DownloadTooLarge(f"{label} exceeds the {max_bytes}-byte maximum")
    try:
        decoded = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"Invalid {label} Base64") from exc
    if len(decoded) > max_bytes:
        raise DownloadTooLarge(f"{label} exceeds the {max_bytes}-byte maximum")
    return decoded


def save_new_bytes(destination: Path, data: bytes, *, max_bytes: int) -> int:
    if len(data) > max_bytes:
        raise ValueError(f"Media exceeds the {max_bytes}-byte maximum")
    if not data:
        raise ValueError("Media output is empty")
    created = False
    try:
        with destination.open("xb") as output:
            created = True
            return output.write(data)
    except Exception:
        if created:
            destination.unlink(missing_ok=True)
        raise


def load_local_bytes(
    file_path: str,
    *,
    max_bytes: int,
    allowed_suffixes: set[str],
    label: str,
) -> bytes:
    if not isinstance(file_path, str) or not file_path:
        raise ValueError(f"{label} path must be a non-empty string")
    if len(file_path) > MAX_PATH_CHARS:
        raise ValueError(f"{label} path exceeds the {MAX_PATH_CHARS}-character maximum")
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"{label} not found: {file_path}")
    if path.suffix.lower() not in allowed_suffixes:
        formats = ", ".join(sorted(suffix.lstrip(".") for suffix in allowed_suffixes))
        raise ValueError(f"{label} must use one of: {formats}")
    with path.open("rb") as source:
        size = os.fstat(source.fileno()).st_size
        if size <= 0:
            raise ValueError(f"{label} is empty")
        if size > max_bytes:
            raise ValueError(f"{label} exceeds the {max_bytes}-byte maximum")
        data = source.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"{label} exceeds the {max_bytes}-byte maximum")
    if len(data) != size:
        raise ValueError(f"{label} changed while it was being read")
    return data
