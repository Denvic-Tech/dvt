import io
import stat
import struct
import zipfile

import pytest

from src.modules.agent_skills.domain.entities import SkillSource
from src.modules.agent_skills.domain.exceptions import (
    InvalidSkillBundleError,
    SkillBundleTooLargeError,
)
from src.modules.agent_skills.infra.gateways.skill_archive import (
    MAX_ARCHIVE_BYTES,
    MAX_MEMBERS,
    MAX_UNCOMPRESSED_BYTES,
    ZipSkillBundleReader,
)


def skill_md(
    name: str,
    *,
    version: str = "1.0.0",
    dvt_version: str | None = ">=1.24,<1.25",
    description: str = "Does things.",
) -> str:
    lines = ["---", f"name: {name}", f"description: {description}", "metadata:"]
    lines.append(f'  version: "{version}"')
    if dvt_version is not None:
        lines.append(f'  dvt_version: "{dvt_version}"')
    return "\n".join([*lines, "---", "", f"# {name}", ""])


def make_zip(entries, *, compression=zipfile.ZIP_DEFLATED) -> bytes:
    """`entries`: (name, bytes or str) or (ZipInfo, bytes or str)."""
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression) as archive:
        for name, content in entries:
            data = content.encode("utf-8") if isinstance(content, str) else content
            archive.writestr(name, data)
    return stream.getvalue()


def valid_entries():
    return [
        ("alpha/SKILL.md", skill_md("alpha")),
        ("alpha/references/b.md", "B ü"),
        ("alpha/references/a.md", "A"),
        ("beta/SKILL.md", skill_md("beta", version="2.1.0", dvt_version=">=1.24")),
    ]


def read(archive: bytes):
    return ZipSkillBundleReader().read(archive, source=SkillSource.IMPORTED)


def assert_rejected(archive: bytes, *fragments: str, error=InvalidSkillBundleError) -> None:
    with pytest.raises(error) as raised:
        read(archive)
    for fragment in fragments:
        assert fragment in str(raised.value)


def test_valid_bundle_with_two_skills() -> None:
    skills = read(make_zip(valid_entries()))

    assert [(skill.id, skill.version, skill.dvt_version, skill.source) for skill in skills] == [
        ("alpha", "1.0.0", ">=1.24,<1.25", SkillSource.IMPORTED),
        ("beta", "2.1.0", ">=1.24", SkillSource.IMPORTED),
    ]
    assert [document.path for document in skills[0].documents] == [
        "SKILL.md", "references/a.md", "references/b.md",
    ]
    assert skills[0].documents[2].content == "B ü"


def test_directory_entries_are_accepted() -> None:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.mkdir("alpha")
        archive.mkdir("alpha/references")
        archive.writestr("alpha/SKILL.md", skill_md("alpha"))
        archive.writestr("alpha/references/a.md", "A")

    assert [skill.id for skill in read(stream.getvalue())] == ["alpha"]


def test_empty_upload_is_rejected() -> None:
    assert_rejected(b"", "empty")


def test_archive_over_the_size_limit_is_rejected() -> None:
    assert_rejected(
        b"x" * (MAX_ARCHIVE_BYTES + 1), str(MAX_ARCHIVE_BYTES), error=SkillBundleTooLargeError
    )


def test_not_a_zip_is_rejected() -> None:
    assert_rejected(b"plain text, not a zip", "not a valid zip")


def test_too_many_members_are_rejected() -> None:
    entries = [("alpha/SKILL.md", skill_md("alpha"))]
    entries += [(f"alpha/doc-{index}.md", "x") for index in range(MAX_MEMBERS)]

    assert_rejected(make_zip(entries), str(MAX_MEMBERS))


def test_declared_uncompressed_size_over_the_limit_is_rejected() -> None:
    entries = [
        ("alpha/SKILL.md", skill_md("alpha")),
        ("alpha/big.md", "a" * (MAX_UNCOMPRESSED_BYTES + 1)),
    ]

    assert_rejected(make_zip(entries), "alpha/big.md", "uncompressed")


def test_member_with_understated_size_is_rejected() -> None:
    archive = bytearray(
        make_zip([("alpha/SKILL.md", skill_md("alpha")), ("alpha/big.md", "a" * 1_000_000)])
    )
    # Central directory record of the last member: uncompressed size at offset 24.
    offset = archive.rfind(b"PK\x01\x02")
    struct.pack_into("<I", archive, offset + 24, 10)

    assert_rejected(bytes(archive), "alpha/big.md")


