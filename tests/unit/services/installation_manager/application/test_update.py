import os
from unittest.mock import MagicMock

import httpx
import pytest

from core.security import derive_legacy_auth_secret
from services.installation_manager.application import update as update_module
from services.installation_manager.application.update import UpdateUseCase
from services.installation_manager.domain.models import Job, JobKind, JobState, UpdateConfig
from services.installation_manager.domain.ports import CommandResult
from services.installation_manager.domain.services import AUTH_SECRET_FIELDS, parse_env_file

STALE_TARGETS = (
    "orchestrator",
    "task-worker",
    "project-scheduler",
    "gateway",
    "dvt-ai-mcp",
    "ui",
    "proxy",
)
NEW_COMPOSE = """
services:
  orchestrator: {image: orchestrator}
  task-worker: {image: task-worker}
  project-scheduler: {image: project-scheduler}
  gateway: {image: gateway}
  ui: {image: ui}
  proxy: {image: proxy}
  installation_manager: {image: installation_manager}
"""
OLD_COMPOSE = NEW_COMPOSE + "  dvt-ai-mcp: {image: dvt-ai-mcp, profiles: [ai-mcp]}\n"
SECRET = "s" * 32


def _use_case(library: MagicMock) -> UpdateUseCase:
    settings = MagicMock()
    settings.target_services = (
        "orchestrator",
        "gateway",
        "dvt-ai-mcp",
        "ui",
        "proxy",
    )
    return UpdateUseCase(
        settings=settings,
        docker=MagicMock(),
        library=library,
        jobs=MagicMock(),
    )


class _Library:
    compose_path = "/dvt-lib/docker-compose.yaml"
    env_path = "/dvt-lib/.env"

    def __init__(self, env_text: str):
        self.env_text = env_text
        self.compose_text: str | None = None

    def installed(self) -> bool:
        return True

    def read_env_text(self) -> str:
        return self.env_text

    def read_env(self) -> dict[str, str]:
        return parse_env_file(self.env_text)

    def write_env_text(self, content: str, backup: bool = True) -> None:
        self.env_text = content

    def write_compose(self, content: str, backup: bool = True) -> None:
        self.compose_text = content


def _run_prod_update(
    monkeypatch: pytest.MonkeyPatch,
    *,
    compose: str,
    env_text: str,
    ai_mcp_enabled: bool | None,
    targets: tuple[str, ...] = STALE_TARGETS,
) -> tuple[Job, _Library, list[list[str]]]:
    monkeypatch.setattr(
        update_module.httpx,
        "get",
        lambda url, **_: httpx.Response(200, text=compose, request=httpx.Request("GET", url)),
    )
    settings = MagicMock()
    settings.dev_mode = False
    settings.target_services = targets
    settings.task_worker_service = "task-worker"
    settings.default_project_name = "dvt"
    settings.raw_storage_url = "https://raw.example"
    docker = MagicMock()
    docker.compose.return_value = CommandResult(0, "")
    library = _Library(env_text)
    use_case = UpdateUseCase(settings=settings, docker=docker, library=library, jobs=MagicMock())
    cfg = UpdateConfig(version="2.0.0", ai_mcp_enabled=ai_mcp_enabled)
    if cfg.ai_mcp_enabled is None:
        cfg.ai_mcp_enabled = parse_env_file(env_text).get("DVT_AI_MCP_ENABLED") == "true"
    job = Job(JobKind.UPDATE, update_module.UPDATE_STEPS_PROD)
    use_case._execute(job, cfg)
    commands = [call.kwargs["command"] for call in docker.compose.call_args_list]
    return job, library, commands


