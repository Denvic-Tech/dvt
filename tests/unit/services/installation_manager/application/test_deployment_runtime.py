import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.settings_contract import DeploymentConfig, SettingsOperation, SettingsPreview

from services.installation_manager.application import deployment_runtime as runtime
from services.installation_manager.application.deployment_settings import Change, DeploymentSettings
from services.installation_manager.candidate_main import _identity, _store
from services.installation_manager.domain.release_manifest import canonical_json, digest_of
from services.installation_manager.host_bootstrap import CONTROL, atomic_write
from services.installation_manager.infrastructure.deployment_host import DeploymentError
from services.installation_manager.infrastructure.operation_store import OperationStore


def test_private_staging_recovery_after_host_identity_write(tmp_path, monkeypatch):
    (tmp_path / CONTROL).mkdir()
    store = OperationStore.for_host(tmp_path)
    config = {
        "instance": str(uuid4()),
        "project": "dvt",
        "data": str(tmp_path),
        "address": "0.0.0.0",
        "port": 8888,
        "public_url": "http://old",
        "manager_http": True,
    }
    store.establish_identity(_identity(config))
    host = runtime.DeploymentRuntime(config, store)
    monkeypatch.setattr(runtime, "load_host", lambda _: dict(config))
    before = DeploymentConfig.model_validate(
        {
            "network": {
                "public_urls": ["http://old"],
                "bindings": [{"address": "0.0.0.0", "port": 80}],
            },
            "workers": {"count": 2},
        }
    )
    after = before.model_copy(deep=True)
    after.network.public_urls = ["https://new", "http://old"]
    after.network.bindings[0].address = "127.0.0.1"
    services = {
        "proxy": {"ports": [{"target": 80, "published": "80"}]},
        "gateway": {"environment": {"GATEWAY_ORIGINS": "http://old"}},
        "task-worker": {
            "environment": {"TOKEN": "$$literal", "CELERY_WORKER_MAX_TASKS_PER_CHILD": "7"},
            "deploy": {"replicas": 2},
        },
    }
    images = dict.fromkeys([*services, "postgres"], "test")
    compose = canonical_json({"services": services})
    env = b"DVT_TOKEN='secret'\nDVT_TASK_WORKERS_COUNT='2'\nCELERY_WORKER_MAX_TASKS_PER_CHILD='7'\n"
    release = {
        "format_version": 1,
        "instance": config["instance"],
        "images": images,
        "compose_digest": digest_of(compose),
        "config_digest": digest_of(env),
    }
    atomic_write(tmp_path / runtime.RELEASE, canonical_json(release))
    atomic_write(tmp_path / runtime.COMPOSE, compose)
    atomic_write(tmp_path / ".env", env)
    row = {
        "State": {"Running": True, "Restarting": False, "Paused": False},
        "Config": {"Image": "test"},
    }
    worker = {
        **row,
        "Id": "worker",
        "HostConfig": {"Memory": 0, "NanoCpus": 0},
        "Config": {"Image": "test", "Env": ["CELERY_WORKER_MAX_TASKS_PER_CHILD=7"]},
    }
    roles = {
        "postgres": [row],
        "proxy": [
            {
                **row,
                "NetworkSettings": {"Ports": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "80"}]}},
            }
        ],
        "gateway": [{**row, "Config": {"Image": "test", "Env": ["GATEWAY_ORIGINS=http://old"]}}],
        "task-worker": [worker, worker],
    }
    monkeypatch.setattr(runtime, "_containers", lambda _: roles)
    assert host.inspect()[1:] == (before, before)
    monkeypatch.setattr(host, "_compose", lambda path, *_: SimpleNamespace(stdout=path.read_text()))
    op = SettingsOperation(
        id=uuid4(),
        group="network",
        stage="applying",
        actor="admin",
        created_at=datetime.now(UTC),
        before=before,
        after=after,
    )
    preview = SettingsPreview(
        before=before, after=after, services=["proxy", "gateway"], wait_for_tasks=False
    )
    files = host.stage(op, preview)
    assert (tmp_path / runtime.COMPOSE).read_bytes() == compose
    assert (tmp_path / ".env").read_bytes() == env
    change = Change(
        operation=op,
        services=preview.services,
        drain=False,
        files=files,
        phase="commit",
        intent="hash",
    )
    assert "secret" not in change.model_dump_json()
    store.admit_deployment(op.id, uuid4(), change.model_dump_json())
    host.commit(change)
    host.commit(change)
    updated = json.loads((tmp_path / runtime.COMPOSE).read_bytes())["services"]
    assert updated["task-worker"]["environment"] == {
        "TOKEN": "$$literal",
        "CELERY_WORKER_MAX_TASKS_PER_CHILD": "7",
    }
    assert b"CELERY_WORKER_MAX_TASKS_PER_CHILD='7'" in (tmp_path / ".env").read_bytes()
    assert b"DVT_TOKEN='secret'" in (tmp_path / ".env").read_bytes()
    assert config["manager_origins"] == ["http://old:8888"]
    assert store.identity().public_url == "http://old"
    restarted = DeploymentSettings(config, _store(config))
    restarted.advance()
    assert not restarted.pending()
    assert store.identity().public_url == "https://new"
    assert restarted.host.inspect()[1] == after
    atomic_write(tmp_path / ".env", b"edit")
    with pytest.raises(DeploymentError, match="Local edits"):
        restarted.host.inspect()


def test_scale_up_is_scoped_and_never_recreates_existing_workers(monkeypatch, tmp_path):
    host = runtime.DeploymentRuntime({"data": str(tmp_path)}, None)
    monkeypatch.setattr(runtime, "_working_files", lambda _: ({}, None, None))
    monkeypatch.setattr(host, "_artifact", lambda *_: (tmp_path / "after", b""))
    commands = []
    monkeypatch.setattr(host, "_compose", lambda path, *args, **kwargs: commands.append(args))
    op = SimpleNamespace(group="workers", after=SimpleNamespace(workers=SimpleNamespace(count=4)))
    change = SimpleNamespace(
        operation=op, services=["task-worker"], drain=False, files={"current": digest_of(b"{}")}
    )
    host.switch(change)
    assert commands[0][-3:] == ("--scale", "task-worker=4", "task-worker")
    assert {"--no-recreate", "--no-deps", "--no-build", "--pull", "never"} <= set(commands[0])


def test_failed_scale_up_waits_for_original_workers_only_after_db_freeze(monkeypatch, tmp_path):
    host = runtime.DeploymentRuntime({"project": "dvt", "data": str(tmp_path)}, None)
    healthy = {"State": {"Running": True, "Restarting": False, "Paused": False}}
    rows = {
        "task-worker": [{**healthy, "Id": "worker-1"}, {**healthy, "Id": "new-unregistered-worker"}]
    }
    monkeypatch.setattr(runtime, "_containers", lambda _: rows)
    monkeypatch.setattr(host, "_database", lambda _: "pg")
    monkeypatch.setattr(runtime.ComposeMaintenanceHost, "sql", lambda *_: "frozen")
    monkeypatch.setattr(host, "_artifact", lambda *_: (None, b'["worker-1"]'))
    monkeypatch.setattr(
        host,
        "_registered",
        lambda roles, idle: idle and [row["Id"] for row in roles["task-worker"]] == ["worker-1"],
    )
    assert host.drained(SimpleNamespace(operation=SimpleNamespace(id=uuid4())), rollback=True)