def test_encrypted_member_is_rejected() -> None:
    archive = bytearray(make_zip(valid_entries()))
    # General purpose flag bit 0 in the central directory record of the last member.
    offset = archive.rfind(b"PK\x01\x02")
    flags = struct.unpack_from("<H", archive, offset + 8)[0]
    struct.pack_into("<H", archive, offset + 8, flags | 0x1)

    assert_rejected(bytes(archive), "beta/SKILL.md", "encrypted")


def _with_mode(name: str, mode: int, content: str = "x") -> tuple[zipfile.ZipInfo, str]:
    info = zipfile.ZipInfo(name)
    info.external_attr = mode << 16
    return info, content


def test_symbolic_link_is_rejected() -> None:
    entries = [
        ("alpha/SKILL.md", skill_md("alpha")),
        _with_mode("alpha/link.md", stat.S_IFLNK | 0o777, "../../etc/passwd"),
    ]

    assert_rejected(make_zip(entries), "alpha/link.md", "symbolic link")


def test_special_file_is_rejected() -> None:
    entries = [
        ("alpha/SKILL.md", skill_md("alpha")),
        _with_mode("alpha/pipe", stat.S_IFIFO | 0o644),
    ]

    assert_rejected(make_zip(entries), "alpha/pipe", "special file")


def test_duplicate_member_is_rejected() -> None:
    entries = [*valid_entries(), ("alpha/references/a.md", "again")]

    with pytest.warns(UserWarning):  # zipfile warns about the duplicate when writing
        archive = make_zip(entries)

    assert_rejected(archive, "alpha/references/a.md", "more than once")


@pytest.mark.parametrize(
    ("name", "rule"),
    [
        ("/alpha/notes.md", "absolute"),
        ("C:/alpha/notes.md", "drive letter"),
        ("alpha\\notes.md", "backslash"),
        ("alpha//notes.md", "path part"),
        ("alpha/./notes.md", "path part"),
        ("alpha/../notes.md", "path part"),
    ],
)
def test_unsafe_member_path_is_rejected(name, rule) -> None:
    entries = [("alpha/SKILL.md", skill_md("alpha")), (zipfile.ZipInfo(name), "x")]

    assert_rejected(make_zip(entries), repr(name), rule)


def test_file_at_the_archive_root_is_rejected() -> None:
    entries = [*valid_entries(), ("README.md", "hello")]

    assert_rejected(make_zip(entries), "README.md", "archive root")


def test_top_level_directory_without_skill_md_is_rejected() -> None:
    entries = [*valid_entries(), ("notes/readme.md", "hello")]

    assert_rejected(make_zip(entries), "notes", "SKILL.md")


def test_file_that_is_not_utf8_text_is_rejected() -> None:
    entries = [*valid_entries(), ("alpha/image.png", b"\x89PNG\xff\xfe")]

    assert_rejected(make_zip(entries), "alpha/image.png", "UTF-8")


def test_archive_without_a_skill_is_rejected() -> None:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w"):
        pass

    assert_rejected(stream.getvalue(), "no skill")


@pytest.mark.parametrize(
    ("content", "fragment"),
    [
        (skill_md("other"), "differs from the directory name"),
        (skill_md("alpha", dvt_version=None), "dvt_version"),
        (skill_md("alpha", dvt_version="soon"), "dvt_version"),
        (skill_md("alpha", version="latest"), "metadata.version"),
        (skill_md("alpha", description="x" * 1025), "description"),
        ("# no frontmatter\n", "frontmatter"),
    ],
    ids=["name-differs", "no-dvt-version", "bad-dvt-version", "bad-version", "long-description",
         "no-frontmatter"],
)
def test_invalid_frontmatter_is_rejected_naming_the_member(content, fragment) -> None:
    assert_rejected(make_zip([("alpha/SKILL.md", content)]), "alpha/SKILL.md", fragment)


def test_skill_name_must_follow_the_naming_rule() -> None:
    name = "Alpha--Skill"

    assert_rejected(make_zip([(f"{name}/SKILL.md", skill_md(name))]), "lowercase")
