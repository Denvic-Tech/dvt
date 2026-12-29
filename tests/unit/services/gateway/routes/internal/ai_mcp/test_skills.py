import io
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.gateway.routes.internal.ai_mcp import router, skills
from services.gateway.routes.internal.ai_mcp.errors import AIMCPHTTPError
from services.gateway.routes.internal.ai_mcp.schemas import ToolCallSchema

from src.modules.agent_skills.domain.entities import SkillSource, StoredSkillBundle
from src.modules.agent_skills.facade import build_agent_skills_use_cases
from src.modules.agent_skills.infra import SQLSkillBundleRepository


def _principal():
    return SimpleNamespace(user=SimpleNamespace(role="user", id="user-id"), token=SimpleNamespace(id="token"))


def _write_skill(root: Path, skill_id: str, version: str, documents: dict[str, str]) -> None:
    skill_dir = root / skill_id
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        f'---\nname: {skill_id}\ndescription: About {skill_id}.\n'
        f'metadata:\n  version: "{version}"\n---\n# {skill_id}\n',
        encoding="utf-8",
    )
    for path, content in documents.items():
        (skill_dir / path).parent.mkdir(parents=True, exist_ok=True)
        (skill_dir / path).write_text(content, encoding="utf-8")


@pytest.fixture
def skills_root(tmp_path, monkeypatch) -> Path:
    _write_skill(tmp_path, "zeta", "2.0.0", {})
    _write_skill(tmp_path, "alpha", "1.0.0", {"references/build-graph.md": "Build ü"})
    monkeypatch.setattr(
        skills,
        "_use_cases",
        lambda session: build_agent_skills_use_cases(
            session, skills_dir=tmp_path, dvt_version="1.24.0"
        ),
    )
    return tmp_path


@pytest.fixture
def session(async_db_session):
    return async_db_session


async def _store_imported(session, entries: dict[str, str]) -> None:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    await SQLSkillBundleRepository(session).save(
        StoredSkillBundle(
            source=SkillSource.IMPORTED,
            archive=stream.getvalue(),
            sha256="0" * 64,
            file_name="dvt-skills.zip",
            received_at=datetime.now(UTC),
            received_by_user_id="admin",
        )
    )


def _imported_skill_md(skill_id: str, version: str) -> str:
    return (
        f'---\nname: {skill_id}\ndescription: Imported {skill_id}.\nmetadata:\n'
        f'  version: "{version}"\n  dvt_version: ">=1.24,<1.25"\n---\n# Imported\n'
    )


@pytest.mark.asyncio
async def test_list_skills_returns_skills_sorted_with_document_sizes(
    skills_root, session
) -> None:
    result = await skills.list_skills(session=session, principal=_principal())

    skill_md = (skills_root / "alpha" / "SKILL.md").read_text(encoding="utf-8")
    assert result == {
        "skills": [
            {
                "id": "alpha",
                "description": "About alpha.",
                "version": "1.0.0",
                "source": "bundled",
                "documents": [
                    {"path": "SKILL.md", "chars": len(skill_md)},
                    {"path": "references/build-graph.md", "chars": 7},
                ],
            },
            {
                "id": "zeta",
                "description": "About zeta.",
                "version": "2.0.0",
                "source": "bundled",
                "documents": [
                    {
                        "path": "SKILL.md",
                        "chars": len((skills_root / "zeta" / "SKILL.md").read_text("utf-8")),
                    },
                ],
            },
        ]
    }


@pytest.mark.asyncio
async def test_get_skill_returns_skill_md_by_default(skills_root, session) -> None:
    result = await skills.get_skill(session=session, principal=_principal(), skill_id="alpha")

    assert result == {
        "skill_id": "alpha",
        "document": "SKILL.md",
        "version": "1.0.0",
        "content": (skills_root / "alpha" / "SKILL.md").read_text(encoding="utf-8"),
    }


@pytest.mark.asyncio
async def test_get_skill_resolves_a_bare_file_name_to_its_full_path(
    skills_root, session
) -> None:
    result = await skills.get_skill(
        session=session, principal=_principal(), skill_id="alpha", document="build-graph.md"
    )

    assert (result["document"], result["content"]) == ("references/build-graph.md", "Build ü")


@pytest.mark.asyncio
async def test_unknown_skill_lists_available_skill_ids(skills_root, session) -> None:
    with pytest.raises(AIMCPHTTPError) as raised:
        await skills.get_skill(session=session, principal=_principal(), skill_id="missing")

    assert raised.value.status_code == 404
    assert raised.value.detail["code"] == "SKILL_NOT_FOUND"
    assert raised.value.detail["details"] == {"available_skill_ids": ["alpha", "zeta"]}


@pytest.mark.asyncio
async def test_unknown_document_lists_the_skill_documents(skills_root, session) -> None:
    with pytest.raises(AIMCPHTTPError) as raised:
        await skills.get_skill(
            session=session, principal=_principal(), skill_id="alpha", document="nope.md"
        )

    assert raised.value.status_code == 404
    assert raised.value.detail["code"] == "SKILL_DOCUMENT_NOT_FOUND"
    assert raised.value.detail["details"] == {
        "available_documents": ["SKILL.md", "references/build-graph.md"],
    }


@pytest.mark.asyncio
async def test_non_string_document_is_an_argument_error(skills_root, session) -> None:
    with pytest.raises(AIMCPHTTPError) as raised:
        await skills.get_skill(
            session=session, principal=_principal(), skill_id="alpha", document=1
        )

    assert (raised.value.status_code, raised.value.detail["code"]) == (422, "INVALID_ARGUMENTS")


@pytest.mark.asyncio
async def test_dispatcher_serves_get_skill_and_rejects_unknown_arguments(
    skills_root, session
) -> None:
    session.commit = AsyncMock()

    result = await router.call_tool(
        "get_skill",
        ToolCallSchema(arguments={"skill_id": "zeta"}),
        session,
        _principal(),
        None,
        None,
    )
    with pytest.raises(AIMCPHTTPError) as raised:
        await router.call_tool(
            "list_skills",
            ToolCallSchema(arguments={"skill_id": "zeta"}),
            session,
            _principal(),
            None,
            None,
        )

    assert result.result["skill_id"] == "zeta"
    assert (raised.value.status_code, raised.value.detail["code"]) == (422, "INVALID_ARGUMENTS")
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_imported_skill_is_served_when_its_version_is_higher(skills_root, session) -> None:
    await _store_imported(
        session,
        {
            "alpha/SKILL.md": _imported_skill_md("alpha", "1.0.1"),
            "zeta/SKILL.md": _imported_skill_md("zeta", "2.0.0"),
        },
    )

    listed = await skills.list_skills(session=session, principal=_principal())
    document = await skills.get_skill(session=session, principal=_principal(), skill_id="alpha")

    assert [(item["id"], item["version"], item["source"]) for item in listed["skills"]] == [
        ("alpha", "1.0.1", "imported"),
        ("zeta", "2.0.0", "bundled"),
    ]
    assert (document["version"], document["content"]) == (
        "1.0.1",
        _imported_skill_md("alpha", "1.0.1"),
    )


@pytest.mark.asyncio
async def test_invalid_stored_bundle_keeps_the_bundled_skills_served(skills_root, session) -> None:
    await _store_imported(session, {"alpha/SKILL.md": "# no frontmatter\n"})

    listed = await skills.list_skills(session=session, principal=_principal())

    assert [(item["id"], item["source"]) for item in listed["skills"]] == [
        ("alpha", "bundled"),
        ("zeta", "bundled"),
    ]
