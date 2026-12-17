import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from services.installation_manager import (
    candidate_api,
    candidate_executor,
    host_bootstrap,
    operator_api,
)
from services.installation_manager.application import host_takeover, online_operations
from services.installation_manager.application.installer_step import Settle
from services.installation_manager.application.offline_bundles import LocalOnly
from services.installation_manager.candidate_api import create_app
from services.installation_manager.domain.operation_state import (
    ArtifactKind,
    Checkpoint,
    CheckpointOutcome,
    FailureReason,
    InstanceIdentity,
    OperationKind,
    OperationRequest,
    OperationStage,
    ReleasePin,
)
from services.installation_manager.domain.release_manifest import StagingError, canonical_json
from services.installation_manager.infrastructure.installer_snapshot import (
    SwitchInstaller,
    SwitchRecord,
    SwitchState,
    write_record,
)
from services.installation_manager.infrastructure.operation_store import OperationStore
from services.installation_manager.infrastructure.staging_artifacts import artifact_directory
from services.installation_manager.kernel import installer_version

FIRST_INSTALLER = "registry.example.com/dvt/installation-manager@sha256:" + "1" * 64
COMMITTED = "registry.example.com/dvt/installation-manager@sha256:" + "2" * 64
TARGET = "registry.example.com/dvt/installation-manager@sha256:" + "3" * 64
MACHINE = {"Authorization": "Bearer fixture-token"}
ORIGIN = "https://localhost:8888"
PIN = ReleasePin("dvt-1.26.0", "sha256:" + "a" * 64)
NEXT = ReleasePin("dvt-1.27.0", "sha256:" + "b" * 64)
UPDATE = {"kind": "update", "version": "1.26.0", "manifest_digest": PIN.manifest_digest}


@pytest.fixture
def manager(tmp_path, monkeypatch):
    """The web manager of a host whose executor pointer still names its first installer."""
    instance = uuid4()
    control = tmp_path / host_bootstrap.CONTROL
    control.mkdir(mode=0o700)
    for name, contents in (("session-key", b"k" * 32), ("machine-token", b"fixture-token")):
        host_bootstrap.atomic_write(control / name, contents)
    config = {
        "version": 1, "instance": str(instance), "data": str(tmp_path), "project": "fixture",
        "address": "127.0.0.1", "port": 8888, "public_url": "http://fixture.invalid",
        "temporary": str(tmp_path), "manager": FIRST_INSTALLER, "candidate": FIRST_INSTALLER,
        "executor": FIRST_INSTALLER,
    }
    host_bootstrap.atomic_write(control / "host.json", json.dumps(config).encode())
    host_bootstrap.atomic_write(control / "current-manager", FIRST_INSTALLER.encode())
    host_bootstrap.atomic_write(control / "current-release.json", canonical_json({
        "instance": str(instance), "operation": str(uuid4()),
        "images": {"installation_manager": COMMITTED},
    }))
    store = OperationStore.for_host(tmp_path)
    store.establish_identity(InstanceIdentity(
        instance, str(tmp_path), "fixture", "127.0.0.1", 8888, "http://fixture.invalid",
    ))
    # The file checks of the root-owned host are replaced by the test user's ownership.
    monkeypatch.setattr(
        host_bootstrap, "load_host",
        lambda path: json.loads((path / host_bootstrap.CONTROL / "host.json").read_bytes()),
    )
    source = SimpleNamespace(version="1.25.0", revision="0070")
    monkeypatch.setattr(operator_api, "select_release", lambda *_: (
        SimpleNamespace(pin=PIN, following=(NEXT,)), source,
    ))
    monkeypatch.setattr(operator_api, "StagingDocker", lambda *_: None)
    monkeypatch.setattr(operator_api, "_configuration", lambda *_: (source, {}))

    def save_config(saved_store, _values):
        config_id = uuid4()
        artifact_directory(saved_store, ArtifactKind.CONFIG, config_id)
        return config_id

    monkeypatch.setattr(operator_api, "save_config", save_config)
    started = []
    monkeypatch.setattr(candidate_api, "launch", lambda _config, op: started.append(op))
    client = TestClient(create_app(config, store, None), base_url=ORIGIN)
    return SimpleNamespace(
        config=config, control=control, store=store, client=client, started=started,
    )


