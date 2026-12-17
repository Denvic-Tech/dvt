import hashlib
import io
import zipfile
from pathlib import Path

import pytest
from scripts.misc import build_agent_skills_bundle as script

from src.modules.agent_skills.domain.entities import SkillSource
from src.modules.agent_skills.infra.gateways.skill_archive import ZipSkillBundleReader

BODY = "\n# Alpha\r\n\nKeep  this body *exactly*: ---\n\ttabs and trailing spaces   \n"


def _write_skill(root: Path, skill_id: str, frontmatter: str, body: str = BODY) -> Path:
    skill_dir = root / skill_id
    (skill_dir / "references").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\n{frontmatter}---{body}", encoding="utf-8", newline=""
    )
    (skill_dir / "references" / "notes.md").write_text("Notes ü\n", encoding="utf-8")
    return skill_dir


@pytest.fixture
def skills_dir(tmp_path) -> Path:
    root = tmp_path / "skills"
    _write_skill(
        root,
        "alpha",
        'name: alpha\ndescription: "Does: things, ünïcode and a very long line '
        + "x" * 200
        + '"\nmetadata:\n  version: "1.2.0"\n  author: someone\n',
    )
    return root


def _members(archive: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        return {info.filename: bundle.read(info) for info in bundle.infolist()}


def test_bundle_stamps_the_range_and_keeps_the_body_byte_identical(skills_dir) -> None:
    source_before = (skills_dir / "alpha" / "SKILL.md").read_bytes()

    archive, skills = script.build_bundle(skills_dir, ">=1.24,<1.25")

    members = _members(archive)
    assert sorted(members) == ["alpha/SKILL.md", "alpha/references/notes.md"]
    stamped = members["alpha/SKILL.md"].decode("utf-8")
    frontmatter, body = stamped.split("\n---", 1)
    assert body == BODY
    assert "dvt_version: '>=1.24,<1.25'" in frontmatter
    # Key order kept, no line wrapping, unicode left as is.
    assert frontmatter.index("name:") < frontmatter.index("description:")
    assert frontmatter.index("version:") < frontmatter.index("author:")
    assert frontmatter.index("author:") < frontmatter.index("dvt_version:")
    assert "ünïcode" in frontmatter and "x" * 200 in frontmatter
    assert members["alpha/references/notes.md"] == "Notes ü\n".encode()
    assert (skills_dir / "alpha" / "SKILL.md").read_bytes() == source_before
    assert [(skill.id, skill.version, skill.dvt_version) for skill in skills] == [
        ("alpha", "1.2.0", ">=1.24,<1.25"),
    ]


def test_bundle_is_deterministic_and_passes_the_gateway_reader(skills_dir) -> None:
    first, _ = script.build_bundle(skills_dir, ">=1.24,<1.25")
    second, _ = script.build_bundle(skills_dir, ">=1.24,<1.25")

    assert hashlib.sha256(first).digest() == hashlib.sha256(second).digest()
    with zipfile.ZipFile(io.BytesIO(first)) as bundle:
        assert {info.date_time for info in bundle.infolist()} == {(1980, 1, 1, 0, 0, 0)}
        assert {info.external_attr >> 16 for info in bundle.infolist()} == {0o100644}
    skills = ZipSkillBundleReader().read(first, source=SkillSource.IMPORTED)
    assert [skill.id for skill in skills] == ["alpha"]


def test_default_range_covers_the_project_minor_version(tmp_path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text('[project]\nname = "dvt"\nversion = "1.24.3rc2"\n', encoding="utf-8")

    assert script.default_dvt_version(pyproject) == ">=1.24,<1.25"


def test_invalid_skill_is_reported_and_nothing_is_written(skills_dir, tmp_path, capsys) -> None:
    _write_skill(
        skills_dir, "Bad_Name", 'name: Bad_Name\ndescription: x\nmetadata:\n  version: "1"\n'
    )
    output = tmp_path / "out" / "bundle.zip"

    exit_code = script.main(["--output", str(output)], skills_dir=skills_dir)

    assert exit_code == 1
    assert "Bad_Name/SKILL.md" in capsys.readouterr().err
    assert not output.exists()


def test_main_writes_the_archive_and_prints_the_summary(skills_dir, tmp_path, capsys) -> None:
    output = tmp_path / "out" / "bundle.zip"

    exit_code = script.main(
        ["--output", str(output), "--dvt-version", ">=2.0,<2.1"], skills_dir=skills_dir
    )

    printed = capsys.readouterr().out
    assert exit_code == 0
    assert "alpha  version 1.2.0  dvt_version >=2.0,<2.1" in printed
    assert hashlib.sha256(output.read_bytes()).hexdigest() in printed


def test_repository_skills_build() -> None:
    archive, skills = script.build_bundle(script.DEFAULT_SKILLS_DIR, script.default_dvt_version())

    assert "dvt-mcp-projects" in {skill.id for skill in skills}
    assert len(archive) > 0
