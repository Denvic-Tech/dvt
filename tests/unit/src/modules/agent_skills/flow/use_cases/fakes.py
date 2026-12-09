"""In-memory contracts for the agent skills use-case tests.

Archives are fake: the reader maps archive bytes to the skills registered for them.
"""

from dataclasses import replace

from src.modules.agent_skills.domain.entities import (
    Skill,
    SkillDocument,
    SkillSource,
    StoredSkillBundle,
)
from src.modules.agent_skills.domain.exceptions import InvalidSkillBundleError
from src.modules.agent_skills.flow.sources import SkillSourceLoader

RUNNING = "1.24.0"


def skill(
    skill_id: str = "alpha",
    version: str = "1.0.0",
    *,
    source: SkillSource = SkillSource.IMPORTED,
    dvt_version: str | None = ">=1.24,<1.25",
) -> Skill:
    return Skill(
        id=skill_id,
        description=f"About {skill_id}.",
        version=version,
        source=source,
        documents=(SkillDocument(path="SKILL.md", content=f"{skill_id} {version}"),),
        dvt_version=dvt_version,
    )


def bundled(skill_id: str = "alpha", version: str = "1.0.0") -> Skill:
    return skill(skill_id, version, source=SkillSource.BUNDLED, dvt_version=None)


class FakeBundledProvider:
    def __init__(self, *skills: Skill) -> None:
        self.skills = list(skills)

    async def list_skills(self) -> list[Skill]:
        return list(self.skills)


class FakeRepository:
    def __init__(self) -> None:
        self.bundles: dict[SkillSource, StoredSkillBundle] = {}
        self.locked_by_others: set[SkillSource] = set()

    async def get(self, source: SkillSource) -> StoredSkillBundle | None:
        return self.bundles.get(source)

    async def save(self, bundle: StoredSkillBundle) -> None:
        self.bundles[bundle.source] = bundle

    async def delete(self, source: SkillSource) -> bool:
        return self.bundles.pop(source, None) is not None

    async def try_lock(self, source: SkillSource) -> bool:
        return source not in self.locked_by_others


class FakeReader:
    def __init__(self) -> None:
        self.contents: dict[bytes, list[Skill] | str] = {}

    def register(self, archive: bytes, *skills: Skill) -> bytes:
        self.contents[archive] = list(skills)
        return archive

    def register_invalid(self, archive: bytes, message: str) -> bytes:
        self.contents[archive] = message
        return archive

    def read(self, archive: bytes, *, source: SkillSource) -> list[Skill]:
        content = self.contents.get(archive, "unknown archive")
        if isinstance(content, str):
            raise InvalidSkillBundleError(content)
        return [replace(item, source=source) for item in content]


def loader(provider, repository, reader) -> SkillSourceLoader:
    return SkillSourceLoader(bundled=provider, repository=repository, reader=reader)