def _admit(manager, key="update"):
    return manager.client.post(
        "/api/operator/operations", json=UPDATE, headers={**MACHINE, "Idempotency-Key": key},
    )


def _executor(manager) -> str:
    return json.loads((manager.control / "host.json").read_bytes())["executor"]


def test_update_admission_makes_the_committed_installer_the_executor(manager):
    response = _admit(manager)

    assert response.status_code == 202
    operation = manager.store.active()
    assert manager.started == [str(operation.id)]
    assert operation.request.release == PIN
    assert manager.store.route_target(operation.id) == NEXT
    assert _executor(manager) == COMMITTED
    assert (manager.control / "current-manager").read_text() == COMMITTED

    # A replay admits nothing new and leaves the pointers alone.
    host_bootstrap.atomic_write(
        manager.control / "host.json",
        json.dumps({**manager.config, "executor": TARGET}).encode(),
    )
    replay = _admit(manager)
    assert replay.status_code == 202 and replay.json()["id"] == str(operation.id)
    assert _executor(manager) == TARGET


def _leftover_switch(manager) -> SwitchRecord:
    record = SwitchRecord(
        instance=manager.config["instance"], operation=uuid4(), release=PIN,
        from_=SwitchInstaller(COMMITTED, "1.25.0", 1), to=SwitchInstaller(TARGET, "1.26.0", 1),
        state=SwitchState.SWITCHING,
    )
    data = manager.control.parent
    write_record(data, record)
    record = SwitchRecord(
        record.instance, record.operation, record.release, record.from_, record.to,
        SwitchState.SWITCHED,
    )
    write_record(data, record)
    return record


def test_admission_with_a_leftover_switch_starts_its_settle_and_asks_to_retry(
    manager, monkeypatch,
):
    record = _leftover_switch(manager)
    settles = []
    monkeypatch.setattr(operator_api, "launch", lambda config, op: settles.append((config, op)))

    response = _admit(manager)

    assert response.status_code == 503
    assert "retry shortly" in response.json()["detail"]
    assert settles == [(manager.config, str(record.operation))]
    assert manager.store.active() is None and manager.started == []
    assert _executor(manager) == FIRST_INSTALLER

    # A failed start of the settle still answers that the caller retries.
    def refuse(*_):
        raise RuntimeError("The executor name belongs to a different container")

    monkeypatch.setattr(operator_api, "launch", refuse)
    assert _admit(manager).status_code == 503
    assert manager.store.active() is None


def test_admission_with_an_unreadable_switch_record_is_refused_without_a_settle(
    manager, monkeypatch,
):
    _leftover_switch(manager)
    (manager.control / "installer-switch" / "switch.json").chmod(0o644)
    settles = []
    monkeypatch.setattr(operator_api, "launch", lambda *args: settles.append(args))

    response = _admit(manager)

    assert response.status_code == 503
    assert settles == [] and manager.store.active() is None


def test_route_runs_the_installer_step_of_each_step_after_the_previous_one_settled(
    tmp_path, monkeypatch,
):
    """As the first step's target installer: its switch commits, then step two goes forward."""
    def step(pin):
        return SimpleNamespace(
            id=uuid4(), stage=OperationStage.INSTALLER,
            request=OperationRequest(OperationKind.UPDATE, pin),
        )

    first, second = step(PIN), step(NEXT)
    operations = {first.id: first, second.id: second}
    route = [first, second]
    store = SimpleNamespace(
        get=operations.get, artifact_path=lambda *_: tmp_path,
        route_root=lambda _: first.id, current_step=lambda _: route[0],
    )
    calls = []

    def forward(_config, _store, operation):
        calls.append(("forward", operation.id))
        return operation is second  # The second step is handed to its target installer.

    def apply(_config, _store, operation):
        calls.append(("apply", operation.id))
        operation.stage = OperationStage.SUCCEEDED
        route.pop(0)

    def settle(_config, _store):
        calls.append(("settle",))
        return Settle.CONTINUE

    monkeypatch.setattr(candidate_executor, "forward", forward)
    monkeypatch.setattr(candidate_executor, "_execute_application", apply)
    monkeypatch.setattr(candidate_executor, "settle_journal", settle)

    assert candidate_executor.execute({}, store, first.id) is Settle.STOP
    assert calls == [
        ("forward", first.id), ("apply", first.id), ("settle",), ("forward", second.id),
    ]


