import subprocess
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from services.installation_manager.application import application_apply as apply, installer_step
from services.installation_manager.domain.operation_state import (
    ArtifactKind,
    Checkpoint,
    CheckpointOutcome,
    FailureReason,
    InstanceIdentity,
    Observation,
    OperationKind,
    OperationRequest,
    OperationStage,
    ReleasePin,
)
from services.installation_manager.domain.release_manifest import canonical_json, digest_of
from services.installation_manager.infrastructure.installer_snapshot import (
    SwitchInstaller,
    SwitchOutcome,
    SwitchRecord,
    SwitchState,
    UnreadableSwitchRecord,
    read_record,
    write_record,
)
from services.installation_manager.infrastructure.operation_store import OperationStore
from services.installation_manager.infrastructure.staging_artifacts import artifact_directory


def test_apply_waits_for_full_readiness_and_retries_resume_without_migration(tmp_path, monkeypatch):
    store = OperationStore.for_host(tmp_path)
    identity = InstanceIdentity(uuid4(), "/test", "test", "127.0.0.1", 18888, "http://test:18080")
    store.establish_identity(identity)
    manifest = "sha256:" + "1" * 64
    gateway = "sha256:" + "2" * 64
    request = OperationRequest(OperationKind.INSTALL, ReleasePin("fixture", manifest))
    operation = store.admit(request, idempotency_key="fixture")
    with store.claim(operation.id) as owner:
        owner.checkpoint(Checkpoint(OperationStage.PREPARING))
        owner.checkpoint(
            Checkpoint(OperationStage.PREPARED, observation=Observation(target_revision="0070"))
        )

    control = tmp_path / apply.CONTROL
    control.mkdir()
    path = control / "current-release.json"
    config = {"data": str(tmp_path)}
    plan = {"services": {"gateway": "fixture/gateway@" + gateway}, "profiles": []}
    environment = {"DVT_TASK_WORKERS_COUNT": "1"}
    calls = []
    state = {
        "postgres": False,
        "migrated": False,
        "ready": False,
        "resumed": False,
        "historical": False,
        "receipt": False,
        "pg": "postgres",
    }
    release = SimpleNamespace(
        version="1.2.3",
        release_id="fixture",
        database_schema=SimpleNamespace(required_extensions=[]),
    )

    class Host:
        def __init__(self, _config, directory, _model, _plan, _deadline):
            self.path = directory / "application.compose.yaml"

        @staticmethod
        def bind_images():
            pass

        @staticmethod
        def containers():
            return {"postgres": [object()]} if state["postgres"] else {}

        @staticmethod
        def database_identity(_pg):
            return "123:456"

        @staticmethod
        def up(service=None, **_kwargs):
            calls.append((service, store.get(operation.id).stage))
            if service == "postgres":
                state["postgres"] = True
            if service == "migrate":
                # Compose recreates PostgreSQL when its definition changed in the release.
                state["pg"] = "postgres-recreated"
            return True

        @staticmethod
        def wait_for_database():
            return state["pg"]

        @staticmethod
        def phase(*_args):
            return "done" if state["receipt"] else None

        @staticmethod
        def migration_locked(_pg):
            return False

        @staticmethod
        def revision(*_args):
            return "0070" if state["migrated"] else None

        @staticmethod
        def migration_done(*_args):
            return state["migrated"]

        @staticmethod
        def wait_for_migration(pg, *_args):
            assert pg == state["pg"]  # Never the container that Compose replaced.
            state["migrated"] = True

        @staticmethod
        def app_ready(pg, *_args):
            assert pg == state["pg"]
            return state["ready"]

        @staticmethod
        def wait_for_application(*_args):
            return state["ready"]

        @staticmethod
        def retire_stopped_services():
            pass

        @staticmethod
        def restore_restart_policy():
            assert state["ready"]

        @staticmethod
        def resume(*_args):
            assert store.get(operation.id).stage is OperationStage.RESUMING
            assert path.is_file()  # Durable pointer precedes opening admission.
            return state["resumed"]

    def staged(*_args):
        return (
            release,
            plan,
            {"services": {k: {} for k in apply.MANAGED_ROLES | {"installation_manager"}}},
            environment,
            None,
            state["historical"],
        )

    monkeypatch.setattr(apply, "ComposeApplicationHost", Host)
    monkeypatch.setattr(apply.ApplicationApply, "_staged", staged)
    monkeypatch.setattr(apply.ApplicationApply, "_support", lambda *_: None)
    monkeypatch.setattr(apply.ApplicationApply, "_manager_images", lambda *_: ("old", "new"))
    monkeypatch.setattr(apply.ApplicationApply, "_apply_manager_health", lambda *_: None)
    executor = apply.ApplicationApply(store, config, lambda *_: None)
    executor.execute(operation.id)
    assert store.get(operation.id).stage is OperationStage.VERIFYING
    assert not path.exists()
    assert not (tmp_path / ".env").exists()
    assert calls == [
        ("postgres", OperationStage.MIGRATING),
        ("migrate", OperationStage.MIGRATING),
        (None, OperationStage.APPLYING),
    ]

    state["ready"] = True
    state["historical"] = True
    executor.execute(operation.id)
    assert store.get(operation.id).stage is OperationStage.VERIFYING
    assert not path.exists()

    state["receipt"] = True
    executor.execute(operation.id)
    assert store.get(operation.id).stage is OperationStage.RESUMING
    assert path.is_file()
    assert (tmp_path / ".env").is_file()
    assert (tmp_path / "docker-compose.yaml").is_file()
    assert len(calls) == 3

    state["resumed"] = True
    executor.execute(operation.id)
    result = store.get(operation.id)
    assert result.stage is OperationStage.SUCCEEDED
    assert result.observation.observed_digest == gateway
    assert len(calls) == 3


