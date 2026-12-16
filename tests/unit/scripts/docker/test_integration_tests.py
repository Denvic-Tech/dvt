import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest
from scripts.docker import integration_runner
from scripts.docker.integration_runner import PROJECT_DIR, resolve_docker_config_dir


def test_resolve_docker_config_dir_preserves_explicit_value(tmp_path: Path) -> None:
    configured_dir = tmp_path / "ci-docker-config"

    result = resolve_docker_config_dir({"DOCKER_CONFIG": str(configured_dir)})

    assert result == configured_dir


def test_resolve_docker_config_dir_uses_project_fallback() -> None:
    result = resolve_docker_config_dir({})

    assert result == Path(PROJECT_DIR) / "tmp" / "docker-config"


def test_resolve_docker_config_dir_ignores_blank_value() -> None:
    result = resolve_docker_config_dir({"DOCKER_CONFIG": "   "})

    assert result == Path(PROJECT_DIR) / "tmp" / "docker-config"


def test_uses_pipeline_tag_and_avoids_live_compose_project(monkeypatch, tmp_path):
    from scripts.docker.integration_runner import integration_environment

    monkeypatch.delenv("CI_JOB_ID", raising=False)
    monkeypatch.setenv("CI_PIPELINE_ID", "1234")
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "dvt")
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    monkeypatch.delenv("DVT_BUILD_TAG", raising=False)
    monkeypatch.delenv("DVT_INTEGRATION_USE_CANDIDATES", raising=False)
    env = integration_environment()
    assert env["DVT_BUILD_TAG"] == env["DVT_INTEGRATION_IMAGE_TAG"] == "integration-1234"
    assert env["COMPOSE_PROJECT_NAME"] == "dvt-integration-1234"


def test_preserves_candidate_identity_and_separate_tester_tag(monkeypatch, tmp_path):
    from scripts.docker.integration_runner import integration_environment

    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    monkeypatch.setenv("DVT_INTEGRATION_USE_CANDIDATES", "true")
    monkeypatch.setenv("DVT_INTEGRATION_IMAGE_TAG", "ci-42")
    monkeypatch.setenv("DVT_INTEGRATION_IMAGE_PREFIX", "registry.example/dvt")
    env = integration_environment()
    assert env["DVT_INTEGRATION_IMAGE_PREFIX"] == "registry.example/dvt"
    assert env["DVT_INTEGRATION_IMAGE_TAG"] == "ci-42"
    assert env["DVT_BUILD_TAG"] != "ci-42"


def test_ci_job_owns_tags_even_when_environment_supplies_latest(monkeypatch, tmp_path):
    from scripts.docker.integration_runner import integration_environment

    monkeypatch.setenv("CI_JOB_ID", "719")
    monkeypatch.setenv("DVT_BUILD_TAG", "latest")
    monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    env = integration_environment()
    assert env["DVT_BUILD_TAG"] == "integration-719"
    assert env["COMPOSE_PROJECT_NAME"] == "dvt-integration-719"


def test_drift_blocks_integration_and_keeps_image_inventory(monkeypatch, tmp_path):
    def inventory(command, **kwargs):
        assert "--network" in command and "none" in command
        version = "2026.3.11" if "dvt/task-worker:job" in command else "2026.8.0"
        return CompletedProcess(command, 0, stdout=json.dumps({"dask": version}))

    monkeypatch.setattr(integration_runner.subprocess, "run", inventory)
    env = {
        "DVT_INTEGRATION_IMAGE_PREFIX": "dvt",
        "DVT_INTEGRATION_IMAGE_TAG": "job",
        "DVT_BUILD_TAG": "job",
    }
    with pytest.raises(RuntimeError, match="task-worker: dask"):
        integration_runner._package_inventory(env, tmp_path)
    assert json.loads((tmp_path / "packages.json").read_text())["tester"]["dask"] == "2026.8.0"


def test_session_check_reports_only_labelled_resources(monkeypatch, tmp_path):
    session = "22ebee78-317e-42f4-a3bc-ec527f5e7ec1"
    (tmp_path / "session-id").write_text(session)

    def inspect(command, **kwargs):
        assert command[-1] == f"label=org.testcontainers.session-id={session}"
        return CompletedProcess(command, 0, stdout="leftover" if command[1] == "volume" else "")

    monkeypatch.setattr(integration_runner.subprocess, "run", inspect)
    assert not integration_runner._check_session(tmp_path, {})
    assert json.loads((tmp_path / "leftovers.json").read_text()) == {"volume": ["leftover"]}