def test_route_stops_when_the_settle_after_a_step_stops(tmp_path, monkeypatch):
    operation = SimpleNamespace(
        id=uuid4(), stage=OperationStage.PREPARED,
        request=OperationRequest(OperationKind.UPDATE, PIN),
    )
    store = SimpleNamespace(
        get=lambda _: operation, artifact_path=lambda *_: tmp_path,
        route_root=lambda _: operation.id,
        current_step=lambda _: pytest.fail("A stopped settle ends the action"),
    )
    applied = []
    monkeypatch.setattr(candidate_executor, "forward", lambda *_: False)
    monkeypatch.setattr(
        candidate_executor, "_execute_application", lambda *args: applied.append(args[2]),
    )
    monkeypatch.setattr(candidate_executor, "settle_journal", lambda *_: Settle.STOP)
    assert candidate_executor.execute({}, store, operation.id) is Settle.STOP
    assert applied == [operation]


def test_handoff_waits_for_old_runtime_even_when_it_owns_same_step(tmp_path, monkeypatch):
    operation_id, instance = str(uuid4()), str(uuid4())
    control = tmp_path / host_bootstrap.CONTROL
    control.mkdir()
    (control / "current-manager").write_text("new-image")
    old = SimpleNamespace(returncode=0, stdout=json.dumps([{
        "Config": {
            "Image": "old-image",
            "Labels": {"dvt.executor.operation": operation_id, "dvt.executor.instance": instance},
        },
        "State": {"Running": True},
    }]))
    docker = iter((old, SimpleNamespace(returncode=1)))
    monkeypatch.setattr(host_bootstrap, "docker", lambda *_args, **_kwargs: next(docker))
    monkeypatch.setattr(host_bootstrap, "active_id", lambda _: operation_id)
    monkeypatch.setattr(host_bootstrap.time, "sleep", lambda _: None)
    launched = []
    monkeypatch.setattr(host_bootstrap, "launch", lambda *args: launched.append(args))
    config = {"data": str(tmp_path), "instance": instance}
    host_bootstrap.launch_after_executor(config, operation_id)
    assert launched == [(config, operation_id)]


@pytest.mark.parametrize(
    "stage", [OperationStage.ADMITTED, OperationStage.INSTALLER, OperationStage.PREPARING],
)
def test_online_update_before_preparation_goes_to_online_preparation(monkeypatch, stage):
    operation = SimpleNamespace(
        id=uuid4(), stage=stage,
        request=OperationRequest(OperationKind.UPDATE, ReleasePin("dvt-1.26.0", "sha256:" + "1" * 64)),
    )
    prepared = []
    monkeypatch.setattr(candidate_executor, "is_online", lambda _store, _operation: True)
    monkeypatch.setattr(
        candidate_executor, "prepare_online",
        lambda _config, _store, item: prepared.append(item) or False,
    )
    candidate_executor._execute_application({}, SimpleNamespace(), operation)
    assert prepared == [operation]