def test_missing_target_manager_restores_previous_digest_at_same_address(tmp_path, monkeypatch):
    control = tmp_path / apply.CONTROL
    control.mkdir()
    operation_id = uuid4()
    claim_id = uuid4()
    owner = SimpleNamespace(record=SimpleNamespace(claim_id=claim_id))
    operation = SimpleNamespace(id=operation_id)
    previous = "fixture/manager@sha256:" + "3" * 64
    target = "fixture/manager@sha256:" + "4" * 64
    config = {"data": str(tmp_path), "address": "127.0.0.1", "port": 18888}
    host = SimpleNamespace(containers=dict)
    effects = []

    def replace_manager(host_config, reference, _path):
        effects.append((host_config["address"], host_config["port"], reference))

    def probe(_config, _store, requested_operation, requested_claim):
        assert effects == [("127.0.0.1", 18888, previous)]
        assert (requested_operation, requested_claim) == (operation_id, claim_id)

    monkeypatch.setattr(apply, "apply_manager", replace_manager)
    with pytest.raises(apply.ApplyError, match="Restored the previous web manager"):
        apply.ApplicationApply(None, config, probe)._apply_manager_health(
            host, tmp_path, (previous, target), operation, owner
        )
    assert (control / "current-manager").read_text() == previous


def test_first_install_rejects_target_manager_without_wizard_support(tmp_path, monkeypatch):
    control = tmp_path / apply.CONTROL
    control.mkdir(mode=0o700)
    source, target = "fixture/current", "fixture/previous-release"
    apply.atomic_write(control / "current-manager", source.encode())
    plan = {
        "observed_images": {"installation_manager": source},
        "services": {"installation_manager": target},
    }
    config = {"data": str(tmp_path), "manager_origins": ["http://localhost:8888"]}

    def inspect(host_config, command):
        if host_config["manager"] == target and command == "candidate-inspect-wizard":
            raise subprocess.CalledProcessError(2, command)
        return str(apply.FORMAT_VERSION)

    monkeypatch.setattr(apply, "init_container", inspect)
    executor = apply.ApplicationApply(None, config, lambda *_: None)
    operation = SimpleNamespace(stage=OperationStage.PREPARED)
    with pytest.raises(apply.ApplyError) as error:
        executor._manager_images(operation, plan)
    assert error.value.reason == apply.FailureReason.INCOMPATIBLE_RELEASE

    del config["manager_origins"]
    assert executor._manager_images(operation, plan) == (source, target)


