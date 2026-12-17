"""The host files that start an installer outside the manager, kept at the committed installer.

The saved ``host-launch.sh`` of a public installation reads ``launch-host.conf`` and runs the
saved ``host_bootstrap.py`` in the image named on the conf's second line, after checking it
against ``launch-bootstrap.sha256`` (``install.sh``, the ``ROOT_SH`` part). ``host.json`` names
the executor that ``launch`` starts. Nothing else refreshes these files after an update, so
the committed release's installer writes its own copies here. Formats must stay exactly what
the saved shell and older installers accept: a file the shell rejects stops every boot.

The functions take no locks. The caller holds ``.bootstrap/launch.lock`` and has made sure
that no operation, switch or executor runs and that this process is the committed installer.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path
from uuid import UUID

from .. import host_bootstrap
from ..domain.operation_state import ArtifactKind
from ..domain.release_manifest import StagingError, digest_of, strict_json
from ..host_bootstrap import CONTROL, LAUNCH_DIGEST, STATE, atomic_write
from ..logger import logger
from .installer_snapshot import HOST_FILES
from .release_verification import MAX_MANIFEST_BYTES
from .staging_artifacts import read_artifact

# HOST_FILES is the write order: after host.json or the conf the old script still passes its
# digest check, and only the script waits for its digest.
HOST_JSON, LAUNCH_CONFIG, SCRIPT = HOST_FILES[:3]
INSTALLER_KEYS = ("executor", "manager", "candidate")
DEFAULT_PLATFORM = "linux/amd64"
MAX_RELEASE_BYTES = 1024 * 1024
MAX_HOST_FILE_BYTES = 4 * 1024 * 1024
# ``ref_ok`` of the saved host-launch.sh for line 2 of launch-host.conf.
SHELL_IMAGE = re.compile(r"[a-z0-9][a-z0-9.:-]*/[a-z0-9._/-]+@sha256:[0-9a-f]{64}")
MANIFEST_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


class HostFilesRefused(RuntimeError):
    """The host files cannot be brought to the committed installer; nothing was changed.

    ``reason`` is ``launch_config_invalid``, ``manifest_unavailable``, ``launcher_mismatch``
    or ``write_failed`` (files before the failed one may have been written).
    """

    def __init__(self, reason: str, message: str) -> None:
        self.reason = reason
        super().__init__(message)


def own_bootstrap() -> bytes:
    """The ``host_bootstrap.py`` of the running installer."""
    return Path(host_bootstrap.__file__).read_bytes()


def read_current(config: dict) -> dict | None:
    """The committed release of this instance, or None when there is none.

    Raises StagingError or ValueError when ``current-release.json`` cannot be read.
    """
    content = read_artifact(
        Path(config["data"]) / CONTROL / "current-release.json", MAX_RELEASE_BYTES,
    )
    if content is None:
        return None
    current = strict_json(content)
    if not isinstance(current, dict) or current.get("instance") != config["instance"]:
        return None
    return current


def installer_image(current: dict) -> str:
    """The committed installer image, in a form the saved shell and ``launch`` accept."""
    images = current.get("images")
    image = images.get("installation_manager") if isinstance(images, dict) else None
    if (
        not isinstance(image, str)
        or not SHELL_IMAGE.fullmatch(image)
        or not host_bootstrap.IMAGE.fullmatch(image)
    ):
        raise HostFilesRefused(
            "launch_config_invalid", "The committed installer image cannot be saved for the host",
        )
    return image


def _existing(path: Path) -> bytes | None:
    """Read a host file the way host-launch.sh accepts it: a root-owned 0600 regular file."""
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise HostFilesRefused(
                    "launch_config_invalid", f"Unsafe owner, mode or type of {path.name}",
                )
            content = stream.read(MAX_HOST_FILE_BYTES + 1)
    except FileNotFoundError:
        if os.path.lexists(path):
            raise HostFilesRefused("launch_config_invalid", f"{path.name} is a link") from None
        return None
    except OSError:
        raise HostFilesRefused("launch_config_invalid", f"{path.name} cannot be read") from None
    if len(content) > MAX_HOST_FILE_BYTES:
        raise HostFilesRefused("launch_config_invalid", f"{path.name} is too large")
    return content


def _staging(data: Path, operation: object) -> Path | None:
    if not isinstance(operation, str):
        return None
    try:
        identifier = UUID(operation)
    except ValueError:
        return None
    if not identifier.int or str(identifier) != operation:
        return None
    return data / STATE / "artifacts" / ArtifactKind.STAGING.value / str(identifier)


def _committed_manifest(config: dict, current: dict) -> dict | None:
    """The payload of the committed release's manifest, found by its envelope digest.

    The commit record is the trust here, so neither signature nor expiry is checked.
    """
    digest = current.get("manifest_digest")
    if not isinstance(digest, str) or not MANIFEST_DIGEST.fullmatch(digest):
        return None
    data = Path(config["data"])
    candidates = [data / CONTROL / "release-catalog" / f"{digest[7:]}.json"]
    for key in ("operation", "authorized_operation"):
        if (directory := _staging(data, current.get(key))) is not None:
            candidates.append(directory / "manifest.json")
    for path in candidates:
        try:
            content = read_artifact(path, MAX_MANIFEST_BYTES)
        except StagingError:
            continue
        if content is None or digest_of(content) != digest:
            continue
        try:
            payload = strict_json(content)["payload"]
        except (ValueError, KeyError, TypeError, RecursionError):
            raise HostFilesRefused(
                "manifest_unavailable", "The committed release manifest cannot be read",
            ) from None
        return payload
    return None


def _check_launcher(config: dict, current: dict, image: str, script: bytes) -> None:
    """Refuse a script that is not the committed release's published launcher."""
    manifest = _committed_manifest(config, current)
    if manifest is None:
        logger.info("No committed release manifest found; the installer's own launcher is saved")
        return
    platform = (config.get("release_catalog") or {}).get("platform", DEFAULT_PLATFORM)
    try:
        release = manifest["platforms"][platform]
        installer = release["images"]["installation_manager"]["reference"]
        published = release["bootstrap"]
        digest, size = published["digest"], published["size"]
    except (KeyError, TypeError):
        raise HostFilesRefused(
            "manifest_unavailable", "The committed release manifest names no launcher",
        ) from None
    if installer != image:
        # A baseline, adopted or local-image installation runs another image than published.
        logger.info("The committed manifest names another installer; its own launcher is saved")
        return
    if digest_of(script) != digest or len(script) != size:
        raise HostFilesRefused(
            "launcher_mismatch", "This installer's launcher differs from the published one",
        )
    staging = _staging(Path(config["data"]), current.get("operation"))
    if staging is not None:
        try:
            staged = read_artifact(staging / "bootstrap.sh", MAX_HOST_FILE_BYTES)
        except StagingError:
            staged = None
        if staged is not None and staged != script:
            raise HostFilesRefused(
                "launcher_mismatch", "This installer's launcher differs from the staged one",
            )


