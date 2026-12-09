import hashlib
import importlib
import io
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from services.gateway.background.agent_skills_fetch import fetch_state
from services.gateway.deps import ai_mcp as ai_mcp_deps

from src.modules.agent_skills.domain import SkillBundleRefreshOutcome, SkillBundleRefreshResult
from src.modules.agent_skills.facade import build_agent_skills_use_cases
from src.modules.agent_skills.infra import MAX_ARCHIVE_BYTES
from src.modules.agent_skills.infra.db_models import AgentSkillBundleRecord
from src.modules.app_settings.public.dvt_app_settings import AIMCPSettings

import config

# The package exports the APIRouter under the module's own name.
router_module = importlib.import_module("services.gateway.routes.agent_skills.router")

RUNNING = "1.24.0"


def _skill_md(skill_id: str, version: str, dvt_version: str | None = ">=1.24,<1.25") -> str:
    metadata = f'  version: "{version}"\n'
    if dvt_version is not None:
        metadata += f'  dvt_version: "{dvt_version}"\n'
    return f"---\nname: {skill_id}\ndescription: About {skill_id}.\nmetadata:\n{metadata}---\n"


def _zip(entries: dict[str, str]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return stream.getvalue()


@pytest.fixture(autouse=True)
def skills_root(tmp_path, monkeypatch) -> Path:
    skill_dir = tmp_path / "alpha"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(_skill_md("alpha", "1.0.0", None), encoding="utf-8")
    monkeypatch.setattr(
        router_module,
        "_use_cases",
        lambda session: build_agent_skills_use_cases(
            session, skills_dir=tmp_path, dvt_version=RUNNING
        ),
    )
    monkeypatch.setattr(config.AI_MCP, "SKILLS_FETCH_URL", "")
    monkeypatch.setattr(fetch_state, "last_result", None)
    return tmp_path


@pytest.fixture(autouse=True)
def use_ai_mcp_settings(monkeypatch):
    """Replace the runtime `ai_mcp` settings (defaults: MCP off) with the given values."""
    current = [AIMCPSettings()]

    async def read() -> AIMCPSettings:
        return current[0]

    monkeypatch.setattr(ai_mcp_deps, "read_ai_mcp_settings", read)

    def use(**values) -> None:
        current[0] = AIMCPSettings(**values)

    return use


def _deny_superadmin_access() -> None:
    from usrak.core.exceptions import AccessDeniedException

    from services.gateway.main import app

    from src.modules.user.infra.fastapi.dependencies import get_user_superadmin_access_only

    def deny():
        raise AccessDeniedException()

    app.dependency_overrides[get_user_superadmin_access_only] = deny


async def _upload(client, prefix: str, archive: bytes, file_name: str = "dvt-skills.zip"):
    return await client.post(
        f"{prefix}/agent-skills/imported-bundle",
        files={"file": (file_name, archive, "application/zip")},
    )


def _sources(body: dict) -> dict[str, dict]:
    return {source["source"]: source for source in body["sources"]}


@pytest.mark.asyncio
async def test_status_reports_the_bundled_copy_and_an_empty_imported_source(
    gateway_client, router_prefix
) -> None:
    response = await gateway_client.get(f"{router_prefix}/agent-skills/status")

    assert response.status_code == 200
    body = response.json()
    assert (body["dvt_version"], body["mcp_enabled"]) == (RUNNING, False)
    assert body["active"] == [{"skill_id": "alpha", "source": "bundled", "version": "1.0.0"}]
    sources = _sources(body)
    assert sources["bundled"]["skills"] == [
        {
            "skill_id": "alpha",
            "version": "1.0.0",
            "dvt_version": None,
            "active": True,
            "inactive_reason": None,
        }
    ]
    assert sources["imported"] == {
        "source": "imported", "archive": None, "error": None, "skills": [],
    }
    assert sources["fetched"] == {
        "source": "fetched", "archive": None, "error": None, "skills": [],
    }
    assert body["fetch"] == {
        "active": False, "address": None, "interval_sec": 43200, "last_check": None,
    }


@pytest.mark.asyncio
async def test_status_reports_the_fetch_block_and_the_fetched_source(
    gateway_client, router_prefix, db_session, monkeypatch, use_ai_mcp_settings
) -> None:
    use_ai_mcp_settings(enabled=True)
    monkeypatch.setattr(
        config.AI_MCP,
        "SKILLS_FETCH_URL",
        "https://downloads.invalid/releases/dvt-{minor}/dvt-skills.zip",
    )
    monkeypatch.setattr(config.APP, "VERSION", "1.24.2")
    checked_at = datetime(2026, 12, 4, 9, 30, tzinfo=UTC)
    monkeypatch.setattr(
        fetch_state,
        "last_result",
        SkillBundleRefreshResult(
            outcome=SkillBundleRefreshOutcome.UPDATED,
            address="https://downloads.invalid/releases/dvt-1.24/dvt-skills.zip",
            checked_at=checked_at,
            detail="Stored the published bundle: alpha 1.2.0.",
        ),
    )
    archive = _zip({"alpha/SKILL.md": _skill_md("alpha", "1.2.0")})
    db_session.add(
        AgentSkillBundleRecord(
            source="fetched",
            archive=archive,
            sha256=hashlib.sha256(archive).hexdigest(),
            file_name="dvt-skills.zip",
            received_at=checked_at,
        )
    )
    db_session.commit()

    response = await gateway_client.get(f"{router_prefix}/agent-skills/status")

    assert response.status_code == 200
    body = response.json()
    assert body["fetch"] == {
        "active": True,
        "address": "https://downloads.invalid/releases/dvt-1.24/dvt-skills.zip",
        "interval_sec": 43200,
        "last_check": {
            "checked_at": "2026-12-04T09:30:00Z",
            "outcome": "updated",
            "detail": "Stored the published bundle: alpha 1.2.0.",
        },
    }
    assert body["active"] == [{"skill_id": "alpha", "source": "fetched", "version": "1.2.0"}]
    fetched = _sources(body)["fetched"]
    assert fetched["archive"]["sha256"] == hashlib.sha256(archive).hexdigest()
    assert fetched["skills"][0]["active"] is True


@pytest.mark.asyncio
async def test_status_follows_the_runtime_settings(
    gateway_client, router_prefix, monkeypatch, use_ai_mcp_settings
) -> None:
    monkeypatch.setattr(config.AI_MCP, "SKILLS_FETCH_URL", "https://downloads.invalid/x.zip")
    use_ai_mcp_settings(enabled=True, skills_fetch_enabled=False, skills_fetch_interval_sec=7200)

    off = (await gateway_client.get(f"{router_prefix}/agent-skills/status")).json()

    use_ai_mcp_settings(enabled=True, skills_fetch_enabled=True, skills_fetch_interval_sec=3600)
    on = (await gateway_client.get(f"{router_prefix}/agent-skills/status")).json()

    assert (off["mcp_enabled"], off["fetch"]["active"], off["fetch"]["interval_sec"]) == (
        True, False, 7200,
    )
    assert (on["mcp_enabled"], on["fetch"]["active"], on["fetch"]["interval_sec"]) == (
        True, True, 3600,
    )


@pytest.mark.asyncio
async def test_accepted_upload_is_stored_and_served(
    gateway_client, router_prefix, test_user
) -> None:
    archive = _zip({"alpha/SKILL.md": _skill_md("alpha", "1.1.0")})

    response = await _upload(gateway_client, router_prefix, archive)
    status = await gateway_client.get(f"{router_prefix}/agent-skills/status")

    assert response.status_code == 200
    assert status.json() == response.json()
    body = response.json()
    assert body["active"] == [{"skill_id": "alpha", "source": "imported", "version": "1.1.0"}]
    imported = _sources(body)["imported"]
    assert imported["archive"]["sha256"] == hashlib.sha256(archive).hexdigest()
    assert imported["archive"]["size_bytes"] == len(archive)
    assert imported["archive"]["file_name"] == "dvt-skills.zip"
    assert imported["archive"]["received_by_user_id"] == test_user.id
    assert _sources(body)["bundled"]["skills"][0]["inactive_reason"] == "not_newest"


@pytest.mark.asyncio
async def test_upload_over_the_limit_is_refused_and_nothing_is_stored(
    gateway_client, router_prefix
) -> None:
    response = await _upload(gateway_client, router_prefix, b"x" * (MAX_ARCHIVE_BYTES + 1))
    status = await gateway_client.get(f"{router_prefix}/agent-skills/status")

    assert response.status_code == 413
    assert response.json()["code"] == "AGENT_SKILLS_006"
    assert _sources(status.json())["imported"]["archive"] is None


@pytest.mark.asyncio
async def test_invalid_upload_is_refused_naming_the_member(gateway_client, router_prefix) -> None:
    archive = _zip({"alpha/SKILL.md": _skill_md("alpha", "1.1.0"), "README.md": "hello"})

    response = await _upload(gateway_client, router_prefix, archive)

    assert response.status_code == 400
    assert response.json()["code"] == "AGENT_SKILLS_005"
    assert "README.md" in response.json()["exc_data"]


@pytest.mark.asyncio
async def test_incompatible_upload_keeps_the_previous_bundle(gateway_client, router_prefix) -> None:
    previous = _zip({"alpha/SKILL.md": _skill_md("alpha", "1.1.0")})
    incompatible = _zip({"alpha/SKILL.md": _skill_md("alpha", "1.2.0", ">=1.25,<1.26")})
    await _upload(gateway_client, router_prefix, previous)

    response = await _upload(gateway_client, router_prefix, incompatible)
    status = await gateway_client.get(f"{router_prefix}/agent-skills/status")

    assert response.status_code == 422
    assert response.json()["code"] == "AGENT_SKILLS_007"
    assert ">=1.25,<1.26" in response.json()["exc_data"]
    imported = _sources(status.json())["imported"]
    assert imported["archive"]["sha256"] == hashlib.sha256(previous).hexdigest()


@pytest.mark.asyncio
async def test_removal_returns_to_the_bundled_copy(gateway_client, router_prefix) -> None:
    await _upload(
        gateway_client, router_prefix, _zip({"alpha/SKILL.md": _skill_md("alpha", "1.1.0")})
    )

    response = await gateway_client.delete(f"{router_prefix}/agent-skills/imported-bundle")
    repeated = await gateway_client.delete(f"{router_prefix}/agent-skills/imported-bundle")

    assert response.status_code == 200
    assert response.json()["active"] == [
        {"skill_id": "alpha", "source": "bundled", "version": "1.0.0"}
    ]
    assert _sources(response.json())["imported"]["archive"] is None
    assert repeated.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/agent-skills/status"),
        ("post", "/agent-skills/imported-bundle"),
        ("delete", "/agent-skills/imported-bundle"),
    ],
)
async def test_non_superadmin_is_refused(gateway_client, router_prefix, method, path) -> None:
    _deny_superadmin_access()
    kwargs = {"files": {"file": ("b.zip", b"x", "application/zip")}} if method == "post" else {}

    response = await getattr(gateway_client, method)(f"{router_prefix}{path}", **kwargs)

    assert response.status_code == 403
