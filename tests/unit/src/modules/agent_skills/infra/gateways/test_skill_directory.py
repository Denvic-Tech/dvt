from pathlib import Path

import pytest

from src.modules.agent_skills.domain.entities import SkillSource
from src.modules.agent_skills.infra import DirectorySkillProvider

import config


def _write_skill(
    root: Path,
    directory: str,
    *,
    name: str | None = None,
    version: str | None = '"1.2.0"',
    frontmatter: str | None = None,
) -> Path:
    skill_dir = root / directory
    skill_dir.mkdir(parents=True)
    if frontmatter is None:
        lines = [f"name: {name or directory}", "description: Does things."]
        if version is not None:
            lines += ["metadata:", f"  version: {version}"]
        frontmatter = "\n".join(lines)
    (skill_dir / "SKILL.md").write_text(f"---\n{frontmatter}\n---\n\n# Body\n", encoding="utf-8")
    return skill_dir


@pytest.mark.asyncio
async def test_valid_skill_is_served_with_documents_sorted_and_skill_md_first(tmp_path) -> None:
    skill_dir = _write_skill(tmp_path, "alpha")
    (skill_dir / "references").mkdir()
    (skill_dir / "references" / "b.md").write_text("B", encoding="utf-8")
    (skill_dir / "references" / "a.md").write_text("A", encoding="utf-8")
    (skill_dir / "AAA.md").write_text("upper", encoding="utf-8")

    skills = await DirectorySkillProvider(tmp_path).list_skills()

    assert len(skills) == 1
    skill = skills[0]
    assert (skill.id, skill.description, skill.version, skill.source) == (
        "alpha", "Does things.", "1.2.0", SkillSource.BUNDLED,
    )
    assert [document.path for document in skill.documents] == [
        "SKILL.md", "AAA.md", "references/a.md", "references/b.md",
    ]
    assert skill.documents[2].content == "A"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broken",
    [
        {"frontmatter": "name: [unclosed"},
        {"frontmatter": "- just\n- a list"},
        {"name": "other-name"},
        {"version": None},
        {"version": '"not a version"'},
        {"version": "1.0"},  # a YAML float, not a string
        {"version": '""'},
    ],
    ids=[
        "broken-yaml", "not-a-mapping", "name-differs", "no-version", "unparsable-version",
        "unquoted-version", "empty-version",
    ],
)
async def test_invalid_skill_is_left_out_while_a_valid_neighbour_is_served(
    tmp_path, broken
) -> None:
    _write_skill(tmp_path, "broken", **broken)
    _write_skill(tmp_path, "valid")

    skills = await DirectorySkillProvider(tmp_path).list_skills()

    assert [skill.id for skill in skills] == ["valid"]


@pytest.mark.asyncio
async def test_skill_without_frontmatter_is_left_out(tmp_path) -> None:
    (tmp_path / "plain").mkdir()
    (tmp_path / "plain" / "SKILL.md").write_text("# No frontmatter\n", encoding="utf-8")

    assert await DirectorySkillProvider(tmp_path).list_skills() == []


@pytest.mark.asyncio
async def test_non_utf8_file_is_skipped(tmp_path) -> None:
    skill_dir = _write_skill(tmp_path, "alpha")
    (skill_dir / "image.bin").write_bytes(b"\xff\xfe\x00binary")
    (skill_dir / "notes.md").write_text("Notes", encoding="utf-8")

    skills = await DirectorySkillProvider(tmp_path).list_skills()

    assert [document.path for document in skills[0].documents] == ["SKILL.md", "notes.md"]


@pytest.mark.asyncio
async def test_symlinked_file_is_skipped(tmp_path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    skills_root = tmp_path / "skills"
    skill_dir = _write_skill(skills_root, "alpha")
    try:
        (skill_dir / "linked.md").symlink_to(outside)
    except OSError:
        pytest.skip("symbolic links are not available")

    skills = await DirectorySkillProvider(skills_root).list_skills()

    assert [document.path for document in skills[0].documents] == ["SKILL.md"]


@pytest.mark.asyncio
async def test_missing_directory_gives_an_empty_list(tmp_path) -> None:
    assert await DirectorySkillProvider(tmp_path / "absent").list_skills() == []


@pytest.mark.asyncio
async def test_subdirectory_without_skill_md_is_not_a_skill(tmp_path) -> None:
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "README.md").write_text("Not a skill", encoding="utf-8")
    _write_skill(tmp_path, "valid")

    skills = await DirectorySkillProvider(tmp_path).list_skills()

    assert [skill.id for skill in skills] == ["valid"]


@pytest.mark.asyncio
async def test_repository_bundle_serves_dvt_mcp_projects_with_every_markdown_file() -> None:
    skills_root = config.PROJECT.ROOT_DIR / ".agents" / "skills"
    skill_dir = skills_root / "dvt-mcp-projects"

    skills = {skill.id: skill for skill in await DirectorySkillProvider().list_skills()}

    assert "dvt-mcp-projects" in skills
    served = {document.path for document in skills["dvt-mcp-projects"].documents}
    assert "SKILL.md" in served
    expected = {path.relative_to(skill_dir).as_posix() for path in skill_dir.rglob("*.md")}
    assert expected <= served