@pytest.mark.parametrize("ai_mcp_enabled", [False, True])
def test_stale_target_list_on_new_release_skips_mcp_and_removes_orphans(
    monkeypatch: pytest.MonkeyPatch, ai_mcp_enabled: bool
) -> None:
    # The installer container still carries the copies its old Compose file gave it.
    monkeypatch.setenv("COMPOSE_PROFILES", "ai-mcp")
    monkeypatch.setenv("DVT_AI_MCP_ENABLED", "false")
    monkeypatch.setenv("DVT_AI_MCP_INTERNAL_SECRET", SECRET)

    job, library, commands = _run_prod_update(
        monkeypatch,
        compose=NEW_COMPOSE,
        env_text=f"DVT_VERSION=1.0.0\nCOMPOSE_PROFILES=ai-mcp\n"
        f"DVT_AI_MCP_INTERNAL_SECRET={SECRET}\nDVT_TASK_WORKERS_COUNT=2\n",
        ai_mcp_enabled=ai_mcp_enabled,
    )

    assert job.state is JobState.SUCCEEDED, job.error
    expected = ["orchestrator", "task-worker", "project-scheduler", "gateway", "ui", "proxy"]
    assert commands == [
        ["pull", *expected],
        ["up", "-d", "--no-deps", "--remove-orphans", "--scale", "task-worker=2", *expected],
    ]
    assert library.compose_text == NEW_COMPOSE
    assert parse_env_file(library.env_text)["DVT_AI_MCP_ENABLED"] == str(ai_mcp_enabled).lower()
    # Compose interpolates from .env only once the stale copies are gone.
    assert not {"COMPOSE_PROFILES", "DVT_AI_MCP_ENABLED", "DVT_AI_MCP_INTERNAL_SECRET"} & set(
        os.environ
    )


