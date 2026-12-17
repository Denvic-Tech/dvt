"""`SKILL.md` frontmatter rules shared by the directory reader, the archive reader and the build
script."""

import re
from dataclasses import dataclass
from typing import Any

import yaml
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from .exceptions import InvalidSkillFrontmatterError

FRONTMATTER_DELIMITER = "---"
SKILL_NAME_MAX_LENGTH = 64
SKILL_DESCRIPTION_MAX_LENGTH = 1024
_SKILL_NAME_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


@dataclass(frozen=True)
class SkillFrontmatter:
    name: str
    description: str
    version: str
    dvt_version: str | None
    data: dict[str, Any]
    """The whole parsed mapping, in file order."""


def split_frontmatter(text: str) -> tuple[str, str]:
    """Return the YAML between the delimiters and the body after the closing delimiter line.

    The body is returned exactly as written, including the line break that ends the closing
    delimiter line, so a caller can rewrite the frontmatter and keep the body byte-identical.
    """
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != FRONTMATTER_DELIMITER:
        raise InvalidSkillFrontmatterError("SKILL.md has no YAML frontmatter")
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == FRONTMATTER_DELIMITER:
            return "".join(lines[1:index]), "".join(lines[index + 1 :])
    raise InvalidSkillFrontmatterError("SKILL.md frontmatter is not closed")


def load_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse the frontmatter mapping; return it with the untouched body."""
    raw, body = split_frontmatter(text)
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        detail = ""
        mark = getattr(exc, "problem_mark", None)
        if isinstance(exc, yaml.MarkedYAMLError) and mark is not None:
            # Line numbers count the opening delimiter, as an editor shows the file.
            detail = f" ({exc.problem} at line {mark.line + 2})"
        raise InvalidSkillFrontmatterError(
            f"SKILL.md frontmatter is not valid YAML{detail}"
        ) from exc
    if not isinstance(data, dict):
        raise InvalidSkillFrontmatterError("SKILL.md frontmatter is not a mapping")
    return data, body


def parse_skill_frontmatter(
    text: str,
    *,
    directory_name: str,
    require_dvt_version: bool,
) -> SkillFrontmatter:
    """Validate the frontmatter of the `SKILL.md` in directory `directory_name`.

    `metadata.dvt_version` is required when `require_dvt_version` is set; when present it must
    be a version specifier set either way.
    """
    data, _body = load_frontmatter(text)

    name = data.get("name")
    if name != directory_name:
        raise InvalidSkillFrontmatterError(
            f"frontmatter name {name!r} differs from the directory name {directory_name!r}"
        )
    if len(name) > SKILL_NAME_MAX_LENGTH or not _SKILL_NAME_PATTERN.fullmatch(name):
        raise InvalidSkillFrontmatterError(
            f"skill name {name!r} must be at most {SKILL_NAME_MAX_LENGTH} lowercase letters, "
            "digits and single hyphens"
        )

    description = data.get("description")
    if not isinstance(description, str) or not description.strip():
        raise InvalidSkillFrontmatterError("frontmatter description is missing or empty")
    if len(description) > SKILL_DESCRIPTION_MAX_LENGTH:
        raise InvalidSkillFrontmatterError(
            f"frontmatter description is longer than {SKILL_DESCRIPTION_MAX_LENGTH} characters"
        )

    metadata = data.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    version = metadata.get("version")
    if not isinstance(version, str) or not version.strip():
        raise InvalidSkillFrontmatterError("frontmatter metadata.version is not a string")
    try:
        Version(version)
    except InvalidVersion as exc:
        raise InvalidSkillFrontmatterError(
            f"frontmatter metadata.version {version!r} is not a valid version"
        ) from exc

    dvt_version = metadata.get("dvt_version")
    if dvt_version is None and not require_dvt_version:
        return SkillFrontmatter(name, description, version, None, data)
    if not isinstance(dvt_version, str) or not dvt_version.strip():
        raise InvalidSkillFrontmatterError(
            "frontmatter metadata.dvt_version is not a string such as '>=1.24,<1.25'"
        )
    try:
        SpecifierSet(dvt_version)
    except InvalidSpecifier as exc:
        raise InvalidSkillFrontmatterError(
            f"frontmatter metadata.dvt_version {dvt_version!r} is not a version range "
            "such as '>=1.24,<1.25'"
        ) from exc
    return SkillFrontmatter(name, description, version, dvt_version, data)
