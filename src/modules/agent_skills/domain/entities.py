from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

SKILL_ENTRY_DOCUMENT = "SKILL.md"


class SkillSource(StrEnum):
    """Where a skill copy comes from; the member order is the tie-break order on equal versions."""

    BUNDLED = "bundled"
    IMPORTED = "imported"
    FETCHED = "fetched"


@dataclass(frozen=True)
class SkillDocument:
    path: str
    """Path relative to the skill directory in POSIX form, e.g. `references/build-graph.md`."""
    content: str


@dataclass(frozen=True)
class Skill:
    id: str
    description: str
    version: str
    source: SkillSource
    documents: tuple[SkillDocument, ...]
    dvt_version: str | None = None
    """Specifier set of the DVT versions the skill fits; a bundled copy needs none."""

    def resolve_document(self, name: str) -> SkillDocument | None:
        """Find a document by its exact path, else by a bare file name unique in this skill.

        Reference documents link each other by bare file name, so `build-graph.md` finds
        `references/build-graph.md`. Only loaded documents are searched; no path can escape.
        """
        for document in self.documents:
            if document.path == name:
                return document
        if "/" in name:
            return None
        matches = [
            document for document in self.documents if document.path.rsplit("/", 1)[-1] == name
        ]
        return matches[0] if len(matches) == 1 else None


@dataclass(frozen=True)
class SkillDocumentResult:
    skill_id: str
    version: str
    document: SkillDocument


@dataclass(frozen=True)
class StoredSkillBundle:
    """A skill bundle archive kept for one source, with how it arrived."""

    source: SkillSource
    archive: bytes
    sha256: str
    file_name: str | None
    received_at: datetime
    received_by_user_id: str | None


@dataclass(frozen=True)
class SourceContent:
    """What one source holds right now.

    `error` is set when the source holds a bundle that no longer validates; it then holds no
    skills.
    """

    source: SkillSource
    skills: tuple[Skill, ...]
    bundle: StoredSkillBundle | None = None
    error: str | None = None
