import os
from unittest.mock import MagicMock

import httpx
import pytest

from services.installation_manager.application import install as install_module
from services.installation_manager.application.install import InstallUseCase
from services.installation_manager.domain.models import InstallConfig, Job, JobKind
from services.installation_manager.domain.ports import CommandResult
from services.installation_manager.domain.services import AUTH_SECRET_FIELDS, parse_env_file

SECRET = "s" * 32
OLD_COMPOSE = """
services:
  gateway: {image: gateway}
  dvt-ai-mcp: {image: dvt-ai-mcp, profiles: [ai-mcp]}
"""


class _Library:
    compose_path = "/dvt-lib/docker-compose.yaml"
    env_path = "/dvt-lib/.env"

    def __init__(self, env_text: str = ""):
        self.env_text = env_text
        self.compose_text: str | None = None

    def read_env(self) -> dict[str, str]:
        return parse_env_file(self.env_text)

    def write_env_text(self, content: str, backup: bool = True) -> None:
        self.env_text = content

    def write_compose(self, content: str, backup: bool = True) -> None:
        self.compose_text = content


def _use_case(library, docker=None) -> InstallUseCase:
    settings = MagicMock()
    settings.default_project_name = "dvt"
    settings.lib_dir_host = "/var/lib/dvt"
    settings.task_worker_service = "task-worker"
    settings.raw_storage_url = "https://raw.example"
    return InstallUseCase(
        settings=settings,
        docker=docker or MagicMock(),
        library=library,
        jobs=MagicMock(),
    )


def _prepared(library: _Library, **values) -> InstallConfig:
    cfg = InstallConfig(**values)
    _use_case(library)._prepare_config(cfg)
    return cfg


def test_prepare_config_generates_auth_secrets_for_new_installation() -> None:
    settings = MagicMock()
    settings.default_project_name = "dvt"
    settings.lib_dir_host = "/var/lib/dvt"
    library = MagicMock()
    library.read_env.return_value = {}
    use_case = InstallUseCase(
        settings=settings,
        docker=MagicMock(),
        library=library,
        jobs=MagicMock(),
    )
    cfg = InstallConfig()

    use_case._prepare_config(cfg)

    values = [getattr(cfg, field_name) for field_name, _ in AUTH_SECRET_FIELDS]
    assert all(len(value) >= 32 for value in values)
    assert len(set(values)) == len(AUTH_SECRET_FIELDS)


def test_fresh_install_writes_flag_without_mcp_secret_or_profile() -> None:
    library = _Library()
    cfg = _prepared(library, ai_mcp_enabled=True)

    _use_case(library)._write_env(Job(JobKind.INSTALL, []), cfg)

    parsed = parse_env_file(library.env_text)
    assert parsed["DVT_AI_MCP_ENABLED"] == "true"
    assert "DVT_AI_MCP_INTERNAL_SECRET" not in parsed
    assert "COMPOSE_PROFILES" not in parsed


def test_reinstall_keeps_saved_mcp_secret_and_profile() -> None:
    library = _Library(
        f"DVT_AI_MCP_ENABLED=true\nDVT_AI_MCP_INTERNAL_SECRET={SECRET}\n"
        "COMPOSE_PROFILES=debug,ai-mcp\n"
    )
    cfg = _prepared(library, ai_mcp_enabled=False)

    _use_case(library)._write_env(Job(JobKind.INSTALL, []), cfg)

    parsed = parse_env_file(library.env_text)
    assert parsed["DVT_AI_MCP_ENABLED"] == "false"
    assert parsed["DVT_AI_MCP_INTERNAL_SECRET"] == SECRET
    assert parsed["COMPOSE_PROFILES"] == "debug,ai-mcp"


def test_compose_up_removes_orphans_and_lets_saved_env_decide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COMPOSE_PROFILES", "")
    monkeypatch.setenv("DVT_AI_MCP_ENABLED", "false")
    monkeypatch.setenv("DVT_AI_MCP_INTERNAL_SECRET", "")
    docker = MagicMock()
    docker.compose.return_value = CommandResult(0, "started")

    _use_case(_Library(), docker)._compose_up(
        Job(JobKind.INSTALL, []),
        InstallConfig(ai_mcp_enabled=False),
    )

    commands = [call.kwargs["command"] for call in docker.compose.call_args_list]
    assert commands == [
        ["up", "-d", "--remove-orphans", "--pull", "always", "--scale", "task-worker=1"]
    ]
    assert not {"COMPOSE_PROFILES", "DVT_AI_MCP_ENABLED", "DVT_AI_MCP_INTERNAL_SECRET"} & set(
        os.environ
    )


@pytest.mark.parametrize(
    ("env_text", "accepted"),
    [
        ("DVT_AI_MCP_ENABLED=true\n", False),
        (
            f"DVT_AI_MCP_ENABLED=true\nCOMPOSE_PROFILES=ai-mcp\n"
            f"DVT_AI_MCP_INTERNAL_SECRET={SECRET}\n",
            True,
        ),
    ],
)
def test_enabling_mcp_on_older_release_needs_saved_profile_and_secret(
    monkeypatch: pytest.MonkeyPatch, env_text: str, accepted: bool
) -> None:
    monkeypatch.setattr(
        install_module.httpx,
        "get",
        lambda url, **_: httpx.Response(200, text=OLD_COMPOSE, request=httpx.Request("GET", url)),
    )
    library = _Library(env_text)
    use_case = _use_case(library)
    cfg = InstallConfig(version="1.0.0", ai_mcp_enabled=True)

    if accepted:
        use_case._download_compose(Job(JobKind.INSTALL, []), cfg)
        assert library.compose_text == OLD_COMPOSE
    else:
        with pytest.raises(ValueError, match="dvt-ai-mcp"):
            use_case._download_compose(Job(JobKind.INSTALL, []), cfg)
        assert library.compose_text is None

