"""Bounded .dvtx input for MCP's JSON transport."""

import asyncio
import base64
import hashlib
import io
import shutil
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from src.modules.extension_management.flow.providers import ExtensionManagementProvider
from src.modules.extension_management.infra.packages.artifact import cleanup_staged_packages

import config

from .errors import AIMCPHTTPError

# A base64-encoded chunk and the JSON-RPC envelope must fit in a 4 MiB request.
MAX_CHUNK_BYTES = 2 * 1024 * 1024


def _decode_chunk(content_base64: str) -> bytes:
    if not isinstance(content_base64, str) or not content_base64:
        raise AIMCPHTTPError(422, "INVALID_ARGUMENTS", "Provide a non-empty base64 chunk.")
    limit = min(MAX_CHUNK_BYTES, config.EXTENSIONS.PACKAGE_MAX_SIZE_BYTES)
    if len(content_base64) <= 4 * ((limit + 2) // 3):
        try:
            data = base64.b64decode(content_base64, validate=True)
        except ValueError as exc:
            raise AIMCPHTTPError(422, "INVALID_ARGUMENTS", "Invalid base64 chunk.") from exc
        if len(data) <= limit:
            return data
    raise AIMCPHTTPError(413, "EXTENSION_PACKAGE_TOO_LARGE", "Upload chunk exceeds the size limit.")


def _partial_dir(token_id: str, upload_id: str) -> Path:
    # Keep abandoned uploads under the existing package TTL cleanup. Only the
    # originating token can continue an upload, and no client path is used.
    key = hashlib.sha256(f"{token_id}:{upload_id}".encode()).hexdigest()
    return Path(config.EXTENSIONS.EXTENSIONS_DATA_DIR) / ".staging" / f"mcp-{key}"


def _append_chunk(token_id: str, upload_id: str | None, data: bytes) -> tuple[Path, str, int]:
    next_id = uuid4().hex
    directory = _partial_dir(token_id, next_id)
    directory.mkdir(parents=True)
    path = directory / "upload.part"
    try:
        if upload_id is None:
            cleanup_staged_packages()
        else:
            # Atomically consume the previous ID. Concurrent or repeated requests
            # cannot append the same chunk twice.
            previous = _partial_dir(token_id, upload_id)
            try:
                (previous / "upload.part").rename(path)
            except FileNotFoundError as exc:
                raise AIMCPHTTPError(
                    404,
                    "EXTENSION_UPLOAD_NOT_FOUND",
                    "Upload expired or already continued.",
                ) from exc
            previous.rmdir()
        with path.open("ab") as stream:
            if stream.tell() + len(data) > config.EXTENSIONS.PACKAGE_MAX_SIZE_BYTES:
                raise AIMCPHTTPError(
                    413,
                    "EXTENSION_PACKAGE_TOO_LARGE",
                    "Package exceeds the size limit.",
                )
            stream.write(data)
            return path, next_id, stream.tell()
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise


async def preview_dvtx(
    manager: ExtensionManagementProvider,
    token_id: str,
    content_base64: str,
    upload_id: str | None,
    final: bool,
) -> dict[str, Any]:
    data = _decode_chunk(content_base64)
    if final and upload_id is None:
        return asdict(await manager.preview_uploaded_package(io.BytesIO(data), "extension.dvtx"))

    path, next_id, size = await asyncio.to_thread(_append_chunk, token_id, upload_id, data)
    if not final:
        return {"upload_id": next_id, "received_bytes": size}
    try:
        with path.open("rb") as stream:
            return asdict(await manager.preview_uploaded_package(stream, "extension.dvtx"))
    finally:
        shutil.rmtree(path.parent, ignore_errors=True)