_SOURCE_DIGEST = "sha256:" + "5" * 64
_COMMITTED = {
    role: f"registry.example.com/dvt/{role}@sha256:{index * 64}"
    for role, index in (
        ("gateway", "6"), ("postgres", "7"), ("migrate", "8"), ("installation_manager", "9"),
    )
}
_TARGET_INSTALLER = "registry.example.com/dvt/installation_manager@sha256:" + "a" * 64
_SOURCE = {role: image for role, image in _COMMITTED.items() if role != "migrate"}
_SWITCHED = {**_SOURCE, "installation_manager": _TARGET_INSTALLER}


def _switch(data, instance, *states):
    record = SwitchRecord(
        instance=instance,
        operation=uuid4(),
        release=ReleasePin("dvt-1.26.0", "sha256:" + "b" * 64),
        from_=SwitchInstaller(_COMMITTED["installation_manager"], "1.25.0", 1),
        to=SwitchInstaller(_TARGET_INSTALLER, "1.26.0", 1),
        state=SwitchState.SWITCHING,
    )
    for state in states:
        outcome = SwitchOutcome("retry", None) if state is SwitchState.RETURNING else None
        record = SwitchRecord(
            record.instance, record.operation, record.release, record.from_, record.to,
            state, outcome,
        )
        write_record(data, record)


class _Reached(Exception):
    """The return passed the source comparison and started to build the old deployment."""


@pytest.fixture
def source_at_backup(tmp_path, monkeypatch):
    store = OperationStore.for_host(tmp_path)
    identity = InstanceIdentity(uuid4(), str(tmp_path), "dvt", "127.0.0.1", 18888, "http://test")
    store.establish_identity(identity)
    operation = store.admit(
        OperationRequest(OperationKind.UPDATE, ReleasePin("dvt-1.26.0", "sha256:" + "b" * 64)),
        idempotency_key="return",
    )
    with store.claim(operation.id) as owner:
        for stage in (OperationStage.PREPARING, OperationStage.PREPARED, OperationStage.MAINTENANCE):
            owner.checkpoint(Checkpoint(stage))
        owner.checkpoint(Checkpoint(OperationStage.BACKUP, observation=Observation(
            source_revision="0070", source_digest=_SOURCE_DIGEST,
        )))
    control = tmp_path / apply.CONTROL
    control.mkdir(mode=0o700)
    environment, compose = b"DVT_FIXTURE=1\n", b"{}"
    apply.atomic_write(tmp_path / ".env", environment)
    apply.atomic_write(tmp_path / "docker-compose.yaml", compose)
    apply.atomic_write(control / "current-release.json", canonical_json({
        "instance": str(identity.instance_id), "manifest_digest": _SOURCE_DIGEST,
        "revision": "0070", "images": _COMMITTED, "profiles": [],
        "config_digest": digest_of(environment), "compose_digest": digest_of(compose),
    }))
    directory = artifact_directory(store, ArtifactKind.STAGING, operation.id)
    config = {
        "data": str(tmp_path), "project": "dvt", "temporary": str(tmp_path),
        "backup": str(tmp_path / "backup"),
    }

    def stage(source_images):
        apply.atomic_write(directory / "plan.json", canonical_json({
            "observed_revision": "0070", "applied_manifest_digest": _SOURCE_DIGEST,
            "observed_images": source_images, "platform": "linux/amd64",
        }))
        apply.atomic_write(directory / "maintenance.json", canonical_json({
            "operation_id": str(operation.id), "instance_id": str(identity.instance_id),
            "backup_id": str(operation.id), "source_revision": "0070",
            "source_digest": _SOURCE_DIGEST, "source_images": source_images,
            "compose_project": "dvt",
        }))

    def host(*_args):
        raise _Reached

    monkeypatch.setattr(apply, "safe_path", Path)
    monkeypatch.setattr(apply, "ComposeApplicationHost", host)
    executor = apply.ApplicationApply(store, config, lambda *_: None)
    return tmp_path, identity.instance_id, store, operation, executor, stage