def test_dev_update_with_stale_target_list_skips_mcp(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    base = tmp_path / "base.yaml"
    base.write_text("services:\n  postgres: {image: postgres}\n", encoding="utf-8")
    dev = tmp_path / "dev.yaml"
    dev.write_text(NEW_COMPOSE, encoding="utf-8")
    for key in ("DVT_VERSION", "DVT_AI_MCP_ENABLED"):
        monkeypatch.setenv(key, "stale")  # restored after the test; the update overwrites
    monkeypatch.delenv("COMPOSE_PROFILES", raising=False)
    settings = MagicMock()
    settings.dev_mode = True
    settings.compose_files = (base, dev)
    settings.project_dir = tmp_path
    settings.update_mode = "build"
    settings.target_services = STALE_TARGETS
    docker = MagicMock()
    docker.compose.return_value = CommandResult(0, "")
    use_case = UpdateUseCase(
        settings=settings, docker=docker, library=MagicMock(), jobs=MagicMock()
    )
    job = Job(JobKind.UPDATE, update_module.UPDATE_STEPS_DEV)

    use_case._execute(job, UpdateConfig(version="dev", ai_mcp_enabled=True))

    assert job.state is JobState.SUCCEEDED, job.error
    expected = ["orchestrator", "task-worker", "project-scheduler", "gateway", "ui", "proxy"]
    commands = [call.kwargs["command"] for call in docker.compose.call_args_list]
    assert commands == [
        ["build", *expected],
        ["up", "-d", "--no-deps", *expected],
    ]
    assert os.environ["DVT_AI_MCP_ENABLED"] == "true"


def test_older_release_with_saved_profile_starts_its_mcp_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job, _, commands = _run_prod_update(
        monkeypatch,
        compose=OLD_COMPOSE,
        env_text=f"DVT_AI_MCP_ENABLED=true\nCOMPOSE_PROFILES=ai-mcp\n"
        f"DVT_AI_MCP_INTERNAL_SECRET={SECRET}\n",
        ai_mcp_enabled=None,
        targets=("gateway", "ui", "proxy"),
    )

    assert job.state is JobState.SUCCEEDED, job.error
    assert commands[0] == ["pull", "gateway", "ui", "proxy", "dvt-ai-mcp"]
    assert commands[1][-4:] == ["gateway", "ui", "proxy", "dvt-ai-mcp"]


def test_older_release_without_saved_profile_leaves_mcp_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job, _, commands = _run_prod_update(
        monkeypatch,
        compose=OLD_COMPOSE,
        env_text="DVT_AI_MCP_ENABLED=false\n",
        ai_mcp_enabled=None,
    )

    assert job.state is JobState.SUCCEEDED, job.error
    assert all("dvt-ai-mcp" not in command for command in commands)


def test_enabling_mcp_on_older_release_without_saved_secret_fails_before_compose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job, library, commands = _run_prod_update(
        monkeypatch,
        compose=OLD_COMPOSE,
        env_text="DVT_AI_MCP_ENABLED=false\n",
        ai_mcp_enabled=True,
    )

    assert job.state is JobState.FAILED
    assert commands == []
    assert library.compose_text is None
    assert "DVT_AI_MCP_INTERNAL_SECRET" not in parse_env_file(library.env_text)


def test_update_env_writes_flag_and_leaves_saved_secret_and_profile() -> None:
    library = MagicMock()
    content = "\n".join(
        [
            "DVT_VERSION=old",
            "DVT_AI_MCP_ENABLED=true",
            f"DVT_AI_MCP_INTERNAL_SECRET={SECRET}",
            "COMPOSE_PROFILES=debug,ai-mcp",
            "",
        ]
    )
    library.read_env_text.return_value = content
    use_case = _use_case(library)
    job = Job(JobKind.UPDATE, [])

    use_case._update_env(job, UpdateConfig(version="new", ai_mcp_enabled=False))

    written = library.write_env_text.call_args.args[0]
    parsed = parse_env_file(written)
    assert parsed["DVT_VERSION"] == "new"
    assert parsed["DVT_AI_MCP_ENABLED"] == "false"
    assert f"DVT_AI_MCP_INTERNAL_SECRET={SECRET}\nCOMPOSE_PROFILES=debug,ai-mcp\n" in written
    assert all(parsed[env_name] for _, env_name in AUTH_SECRET_FIELDS)


def test_update_env_enables_flag_without_writing_secret_or_profile() -> None:
    library = MagicMock()
    library.read_env_text.return_value = "DVT_VERSION=old\nDVT_AI_MCP_ENABLED=false\n"
    use_case = _use_case(library)

    use_case._update_env(
        Job(JobKind.UPDATE, []),
        UpdateConfig(version="new", ai_mcp_enabled=True),
    )

    parsed = parse_env_file(library.write_env_text.call_args.args[0])
    assert parsed["DVT_AI_MCP_ENABLED"] == "true"
    assert "DVT_AI_MCP_INTERNAL_SECRET" not in parsed
    assert "COMPOSE_PROFILES" not in parsed


def test_update_env_preserves_legacy_fernet_key_and_persists_derived_auth_secrets() -> None:
    fernet_key = "Y8RFpaIxSaAFNsB352tpLXl5znUw5anEKIZgclOezak="
    library = MagicMock()
    library.read_env_text.return_value = "\n".join(
        [
            "DVT_VERSION=old",
            f"DVT_FERNET_KEY={fernet_key}",
            "",
        ]
    )
    use_case = _use_case(library)

    use_case._update_env(
        Job(JobKind.UPDATE, []),
        UpdateConfig(version="new", ai_mcp_enabled=False),
    )

    parsed = parse_env_file(library.write_env_text.call_args.args[0])
    assert parsed["DVT_FERNET_KEY"] == fernet_key
    for _, env_name in AUTH_SECRET_FIELDS:
        assert parsed[env_name] == derive_legacy_auth_secret(
            fernet_key,
            env_name.removeprefix("DVT_"),
        )


def test_update_env_preserves_existing_auth_secrets() -> None:
    existing_auth = {
        env_name: f"existing-{index}-" + "x" * 32
        for index, (_, env_name) in enumerate(AUTH_SECRET_FIELDS)
    }
    library = MagicMock()
    library.read_env_text.return_value = "\n".join(
        ["DVT_VERSION=old", *(f"{key}={value}" for key, value in existing_auth.items()), ""]
    )
    use_case = _use_case(library)

    use_case._update_env(
        Job(JobKind.UPDATE, []),
        UpdateConfig(version="new", ai_mcp_enabled=False),
    )

    parsed = parse_env_file(library.write_env_text.call_args.args[0])
    assert {key: parsed[key] for key in existing_auth} == existing_auth
