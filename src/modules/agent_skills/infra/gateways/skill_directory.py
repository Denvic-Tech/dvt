"""Reader of a skills directory in the Agent Skills format."""

import asyncio
import os
from collections.abc import Iterable
from pathlib import Path

from src.logger import logger

import config

from ...domain.entities import SKILL_ENTRY_DOCUMENT, Skill, SkillDocument, SkillSource
from ..exceptions import InvalidSkillDirectoryError, InvalidSkillFrontmatterError
from ..frontmatter import parse_skill_frontmatter

DEFAULT_SKILLS_DIR = config.PROJECT.ROOT_DIR / ".agents" / "skills"


class DirectorySkillProvider:
    """Serve every immediate subdirectory holding a `SKILL.md` as one skill.

    Files are read on every call: they are small, and no cache can go stale.
    """

    def __init__(self, root: Path = DEFAULT_SKILLS_DIR) -> None:
        self.root = root

    async def list_skills(self) -> list[Skill]:
        return await asyncio.to_thread(self._read_skills)

    def _read_skills(self) -> list[Skill]:
        skills: list[Skill] = []
        for directory in skill_directories(self.root):
            try:
                skills.append(self._read_skill(directory))
            except (InvalidSkillDirectoryError, InvalidSkillFrontmatterError, OSError) as exc:
                logger.error("Agent skill directory {} is left out: {}", directory, exc)
        return skills

    def _read_skill(self, directory: Path) -> Skill:
        if directory.is_symlink():
            raise InvalidSkillDirectoryError("the skill directory is a symbolic link")
        documents = read_skill_documents(directory)
        entry = next(
            (document for document in documents if document.path == SKILL_ENTRY_DOCUMENT), None
        )
        if entry is None:
            raise InvalidSkillDirectoryError(
                f"{SKILL_ENTRY_DOCUMENT} is not a readable regular UTF-8 file"
            )
        frontmatter = parse_skill_frontmatter(
            entry.content, directory_name=directory.name, require_dvt_version=False
        )
        return Skill(
            id=frontmatter.name,
            description=frontmatter.description,
            version=frontmatter.version,
            source=SkillSource.BUNDLED,
            documents=documents,
            dvt_version=frontmatter.dvt_version,
        )


def skill_directories(root: Path) -> list[Path]:
    """Immediate subdirectories of `root` that hold a `SKILL.md`, sorted by name."""
    if not root.is_dir():
        return []
    directories: list[Path] = []
    for directory in sorted(root.iterdir()):
        entry = directory / SKILL_ENTRY_DOCUMENT
        if directory.is_dir() and (entry.exists() or entry.is_symlink()):
            directories.append(directory)
    return directories


def read_skill_documents(directory: Path) -> tuple[SkillDocument, ...]:
    """Regular UTF-8 files below `directory`; symbolic links and other files are skipped."""
    documents: list[SkillDocument] = []
    # os.walk does not descend into symbolic links to directories.
    for current, _subdirectories, files in os.walk(directory):
        for file_name in files:
            path = Path(current) / file_name
            if path.is_symlink():
                logger.warning("Agent skill file {} is a symbolic link and is skipped", path)
                continue
            if not path.is_file():
                continue
            try:
                content = path.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                logger.warning("Agent skill file {} is not UTF-8 text and is skipped", path)
                continue
            relative_path = path.relative_to(directory).as_posix()
            documents.append(SkillDocument(path=relative_path, content=content))
    return sort_documents(documents)


def sort_documents(documents: Iterable[SkillDocument]) -> tuple[SkillDocument, ...]:
    """`SKILL.md` first, then by path."""
    return tuple(
        sorted(
            documents,
            key=lambda document: (document.path != SKILL_ENTRY_DOCUMENT, document.path),
        )
    )
