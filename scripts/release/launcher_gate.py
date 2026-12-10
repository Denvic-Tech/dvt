"""Release gate: the signed launcher asset is the host bootstrap packaged in the installer image."""

import io
import re
import tarfile
from collections.abc import Callable

# services/installation_manager/Dockerfile: WORKDIR /app and
# COPY services/installation_manager /app/services/installation_manager.
IMAGE_LAUNCHER = "/app/services/installation_manager/host_bootstrap.py"
LIMIT = 4 * 1024 * 1024


def image_file(
    docker: Callable[..., bytes], reference: str, path: str, limit: int = LIMIT,
) -> bytes:
    """Copy one regular file out of an image; a created container never runs anything."""
    container = docker("create", "--platform", "linux/amd64", reference).decode("ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", container):
        raise ValueError("Docker did not report the created container")
    try:
        archive = docker("cp", f"{container}:{path}", "-")
    finally:
        docker("rm", "--volumes", container)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as stream:
        members = stream.getmembers()
        if len(members) != 1 or not members[0].isreg() or members[0].size > limit:
            raise ValueError("Expected one regular image file within the size limit")
        content = stream.extractfile(members[0]).read()
    if len(content) != members[0].size:
        raise ValueError("The image file is truncated")
    return content


def check_launcher(asset: bytes, image_copy: bytes) -> None:
    if asset != image_copy:
        raise ValueError("The signed launcher differs from the installer image's host bootstrap")
