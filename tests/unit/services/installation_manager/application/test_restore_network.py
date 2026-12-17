from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.settings_contract import DeploymentConfig, HostInterface

from services.installation_manager.application import restore_network as restore
from services.installation_manager.domain.operation_state import OperationStage
from services.installation_manager.domain.release_manifest import (
    StagingError,
    canonical_json,
    digest_of,
    strict_json,
)
from services.installation_manager.host_bootstrap import CONTROL, atomic_write
from services.installation_manager.infrastructure.deployment_host import (
    DeploymentError,
    project,
    resolved,
)
from services.installation_manager.infrastructure.deployment_release import (
    committed_settings,
    project_settings,
)


@pytest.fixture
def backup(tmp_path, monkeypatch):
    op = SimpleNamespace(id=uuid4(), stage=OperationStage.BACKUP)
    directory = tmp_path / "staging"
    directory.mkdir(mode=0o700)
    (tmp_path / CONTROL).mkdir(mode=0o700)
    original = DeploymentConfig.model_validate(
        {
            "network": {
                "bindings": [
                    {"address": "192.0.2.4", "port": 81},
                    {"address": "192.0.2.4", "port": 8081},
                    {"address": "127.0.0.1", "port": 81},
                ],
                "public_urls": ["http://192.0.2.4:81", "http://dvt.example.org"],
            },
            "workers": {"count": 2, "memory_mib": 2048, "cpu_limit": 0.75},
        }
    )
    env = b"CELERY_WORKER_MAX_TASKS_PER_CHILD=8\nDVT_EXTERNAL_PORT=81\n"
    prior = {
        "instance": str(uuid4()),
        "config_digest": digest_of(env),
        "deployment_settings": {
            "version": 1,
            "revision": str(uuid4()),
            "config": original.model_dump(),
        },
    }
    model = {
        "services": {
            "gateway": {"environment": {}},
            "proxy": {},
            "task-worker": {"environment": {"CELERY_WORKER_MAX_TASKS_PER_CHILD": "8"}},
        }
    }
    project(model, original)
    marker = {
        "database_and_files_verified": True,
        "manifest_digest": digest_of(b"copy"),
        "backup_id": str(op.id),
    }
    config = {
        "data": str(tmp_path),
        "port": 8888,
        "manager_http": True,
        "public_url": original.network.public_urls[0],
    }
    atomic_write(tmp_path / CONTROL / "current-release.json", canonical_json(prior))
    atomic_write(directory / restore.MARKER, canonical_json(marker))
    atomic_write(directory / "restore-source.env", env)
    atomic_write(tmp_path / ".env", env)
    changed, validated = [], []
    store = SimpleNamespace(
        deployment_lock=nullcontext,
        active=lambda: op,
        current_step=lambda _: op,
        artifact_path=lambda *_: directory,
        update_restore_origin=lambda *args: changed.append(args),
    )
    monkeypatch.setattr(restore, "load_host", lambda _: config.copy())
    monkeypatch.setattr(
        restore,
        "interfaces",
        lambda _: [
            HostInterface(name="eth0", address="2001:db8::9"),
            HostInterface(name="lo", address="127.0.0.1"),
        ],
    )
    monkeypatch.setattr(
        restore, "validate_network", lambda _, network, __: validated.append(network)
    )
    return SimpleNamespace(**locals())


def test_upgrade_replaces_template_ports_and_retains_worker_overrides(backup, tmp_path):
    identity = SimpleNamespace(data_dir=str(tmp_path), instance_id=backup.prior["instance"])
    saved = committed_settings(identity)
    env = {
        "DVT_TASK_WORKERS_COUNT": "2",
        "DVT_EXTERNAL_PORT": "81",
        "DVT_PUBLIC_URL": ";".join(backup.original.network.public_urls),
    }
    model = deepcopy(backup.model)
    model["services"]["proxy"]["ports"] = [{"target": 80, "published": "81"}]
    model["services"]["task-worker"]["deploy"] = {"replicas": 4}
    full = deepcopy(model)
    project_settings(saved, env, model, full)
    assert model == full == backup.model
    for key in env:
        with pytest.raises(StagingError):
            project_settings(saved, {**env, key: "4"}, model)
    identity.instance_id = uuid4()
    with pytest.raises(StagingError):
        committed_settings(identity)


def test_remap_is_explicit_and_bound_to_verified_backup(backup, tmp_path):
    b = backup
    args = b.config, b.directory, b.marker, b.prior, b.model
    operator = b.config, b.store, b.op.id
    assert restore.restore_addresses(*operator).missing == ["192.0.2.4"]
    assert restore.prepare_network(*args, starting=False) is None
    with pytest.raises(DeploymentError, match="Remap"):
        restore.prepare_network(*args, starting=True)
    for invalid in ({}, {"192.0.2.4": "0.0.0.0"}, {"192.0.2.4": "192.0.2.7"}):
        with pytest.raises(DeploymentError):
            restore.restore_addresses(*operator, invalid)
    replacement = {"192.0.2.4": "2001:db8::9"}
    assert restore.restore_addresses(*operator, replacement).replacements == replacement
    assert restore.restore_addresses(*operator).replacements == replacement
    with pytest.raises(DeploymentError, match="different recovery"):
        restore.prepare_network(
            b.config,
            b.directory,
            {**b.marker, "manifest_digest": "other"},
            b.prior,
            b.model,
            starting=True,
        )
    target = restore.prepare_network(*args, starting=True)
    assert b.validated == [target.network, target.network]
    assert target.network.public_urls == ["http://[2001:db8::9]:81", "http://dvt.example.org"]
    assert [p.port for p in target.network.bindings] == [81, 8081, 81]
    assert target.workers == b.original.workers == resolved(b.model).workers
    assert b.prior["deployment_settings"]["revision"] == str(b.op.id)
    proof = restore.restore_intent(b.marker, target)
    assert proof != restore.restore_intent(b.marker, b.original)
    assert proof != restore.restore_intent(b.marker, None)
    atomic_write(b.directory / restore.AUTHORIZED, canonical_json(proof))
    with pytest.raises(DeploymentError, match="authorized"):
        restore.restore_addresses(*operator, replacement)
    restore.commit_network(*operator, b.directory, b.prior, b.model, target)
    host = strict_json((tmp_path / CONTROL / "host.json").read_bytes())
    assert host["manager_origins"] == ["http://192.0.2.4:8888"]
    assert b.changed == [(b.op.id, "http://[2001:db8::9]:81")]
    env = (tmp_path / ".env").read_bytes()
    assert b"CELERY_WORKER_MAX_TASKS_PER_CHILD=8\n" in env
    assert b"http://[2001:db8::9]:81;http://dvt.example.org" in env
    assert digest_of(env) == b.prior["config_digest"]


def test_legacy_backup_keeps_unmanaged_access_and_rejects_wrong_stage(backup):
    b = backup
    assert (
        restore.prepare_network(b.config, b.directory, b.marker, {}, b.model, starting=True) is None
    )
    b.op.stage = OperationStage.RECOVERING
    with pytest.raises(DeploymentError, match="unstarted"):
        restore.restore_addresses(b.config, b.store, b.op.id)
