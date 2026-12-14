"""The fixed primitives an installer applies to a release newer than itself.

This module is imported by bare actions that must start fast, so it may use only the
standard library and ``packaging.version``. A released installer cannot be patched in the
field: reading here tolerates any addition and relies only on the few values named below.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from packaging.version import Version

KERNEL = 1
JOURNAL_FORMATS = (1,)
# Version 1 of the offline installer step: the target installer prepares an offline update
# from the bundle that the command-line tool published (application/installer_step.py).
OFFLINE_STEP = 1
INSTALLER_INFO_FORMAT = 1
INSTALLER_INFO_MAX_BYTES = 4096

RELEASE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.+-]{0,127}$"
VERSION_PATTERN = r"^[0-9]+\.[0-9]+\.[0-9]+(?:-?rc[1-9][0-9]*)?$"
IMAGE_REFERENCE_MAX_LENGTH = 320
IMAGE_REFERENCE_PATTERN = (
    r"^[a-z0-9][a-z0-9.-]*(?::[0-9]+)?"
    r"(?:/[a-z0-9]+(?:[._-]+[a-z0-9]+)*)+@sha256:[0-9a-f]{64}$"
)


class HeaderError(ValueError):
    """The signed payload does not provide a readable release header."""


class MissingPlatform(HeaderError):
    """The signed payload provides no release for the requested platform."""


@dataclass(frozen=True)
class Header:
    release_id: str
    version: str
    channel: str
    installer_image: str
    minimum_preparer_version: str


class InstallerInfoError(ValueError):
    """The ``installer-info`` output of an installer image cannot be read."""


@dataclass(frozen=True)
class InstallerInfo:
    version: str
    kernels: tuple[int, ...]
    journal_formats: tuple[int, ...]
    offline_steps: tuple[int, ...] = ()


def installer_version() -> str:
    project = Path(__file__).parents[2] / "pyproject.toml"
    return tomllib.loads(project.read_text(encoding="utf-8"))["project"]["version"]


def _member(value: object, key: str) -> object:
    if not isinstance(value, dict):
        raise HeaderError(f"The manifest does not provide {key}")
    return value.get(key)


def _text(value: object, key: str, pattern: str) -> str:
    text = _member(value, key)
    if not isinstance(text, str) or re.fullmatch(pattern, text) is None:
        raise HeaderError(f"The manifest does not provide a valid {key}")
    return text


def read_header(payload: object, platform: str) -> Header:
    """Read the header of a payload whose signature has already been verified."""
    release_id = _text(payload, "release_id", RELEASE_ID_PATTERN)
    version = _text(payload, "version", VERSION_PATTERN)
    channel = _member(payload, "channel")
    if not isinstance(channel, str) or not channel:
        raise HeaderError("The manifest does not provide a valid channel")
    minimum = _text(
        _member(payload, "compatibility"), "minimum_preparer_version", VERSION_PATTERN
    )
    platforms = _member(payload, "platforms")
    if not isinstance(platforms, dict):
        raise HeaderError("The manifest does not provide valid platforms")
    if platform not in platforms:
        raise MissingPlatform(f"The manifest provides no release for {platform}")
    image = _member(_member(platforms[platform], "images"), "installation_manager")
    reference = _text(image, "reference", IMAGE_REFERENCE_PATTERN)
    registry = reference.partition("/")[0]
    if len(reference) > IMAGE_REFERENCE_MAX_LENGTH or ("." not in registry and ":" not in registry):
        raise HeaderError("The installer image reference requires an explicit registry")
    return Header(release_id, version, channel, reference, minimum)


def kernel_allows(installer: str, minimum: str) -> bool:
    return Version(installer) >= Version(minimum)


def same_version(left: str, right: str) -> bool:
    """Compare two release versions; ``1.25.0rc1`` and ``1.25.0-rc1`` name the same release."""
    return Version(left) == Version(right)


def _numbers(value: object, key: str) -> tuple[int, ...]:
    if not isinstance(value, list) or any(type(item) is not int for item in value):
        raise InstallerInfoError(f"installer-info does not provide valid {key}")
    return tuple(value)


def parse_installer_info(text: str) -> InstallerInfo:
    """Read the single JSON line that ``installer-info`` prints; unknown keys are ignored."""
    if not isinstance(text, str) or len(text.encode("utf-8")) > INSTALLER_INFO_MAX_BYTES:
        raise InstallerInfoError("installer-info printed no bounded text")
    lines = text.splitlines()
    if len(lines) != 1:
        raise InstallerInfoError("installer-info must print exactly one line")
    try:
        value = json.loads(lines[0])
    except (ValueError, RecursionError):
        raise InstallerInfoError("installer-info printed no JSON") from None
    if not isinstance(value, dict):
        raise InstallerInfoError("installer-info printed no JSON object")
    format_ = value.get("format")
    if type(format_) is not int or format_ != INSTALLER_INFO_FORMAT:
        raise InstallerInfoError("Unsupported installer-info format")
    version = value.get("version")
    if not isinstance(version, str) or re.fullmatch(VERSION_PATTERN, version) is None:
        raise InstallerInfoError("installer-info does not provide a valid version")
    return InstallerInfo(
        version,
        _numbers(value.get("kernels"), "kernels"),
        _numbers(value.get("journal_formats"), "journal formats"),
        # Installers before the offline step print no such key.
        _numbers(value["offline_steps"], "offline steps") if "offline_steps" in value else (),
    )