def _expected(config: dict, current: dict) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """Return the present content and the expected content of every existing host file."""
    image = installer_image(current)
    control = Path(config["data"]) / CONTROL
    found = {name: _existing(control / name) for name in HOST_FILES}
    present = {name: content for name, content in found.items() if content is not None}
    if LAUNCH_DIGEST in present and SCRIPT not in present:
        raise HostFilesRefused("launch_config_invalid", "The saved launcher script is missing")
    script = own_bootstrap()
    _check_launcher(config, current, image, script)

    expected = {}
    if HOST_JSON in present:
        try:
            saved = json.loads(present[HOST_JSON])
        except (ValueError, RecursionError):
            saved = None
        if not isinstance(saved, dict) or saved.get("instance") != config["instance"]:
            raise HostFilesRefused("launch_config_invalid", "host.json is not this instance's")
        updated = {**saved, **{key: image for key in INSTALLER_KEYS if key in saved}}
        # Compared as values: a file written with other spacing is left alone when equal.
        expected[HOST_JSON] = (
            present[HOST_JSON] if updated == saved else json.dumps(updated).encode()
        )
    if LAUNCH_CONFIG in present:
        lines = present[LAUNCH_CONFIG].split(b"\n")
        # Five or six LF-terminated lines: the shell's ``read`` fails on any other layout.
        if lines[-1] != b"" or len(lines) - 1 not in (5, 6):
            raise HostFilesRefused("launch_config_invalid", "launch-host.conf has an invalid layout")
        lines[1] = image.encode("ascii")
        expected[LAUNCH_CONFIG] = b"\n".join(lines)
    if SCRIPT in present:
        expected[SCRIPT] = script
    if LAUNCH_DIGEST in present:
        expected[LAUNCH_DIGEST] = hashlib.sha256(script).hexdigest().encode("ascii")
    return present, expected


def status(config: dict, current: dict) -> list[str]:
    """Return the host files that differ from the committed installer's; reads only.

    Raises HostFilesRefused as ``refresh`` does, before any write.
    """
    present, expected = _expected(config, current)
    return [name for name in HOST_FILES if name in expected and present[name] != expected[name]]


def refresh(config: dict, current: dict) -> list[str]:
    """Point the existing host files at the committed installer and return the written names.

    Only files that exist are written, in ``HOST_FILES`` order; equal files are skipped, so a
    repeated refresh writes nothing. The caller holds ``launch.lock``. Raises
    HostFilesRefused with nothing written when a file or the committed release is not usable.
    """
    present, expected = _expected(config, current)
    control = Path(config["data"]) / CONTROL
    written = []
    for name in HOST_FILES:
        if name not in expected or present[name] == expected[name]:
            continue
        try:
            atomic_write(control / name, expected[name])
        except OSError as error:
            raise HostFilesRefused("write_failed", f"{name} could not be written: {error}") from None
        written.append(name)
    return written