@pytest.mark.parametrize(("states", "observed", "accepted"), [
    ((), _SOURCE, True),
    ((), _SWITCHED, False),
    ((SwitchState.SWITCHING,), _SOURCE, True),
    ((SwitchState.SWITCHING,), _SWITCHED, False),
    ((SwitchState.SWITCHING, SwitchState.RETURNING), _SWITCHED, False),
    ((SwitchState.SWITCHING, SwitchState.SWITCHED), _SWITCHED, True),
    ((SwitchState.SWITCHING, SwitchState.SWITCHED), _SOURCE, False),
    (
        (SwitchState.SWITCHING, SwitchState.SWITCHED),
        {**_SWITCHED, "gateway": _COMMITTED["postgres"]},
        False,
    ),
    ((SwitchState.SWITCHING, SwitchState.SWITCHED, SwitchState.RETURNING), _SWITCHED, False),
])
def test_return_to_source_expects_the_switched_installer_only_while_switched(
    source_at_backup, states, observed, accepted,
):
    data, instance, store, operation, executor, stage = source_at_backup
    _switch(data, instance, *states)
    stage(observed)
    if accepted:
        with pytest.raises(_Reached):
            executor._return_before_migration(store.get(operation.id))
    else:
        with pytest.raises(apply.ApplyError, match="The working source changed"):
            executor._return_before_migration(store.get(operation.id))


@pytest.mark.parametrize("switched", [False, True])
def test_return_to_source_expects_the_running_manager_to_be_ready(
    source_at_backup, monkeypatch, switched,
):
    data, instance, store, operation, executor, stage = source_at_backup
    plans = []

    def host(_config, _directory, _model, plan, _deadline):
        plans.append(plan)
        raise _Reached

    monkeypatch.setattr(apply, "ComposeApplicationHost", host)
    if switched:
        _switch(data, instance, SwitchState.SWITCHING, SwitchState.SWITCHED)
    stage(_SWITCHED if switched else _SOURCE)
    with pytest.raises(_Reached):
        executor._return_before_migration(store.get(operation.id))
    # Readiness compares the running containers with these images: after a switch the target
    # release's installer is the manager until the installer return.
    manager = _TARGET_INSTALLER if switched else _COMMITTED["installation_manager"]
    assert plans[0]["services"] == {**_COMMITTED, "installation_manager": manager}


def test_return_to_source_stops_on_an_unreadable_switch_record(source_at_backup):
    data, instance, store, operation, executor, stage = source_at_backup
    _switch(data, instance, SwitchState.SWITCHING, SwitchState.SWITCHED)
    stage(_SWITCHED)
    (data / apply.CONTROL / "installer-switch" / "switch.json").chmod(0o644)
    with pytest.raises(UnreadableSwitchRecord):
        executor._return_before_migration(store.get(operation.id))
    executor.return_to_source(operation.id)
    failure = store.first_failure(operation.id)
    assert store.get(operation.id).stage is OperationStage.BACKUP
    assert failure.checkpoint.outcome is CheckpointOutcome.RETRYABLE_ERROR
    assert failure.checkpoint.reason is FailureReason.BACKUP
    directory = store.artifact_path(ArtifactKind.STAGING, operation.id)
    assert not (directory / "return-to-source.json").exists()


@pytest.mark.parametrize("switched", [False, True])
def test_return_to_source_leaves_the_end_of_a_switched_update_to_the_installer_return(
    source_at_backup, monkeypatch, switched,
):
    data, instance, store, operation, executor, _ = source_at_backup
    record = SwitchRecord(
        instance, operation.id, operation.request.release,
        SwitchInstaller(_COMMITTED["installation_manager"], "1.25.0", 1),
        SwitchInstaller(_TARGET_INSTALLER, "1.26.0", 1), SwitchState.SWITCHING,
    )
    if switched:
        write_record(data, record)
        write_record(data, SwitchRecord(
            instance, operation.id, record.release, record.from_, record.to, SwitchState.SWITCHED,
        ))
    monkeypatch.setattr(installer_step, "installer_version", lambda: "1.26.0")
    monkeypatch.setattr(apply.ApplicationApply, "_return_before_migration", lambda *_: None)

    executor.return_to_source(operation.id)

    if switched:
        # The caller's settle returns to the previous installer, which records the end.
        assert store.get(operation.id).stage is OperationStage.BACKUP
        assert read_record(data).state is SwitchState.RETURNING
        assert read_record(data).outcome == SwitchOutcome("cancelled", None)
    else:
        assert store.get(operation.id).stage is OperationStage.CANCELLED
