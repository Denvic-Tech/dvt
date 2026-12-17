import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[3]


def test_version_bump_cli_is_excluded_from_all_image_dependency_groups():
    packages = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))["package"]
    dvt = next(package for package in packages if package["name"] == "dvt")
    # uv expands included groups in the lock, so this also catches transitive group changes.
    groups = {
        group
        for group, dependencies in dvt["dev-dependencies"].items()
        if any(dep["name"] == "dvt-release-tools" for dep in dependencies)
    }
    assert groups == {"dev"}


def test_release_tools_extend_the_installer_without_changing_its_runtime():
    packages = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))["package"]
    groups = next(package for package in packages if package["name"] == "dvt")["dev-dependencies"]
    installer = {dep["name"] for dep in groups["installation-manager"]}
    tools = {dep["name"] for dep in groups["release-tools"]}
    assert installer <= tools
    assert "alembic" in tools - installer
    assert "pip" not in tools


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
