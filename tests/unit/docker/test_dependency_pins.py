import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[3]


def test_dev_lock_satisfies_legacy_runtime_requirements():
    """Production images and offline installs still consume these requirements files."""
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    versions: dict[str, set[str]] = {}
    for package in lock["package"]:
        versions.setdefault(package["name"], set()).add(package["version"])

    files = [ROOT / "requirements.txt", *sorted((ROOT / "services").glob("*/requirements.txt"))]
    for path in files:
        for line in path.read_text(encoding="utf-8").splitlines():
            spec = line.partition("#")[0].strip()
            if not spec:
                continue
            requirement = Requirement(spec)
            locked = versions.get(canonicalize_name(requirement.name), set())
            assert locked and all(version in requirement.specifier for version in locked), (
                f"{path.relative_to(ROOT)} requires {spec}, uv.lock has {sorted(locked)}"
            )