def _offline_preparation(tmp_path, monkeypatch, kind, stage):
    """Run the executor on an offline operation; return what VerifiedStaging was given."""
    control = tmp_path / host_bootstrap.CONTROL
    control.mkdir(mode=0o700)
    host_bootstrap.atomic_write(control / "current-manager", COMMITTED.encode())
    # A purely offline host: no catalog settings.
    config = {
        "data": str(tmp_path), "temporary": str(tmp_path), "backup": str(tmp_path),
        "containerd_root": "/var/lib/containerd",
    }
    operation = SimpleNamespace(
        id=uuid4(), stage=stage,
        request=OperationRequest(kind, PIN, bundle_id=uuid4(), config_id=uuid4()),
    )
    source = SimpleNamespace(pin=ReleasePin("dvt-1.25.0", "sha256:" + "c" * 64))
    calls = []

    class Staging:
        def __init__(self, _store, trust, downloader, docker, paths, version, **settings):
            calls.append((trust, downloader, docker, paths, version, settings))

        def prepare(self, operation_id, url, **arguments):
            calls.append((operation_id, url, arguments))
            raise StagingError(FailureReason.INVALID_PACKAGE, "Stop", "Here")

    monkeypatch.setattr(online_operations, "VerifiedStaging", Staging)
    monkeypatch.setattr(online_operations, "local_trust", lambda _data, default: ("trust", default))
    monkeypatch.setattr(online_operations, "_configuration", lambda *_: (source, {}))
    candidate_executor._execute_application(config, SimpleNamespace(), operation)
    return operation, source, calls


@pytest.mark.parametrize("stage", [OperationStage.INSTALLER, OperationStage.PREPARING])
def test_offline_update_before_preparation_is_prepared_from_local_images(
    tmp_path, monkeypatch, stage,
):
    operation, source, calls = _offline_preparation(
        tmp_path, monkeypatch, OperationKind.UPDATE, stage,
    )
    (trust, downloader, docker, paths, version, settings), prepared = calls
    assert trust == ("trust", None)
    assert isinstance(downloader, LocalOnly)
    assert (docker.config_dir, docker.registry_hosts) == (
        tmp_path / host_bootstrap.CONTROL / "docker", frozenset(),
    )
    host_os = Path("/run/dvt-host-os")
    assert paths.os_release == (host_os if host_os.is_file() else Path("/etc/os-release"))
    assert version == installer_version()
    assert settings["http_manager"] is False
    assert prepared == (
        operation.id, "",
        {"observed": source, "applied": source.pin, "bootstrap_image": COMMITTED},
    )


def test_offline_installation_is_left_to_the_command_line_tool(tmp_path, monkeypatch):
    _, _, calls = _offline_preparation(
        tmp_path, monkeypatch, OperationKind.INSTALL, OperationStage.PREPARING,
    )
    assert calls == []


def test_update_admission_takes_over_the_host_files_before_naming_the_executor(
    manager, monkeypatch,
):
    events = []

    def take_over(_config, _store, *, caller):
        events.append(("take_over", caller))
        return host_takeover.HostFiles(
            host_takeover.HostFilesState.CURRENT, None, datetime.now(UTC),
        )

    original = operator_api.select_installer

    def select_installer(config, image):
        events.append(("select", image))
        original(config, image)

    monkeypatch.setattr(host_takeover, "take_over", take_over)
    monkeypatch.setattr(operator_api, "select_installer", select_installer)
    assert _admit(manager).status_code == 202
    assert events == [("take_over", host_takeover.Caller.ADMISSION), ("select", COMMITTED)]
    settings = manager.client.get("/api/operator/settings", headers=MACHINE).json()
    assert settings["host_files"]["state"] == "current"


def test_host_file_take_over_never_blocks_an_update(manager, monkeypatch):
    # The real take-over refuses here: current-manager names the first installer.
    assert _admit(manager, "refused").status_code == 202
    settings = manager.client.get("/api/operator/settings", headers=MACHINE).json()
    assert (settings["host_files"]["state"], settings["host_files"]["reason"]) == (
        "failed", "manager_mismatch",
    )
    with manager.store.claim(manager.store.active().id) as owner:
        owner.checkpoint(Checkpoint(OperationStage.CANCELLED, CheckpointOutcome.VERIFIED))

    def broken(*_args, **_kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(host_takeover, "take_over", broken)
    assert _admit(manager, "broken").status_code == 202
    assert manager.store.active() is not None
    assert _executor(manager) == COMMITTED
