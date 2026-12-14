"""Build the agent skills bundle that a superadmin imports into a DVT instance.

Run from the repository root through the project virtual environment:

    python -m scripts.misc.build_agent_skills_bundle [--output tmp/dvt-skills.zip]
                                                      [--dvt-version '>=1.24,<1.25']

Every skill directory under `.agents/skills/` is zipped. `metadata.dvt_version` is stamped into
each `SKILL.md` inside the archive only; the source tree is not modified. By default the range
covers the minor version in `pyproject.toml`. The archive is deterministic (sorted members,
fixed timestamps and permissions) and is checked with the reader the Gateway uses before it is
written.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import stat
import sys
import tomllib
import zipfile
from pathlib import Path

import yaml
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version

from src.modules.agent_skills.domain.entities import SKILL_ENTRY_DOCUMENT, Skill, SkillSource
from src.modules.agent_skills.domain.exceptions import InvalidSkillBundleError
from src.modules.agent_skills.infra.exceptions import InvalidSkillFrontmatterError
from src.modules.agent_skills.infra.frontmatter import FRONTMATTER_DELIMITER, load_frontmatter
from src.modules.agent_skills.infra.gateways.skill_archive import ZipSkillBundleReader
from src.modules.agent_skills.infra.gateways.skill_directory import (
    read_skill_documents,
    skill_directories,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SKILLS_DIR = REPO_ROOT / ".agents" / "skills"
DEFAULT_OUTPUT = REPO_ROOT / "tmp" / "dvt-skills.zip"
PYPROJECT_TOML = REPO_ROOT / "pyproject.toml"

_FIXED_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
_FILE_MODE = stat.S_IFREG | 0o644
_UNIX_SYSTEM = 3


class BundleBuildError(RuntimeError):
    pass


def default_dvt_version(pyproject: Path = PYPROJECT_TOML) -> str:
    """`>=X.Y,<X.(Y+1)` for the project version `X.Y.*`."""
    with pyproject.open("rb") as stream:
        version = Version(tomllib.load(stream)["project"]["version"])
    major, minor = version.release[0], version.release[1] if len(version.release) > 1 else 0
    return f">={major}.{minor},<{major}.{minor + 1}"


def stamp_dvt_version(skill_md: str, dvt_version: str) -> str:
    """Set `metadata.dvt_version` in the frontmatter; the body stays byte-identical."""
    data, body = load_frontmatter(skill_md)
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
        data["metadata"] = metadata
    metadata["dvt_version"] = dvt_version
    dumped = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=float("inf"))
    return f"{FRONTMATTER_DELIMITER}\n{dumped}{FRONTMATTER_DELIMITER}\n{body}"


def _zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=_FIXED_TIMESTAMP)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = _UNIX_SYSTEM
    info.external_attr = _FILE_MODE << 16
    return info


def build_bundle(skills_dir: Path, dvt_version: str) -> tuple[bytes, list[Skill]]:
    """Return the archive bytes and the skills the Gateway reader finds in it."""
    try:
        SpecifierSet(dvt_version)
    except InvalidSpecifier as exc:
        raise BundleBuildError(f"--dvt-version {dvt_version!r} is not a version range") from exc

    files: dict[str, bytes] = {}
    for directory in skill_directories(skills_dir):
        for document in read_skill_documents(directory):
            content = document.content
            if document.path == SKILL_ENTRY_DOCUMENT:
                try:
                    content = stamp_dvt_version(content, dvt_version)
                except InvalidSkillFrontmatterError as exc:
                    raise BundleBuildError(f"{directory / SKILL_ENTRY_DOCUMENT}: {exc}") from exc
            files[f"{directory.name}/{document.path}"] = content.encode("utf-8")
    if not files:
        raise BundleBuildError(f"No skill directory found under {skills_dir}")

    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name in sorted(files):
            archive.writestr(_zip_info(name), files[name], compresslevel=9)
    data = stream.getvalue()

    try:
        skills = ZipSkillBundleReader().read(data, source=SkillSource.IMPORTED)
    except InvalidSkillBundleError as exc:
        raise BundleBuildError(str(exc)) from exc
    return data, skills


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build the agent skills bundle zip.")
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"Archive path (default: {DEFAULT_OUTPUT.relative_to(REPO_ROOT)}).",
    )
    parser.add_argument(
        "--dvt-version",
        default=None,
        help="DVT version range to stamp, for example '>=1.24,<1.25' "
        "(default: the minor version in pyproject.toml).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, *, skills_dir: Path = DEFAULT_SKILLS_DIR) -> int:
    args = _parse_args(argv)
    dvt_version = args.dvt_version if args.dvt_version is not None else default_dvt_version()
    try:
        data, skills = build_bundle(skills_dir, dvt_version)
    except BundleBuildError as exc:
        print(f"Bundle not written: {exc}", file=sys.stderr)
        return 1

    output: Path = args.output
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(data)
    for skill in skills:
        print(f"{skill.id}  version {skill.version}  dvt_version {skill.dvt_version}")
    print(f"Archive: {output}")
    print(f"Size: {len(data)} bytes")
    print(f"SHA-256: {hashlib.sha256(data).hexdigest()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
