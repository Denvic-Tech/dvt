"""Reader of a skill bundle: a zip with one Agent Skills directory per skill at its root.

The archive is read in memory and never extracted. Any violation rejects the whole bundle with
one sentence naming the member and the rule.
"""

import io
import re
import stat
import zipfile
import zlib

from ...domain.entities import SKILL_ENTRY_DOCUMENT, Skill, SkillDocument, SkillSource
from ...domain.exceptions import InvalidSkillBundleError, SkillBundleTooLargeError
from ..exceptions import InvalidSkillFrontmatterError
from ..frontmatter import parse_skill_frontmatter
from .skill_directory import sort_documents

MAX_ARCHIVE_BYTES = 2 * 1024 * 1024
MAX_MEMBERS = 200
MAX_UNCOMPRESSED_BYTES = 8 * 1024 * 1024

_DRIVE_LETTER = re.compile(r"^[A-Za-z]:")
_ENCRYPTED_FLAG = 0x1


class ZipSkillBundleReader:
    def read(self, archive: bytes, *, source: SkillSource) -> list[Skill]:
        if not archive:
            raise InvalidSkillBundleError("The skill bundle is empty.")
        if len(archive) > MAX_ARCHIVE_BYTES:
            raise SkillBundleTooLargeError(
                f"The skill bundle is {len(archive)} bytes; the limit is {MAX_ARCHIVE_BYTES} "
                "bytes."
            )
        try:
            bundle = zipfile.ZipFile(io.BytesIO(archive))
        except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, EOFError) as exc:
            raise InvalidSkillBundleError("The skill bundle is not a valid zip archive.") from exc
        with bundle:
            skills = _read_members(bundle)
        if not skills:
            raise InvalidSkillBundleError("The skill bundle contains no skill directory.")
        return [_build_skill(skill_id, files, source) for skill_id, files in sorted(skills.items())]


def _read_members(bundle: zipfile.ZipFile) -> dict[str, dict[str, str]]:
    """File contents by skill directory, then by path relative to that directory."""
    members = bundle.infolist()
    if len(members) > MAX_MEMBERS:
        raise InvalidSkillBundleError(
            f"The skill bundle has {len(members)} members; the limit is {MAX_MEMBERS}."
        )

    skills: dict[str, dict[str, str]] = {}
    seen: set[str] = set()
    declared_total = 0
    read_total = 0
    for member in members:
        name = member.filename
        parts = _member_parts(member)
        normalized = "/".join(parts)
        if normalized in seen:
            raise InvalidSkillBundleError(f"Member {name!r} appears more than once in the bundle.")
        seen.add(normalized)

        if member.flag_bits & _ENCRYPTED_FLAG:
            raise InvalidSkillBundleError(
                f"Member {name!r} is encrypted; encrypted members are not allowed."
            )
        _check_file_type(member)

        files = skills.setdefault(parts[0], {})
        if member.is_dir():
            continue
        if len(parts) == 1:
            raise InvalidSkillBundleError(
                f"Member {name!r} is a file at the archive root; every file must be inside a "
                "skill directory."
            )

        declared_total += member.file_size
        if declared_total > MAX_UNCOMPRESSED_BYTES:
            raise _uncompressed_limit_error(name)
        content = _read_member(bundle, member, MAX_UNCOMPRESSED_BYTES - read_total)
        read_total += len(content)
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidSkillBundleError(
                f"Member {name!r} is not UTF-8 text; a skill holds text files only."
            ) from exc
        files["/".join(parts[1:])] = text
    return skills


def _member_parts(member: zipfile.ZipInfo) -> list[str]:
    name = member.filename
    if "\\" in name:
        raise InvalidSkillBundleError(
            f"Member {name!r} contains a backslash; use '/' as the path separator."
        )
    if name.startswith("/"):
        raise InvalidSkillBundleError(f"Member {name!r} has an absolute path.")
    if _DRIVE_LETTER.match(name):
        raise InvalidSkillBundleError(f"Member {name!r} starts with a drive letter.")
    parts = (name[:-1] if member.is_dir() else name).split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise InvalidSkillBundleError(
            f"Member {name!r} has an empty, '.' or '..' path part."
        )
    return parts


def _check_file_type(member: zipfile.ZipInfo) -> None:
    mode = member.external_attr >> 16
    file_type = stat.S_IFMT(mode)
    if not file_type:
        return
    if stat.S_ISLNK(mode):
        raise InvalidSkillBundleError(
            f"Member {member.filename!r} is a symbolic link; symbolic links are not allowed."
        )
    expected = stat.S_IFDIR if member.is_dir() else stat.S_IFREG
    if file_type != expected:
        raise InvalidSkillBundleError(
            f"Member {member.filename!r} is not a regular file or directory; special files are "
            "not allowed."
        )


def _read_member(bundle: zipfile.ZipFile, member: zipfile.ZipInfo, remaining: int) -> bytes:
    try:
        with bundle.open(member) as stream:
            content = stream.read(remaining + 1)
    except (zipfile.BadZipFile, NotImplementedError, ValueError, EOFError, zlib.error) as exc:
        raise InvalidSkillBundleError(
            f"Member {member.filename!r} cannot be read: the archive is corrupt or uses an "
            "unsupported compression method."
        ) from exc
    if len(content) > remaining:
        raise _uncompressed_limit_error(member.filename)
    return content


def _uncompressed_limit_error(name: str) -> InvalidSkillBundleError:
    return InvalidSkillBundleError(
        f"Member {name!r} takes the uncompressed size of the bundle over the limit of "
        f"{MAX_UNCOMPRESSED_BYTES} bytes."
    )


def _build_skill(skill_id: str, files: dict[str, str], source: SkillSource) -> Skill:
    entry = files.get(SKILL_ENTRY_DOCUMENT)
    if entry is None:
        raise InvalidSkillBundleError(
            f"Directory {skill_id!r} has no {SKILL_ENTRY_DOCUMENT}; every top-level directory "
            "must be a skill."
        )
    try:
        frontmatter = parse_skill_frontmatter(
            entry, directory_name=skill_id, require_dvt_version=True
        )
    except InvalidSkillFrontmatterError as exc:
        raise InvalidSkillBundleError(
            f"Member '{skill_id}/{SKILL_ENTRY_DOCUMENT}' is invalid: {exc}."
        ) from exc
    return Skill(
        id=frontmatter.name,
        description=frontmatter.description,
        version=frontmatter.version,
        source=source,
        documents=sort_documents(
            SkillDocument(path=path, content=content) for path, content in files.items()
        ),
        dvt_version=frontmatter.dvt_version,
    )
