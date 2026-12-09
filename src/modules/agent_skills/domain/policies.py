"""Which skill copy is served: compatibility with the running DVT version, then the version."""

from collections.abc import Iterable

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from .entities import Skill, SkillSource

_SOURCE_PRECEDENCE = {source: index for index, source in enumerate(SkillSource)}


def is_dvt_version_compatible(dvt_version: str | None, running_version: str) -> bool:
    """Whether the running DVT version fits the specifier set `dvt_version`.

    The base version of the running version is compared, so a pre-release or development build
    such as `1.25.0rc1` fits `>=1.25,<1.26`. A missing or unparsable value is incompatible.
    """
    if not isinstance(dvt_version, str) or not dvt_version.strip():
        return False
    try:
        specifier = SpecifierSet(dvt_version)
        running = Version(Version(running_version).base_version)
    except (InvalidSpecifier, InvalidVersion):
        return False
    return specifier.contains(running, prereleases=True)


def is_skill_compatible(skill: Skill, running_version: str) -> bool:
    """A bundled copy always fits the image it shipped in; any other copy must declare a fit."""
    return skill.source is SkillSource.BUNDLED or is_dvt_version_compatible(
        skill.dvt_version, running_version
    )


def _rank(skill: Skill) -> tuple[Version, int]:
    # Higher version first; on equal versions the earlier source in `SkillSource` wins.
    return Version(skill.version), -_SOURCE_PRECEDENCE[skill.source]


def select_active_skills(candidates: Iterable[Skill], running_version: str) -> dict[str, Skill]:
    """Per skill ID, the compatible candidate with the highest version."""
    active: dict[str, Skill] = {}
    for skill in candidates:
        if not is_skill_compatible(skill, running_version):
            continue
        current = active.get(skill.id)
        if current is None or _rank(skill) > _rank(current):
            active[skill.id] = skill
    return active
