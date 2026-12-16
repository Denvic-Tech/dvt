"""Install only additional wheels. Host and previously installed packages are immutable."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import sysconfig
import tempfile
from importlib import metadata
from pathlib import Path, PurePosixPath
from urllib.parse import urldefrag, urlsplit
from zipfile import ZipFile

from filelock import FileLock
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name, parse_wheel_filename

_PIP = [sys.executable, "-m", "pip", "--disable-pip-version-check"]


def _inventory() -> dict[str, str]:
    return {canonicalize_name(dist.name): dist.version for dist in metadata.distributions()}


def _check_wheels(wheels: list[Path], installed: dict[str, str]) -> None:
    """Detect import collisions even between distributions with unrelated names."""
    owners = metadata.packages_distributions()
    for wheel in wheels:
        name, *_ = parse_wheel_filename(wheel.name)
        if name in installed:
            raise ValueError(f"Refusing to replace installed package {name}")
        with ZipFile(wheel) as archive:
            for entry in archive.namelist():
                parts = PurePosixPath(entry).parts
                if not parts or parts[0].endswith(".dist-info"):
                    continue
                if parts[0].endswith(".data"):
                    if len(parts) < 3 or parts[1] not in {"purelib", "platlib"}:
                        continue
                    parts = parts[2:]
                root = parts[0].split(".", 1)[0]
                if not root or root == "__pycache__":
                    continue
                existing = owners.setdefault(root, [name])
                if existing != [name]:
                    raise ValueError(
                        f"Refusing {name}: import {root} already provided by {', '.join(existing)}"
                    )


def verify_requirements(requirements: list[str]) -> None:
    installed = _inventory()
    for value in requirements:
        req = Requirement(value)
        if req.marker and not req.marker.evaluate():
            continue
        version = installed.get(canonicalize_name(req.name))
        if not version or not req.specifier.contains(version, prereleases=True):
            raise ValueError(f"Unsatisfied requirement {req}, installed {version}")


def _pip(*args: str) -> None:
    # An ambient pip target, requirements file or upgrade flag must not change
    # what the resolver checked. Preserve configured package indexes and TLS.
    env = os.environ.copy()
    for key in (
        "TARGET",
        "USER",
        "PREFIX",
        "ROOT",
        "IGNORE_INSTALLED",
        "FORCE_REINSTALL",
        "REQUIREMENT",
        "UPGRADE",
        "DRY_RUN",
        "CONSTRAINT",
    ):
        env.pop(f"PIP_{key}", None)
    subprocess.run([*_PIP, *args], env=env, check=True, timeout=300)


def install(arguments: list[str]) -> None:
    # All callers use the same interpreter and site directory. Serialize the
    # inventory/plan/install sequence across concurrent migration and loader jobs.
    lock = Path(sysconfig.get_path("purelib")) / ".dvt-dependencies.lock"
    with FileLock(str(lock), timeout=600), tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        installed = _inventory()
        constraints = directory / "host.txt"
        constraints.write_text(
            "".join(f"{name}=={version}\n" for name, version in sorted(installed.items())),
            encoding="utf-8",
        )
        report = directory / "plan.json"
        _pip(
            "install",
            "--dry-run",
            "--only-binary=:all:",
            "--report",
            str(report),
            "--constraint",
            str(constraints),
            *arguments,
        )
        planned = json.loads(report.read_text(encoding="utf-8"))["install"]
        if not planned:
            return

        # Download exactly the wheels pip resolved. Never re-resolve them after
        # checking file ownership, including when using an offline wheelhouse.
        sources = []
        for item in planned:
            info = item["download_info"]
            url = urldefrag(info["url"]).url
            if urlsplit(url).scheme not in {"file", "https"} or not urlsplit(url).path.endswith(
                ".whl"
            ):
                raise ValueError("Expected a local or HTTPS wheel")
            if "--no-index" in arguments and urlsplit(url).scheme != "file":
                raise ValueError("Offline resolution returned a remote dependency")
            sha = info["archive_info"]["hashes"]["sha256"]
            sources.append(f"{url}#sha256={sha}")
        _pip("download", "--no-index", "--no-deps", "--require-hashes", "--dest", tmp, *sources)
        wheels = sorted(directory.glob("*.whl"))
        if len(wheels) != len(planned):
            raise ValueError("Resolved wheel inventory is incomplete")
        _check_wheels(wheels, installed)
        _pip("install", "--no-index", "--no-deps", *(str(wheel) for wheel in wheels))
        after = _inventory()
        if any(after.get(key) != version for key, version in installed.items()):
            raise ValueError("Host package versions changed during installation")
        verify_requirements(
            [f"{item['metadata']['name']}=={item['metadata']['version']}" for item in planned]
        )


if __name__ == "__main__":
    install(sys.argv[1:])
