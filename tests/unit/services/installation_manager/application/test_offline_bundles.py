import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from services.installation_manager.application import installer_step, offline_bundles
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
from services.installation_manager.domain.release_manifest import (
    InstallerTooOld,
    StagingError,
    canonical_json,
    digest_of,
)
from services.installation_manager.host_bootstrap import CONTROL, atomic_write
from services.installation_manager.infrastructure.catalog_files import read_selected_manifest
from services.installation_manager.infrastructure.installer_snapshot import (
    SwitchInstaller,
    SwitchOutcome,
    SwitchRecord,
    SwitchState,
    write_record,
)
from services.installation_manager.infrastructure.operation_store import OperationStore
from services.installation_manager.infrastructure.staging_artifacts import artifact_directory
from services.installation_manager.kernel import InstallerInfo

_DIGEST = "@sha256:"
_COMMITTED = {
    role: f"registry.example.com/dvt/{role}{_DIGEST}{index * 64}"
    for role, index in (
        ("gateway", "1"), ("postgres", "2"), ("migrate", "3"), ("installation_manager", "4"),
    )
}
_TARGET_INSTALLER = f"registry.example.com/dvt/installation_manager{_DIGEST}{'5' * 64}"


def _switch(data, instance, *states):
    record = SwitchRecord(
        instance=instance,
        operation=uuid4(),
        release=ReleasePin("dvt-1.26.0", "sha256:" + "6" * 64),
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


@pytest.fixture
def committed(tmp_path, monkeypatch):
    instance = uuid4()
    control = tmp_path / CONTROL
    control.mkdir(mode=0o700)
    environment, compose = b"DVT_FIXTURE=1\n", b"{}"
    atomic_write(tmp_path / ".env", environment)
    atomic_write(tmp_path / "docker-compose.yaml", compose)
    atomic_write(control / "current-release.json", canonical_json({
        "format_version": 1, "instance": str(instance), "release_id": "dvt-1.25.0",
        "manifest_digest": "sha256:" + "7" * 64, "version": "1.25.0", "revision": "0070",
        "database": "123:42", "images": _COMMITTED,
        "config_digest": digest_of(environment), "compose_digest": digest_of(compose),
    }))
    running = {"State": {"Running": True}, "Image": "running-image-id", "Id": "container-id"}
    monkeypatch.setattr(
        offline_bundles, "_containers", lambda _: {"gateway": [running], "postgres": [running]},
    )
    answers = {"SELECT version_num FROM alembic_version": "0070", offline_bundles.DATABASE_ID: "123:42"}
    monkeypatch.setattr(
        offline_bundles.ComposeMaintenanceHost, "sql", staticmethod(lambda _, query: answers[query]),
    )
    monkeypatch.setattr(offline_bundles, "validate_config", lambda _: None)
    config = {"data": str(tmp_path), "instance": str(instance), "project": "dvt"}
    store = SimpleNamespace(identity=lambda: SimpleNamespace(instance_id=instance))
    local = SimpleNamespace(
        inspect_image=lambda *_: {"RepoDigests": [_COMMITTED["gateway"]]},
        _checked=lambda *_: b"DVT_FIXTURE=1\n",
    )

    def configuration():
        observed, _ = offline_bundles._configuration(config, store, None, local)
        return observed.images

    return tmp_path, instance, configuration


@pytest.mark.parametrize("states", [
    (),
    (SwitchState.SWITCHING,),
    (SwitchState.SWITCHING, SwitchState.RETURNING),
    (SwitchState.SWITCHING, SwitchState.SWITCHED, SwitchState.RETURNING),
])
def test_source_keeps_the_committed_installer_without_a_committed_switch(committed, states):
    data, instance, configuration = committed
    _switch(data, instance, *states)
    expected = {role: image for role, image in _COMMITTED.items() if role != "migrate"}
    assert configuration() == expected


def test_source_expects_the_target_installer_only_after_a_committed_switch(committed):
    data, instance, configuration = committed
    _switch(data, instance, SwitchState.SWITCHING, SwitchState.SWITCHED)
    assert configuration() == {
        "gateway": _COMMITTED["gateway"],
        "postgres": _COMMITTED["postgres"],
        "installation_manager": _TARGET_INSTALLER,
    }


def test_unreadable_switch_record_refuses_the_source(committed):
    data, instance, configuration = committed
    _switch(data, instance, SwitchState.SWITCHING, SwitchState.SWITCHED)
    (data / CONTROL / "installer-switch" / "switch.json").chmod(0o644)
    with pytest.raises(StagingError) as error:
        configuration()
    assert error.value.reason.value == "incompatible_release"


# The offline installer step (H)

_PIN = ReleasePin("dvt-1.26.0", "sha256:" + "8" * 64)
_SIGNED = b'{"signed":"manifest"}'
_INFO = {"format": 1, "version": "1.25.0", "kernels": [1], "journal_formats": [1]}


def _bundle(minimum="1.25.0"):
    image = SimpleNamespace(reference=_TARGET_INSTALLER)
    return SimpleNamespace(
        id=uuid4(), pin=_PIN, signed=_SIGNED, index={"platform": "linux/amd64"},
        release=SimpleNamespace(
            channel="stable",
            database_schema=SimpleNamespace(target_revision="0080"),
            compatibility=SimpleNamespace(minimum_preparer_version=minimum),
            platforms={"linux/amd64": SimpleNamespace(images={"installation_manager": image})},
        ),
    )


def _args(**values):
    return SimpleNamespace(**{
        "action": "update", "operation_id": None, "config": None, "confirm_rc": False, **values,
    })


@pytest.fixture
def h_host(tmp_path, monkeypatch):
    """A committed host whose installed installer has the offline step; Docker is recorded."""
    data = tmp_path / "dvt"
    data.mkdir(mode=0o700)
    instance = uuid4()
    store = OperationStore.for_host(data)
    store.establish_identity(
        InstanceIdentity(instance, str(data), "dvt", "127.0.0.1", 8888, "https://dvt.test")
    )
    (data / CONTROL).mkdir(mode=0o700)
    atomic_write(data / CONTROL / "current-release.json", canonical_json({
        "instance": str(instance), "version": "1.25.0", "images": _COMMITTED,
    }))
    config = {"data": str(data), "instance": str(instance), "temporary": str(tmp_path)}
    events = []
    clock = {"now": 0.0}

    def configuration(*_):
        events.append("configuration")
        return SimpleNamespace(revision="0079"), {"DVT_FIXTURE": "1"}

    def save_config(saved_store, _values):
        config_id = uuid4()
        artifact_directory(saved_store, ArtifactKind.CONFIG, config_id)
        return config_id

    def sleep(seconds):
        clock["now"] += seconds

    def launch(_config, operation_id):
        events.append(("launch", operation_id))
        # The installer step and the target's preparation, as the executors write them.
        with store.claim(UUID(operation_id)) as owner:
            for stage in (OperationStage.INSTALLER, OperationStage.PREPARING):
                owner.checkpoint(Checkpoint(stage))
            owner.checkpoint(Checkpoint(OperationStage.PREPARED, CheckpointOutcome.VERIFIED))

    monkeypatch.setattr(offline_bundles, "_configuration", configuration)
    monkeypatch.setattr(offline_bundles, "save_config", save_config)
    monkeypatch.setattr(
        offline_bundles, "verify_oci_payloads",
        lambda _bundle, *, references: events.append(("verify", references)) or {"verified": 1},
    )
    monkeypatch.setattr(
        offline_bundles, "import_offline_images",
        lambda _bundle, _local, _deadline, *, verified: events.append(("import", verified)),
    )
    monkeypatch.setattr(offline_bundles, "check_image", lambda image: events.append(("local", image)))
    monkeypatch.setattr(
        offline_bundles, "select_installer", lambda _config, image: events.append(("select", image)),
    )
    monkeypatch.setattr(
        offline_bundles, "_publish", lambda bundle, *_: events.append(("publish", bundle.id)),
    )
    monkeypatch.setattr(offline_bundles, "launch", launch)
    monkeypatch.setattr(offline_bundles, "_busy", lambda _config: False)
    monkeypatch.setattr(offline_bundles.time, "sleep", sleep)
    monkeypatch.setattr(offline_bundles.time, "monotonic", lambda: clock["now"])
    return SimpleNamespace(
        data=data, instance=instance, store=store, config=config, events=events, clock=clock,
        info=InstallerInfo("1.25.0", (1,), (1,), (1,)),
    )


def _admitted(h_host, *stages):
    operation = h_host.store.admit(
        OperationRequest(OperationKind.UPDATE, _PIN, bundle_id=uuid4(), config_id=uuid4()),
        idempotency_key=f"offline-{uuid4()}",
    )
    with h_host.store.claim(operation.id) as owner:
        for stage, outcome in stages:
            owner.checkpoint(Checkpoint(stage, *outcome))
    return operation


def test_installed_installer_with_the_offline_step_runs_the_update(h_host, capsys):
    bundle = _bundle()
    operation_id = offline_bundles._update_through_installer(
        _args(), h_host.config, None, bundle, h_host.info,
    )
    operation = h_host.store.get(operation_id)
    assert (operation.request.bundle_id, operation.request.release) == (bundle.id, _PIN)
    assert operation.stage is OperationStage.PREPARED
    assert h_host.events == [
        "configuration",
        ("verify", frozenset({_TARGET_INSTALLER})),
        ("import", {"verified": 1}),
        ("local", _TARGET_INSTALLER),
        ("select", _COMMITTED["installation_manager"]),
        ("publish", bundle.id),
        ("launch", str(operation_id)),
    ]
    assert read_selected_manifest(h_host.data, _PIN) == _SIGNED
    assert "Stage: prepared" in capsys.readouterr().err


@pytest.mark.parametrize("info", [
    json.dumps(_INFO),  # The answer of a 1.24.1 installer.
    json.dumps({**_INFO, "offline_steps": [2]}),
])
def test_installed_installer_without_the_offline_step_keeps_the_in_process_path(
    h_host, monkeypatch, info,
):
    def answer(image):
        assert image == _COMMITTED["installation_manager"]
        return info + "\n"

    monkeypatch.setattr(installer_step, "_installer_info", answer)
    assert offline_bundles._offline_step(h_host.config) is None

    operation_id = uuid4()
    prepared = []
    monkeypatch.setattr(offline_bundles, "safe_path", Path)
    monkeypatch.setattr(offline_bundles, "load_host", lambda _: h_host.config)
    monkeypatch.setattr(offline_bundles, "local_trust", lambda *_: "trust")
    monkeypatch.setattr(
        offline_bundles, "_prepare", lambda *args: prepared.append(args) or operation_id,
    )
    monkeypatch.setattr(
        offline_bundles, "_update_through_installer",
        lambda *_: pytest.fail("No installer step without the capability"),
    )
    (h_host.data / CONTROL / "host.json").write_text("{}")
    args = _args(dir=str(h_host.data), bundle=None, operation_id=operation_id)
    assert offline_bundles.run(args) == {"operation_id": str(operation_id)}
    assert len(prepared) == 1


def _refuse(error):
    def answer(_image):
        raise error
    return answer


@pytest.mark.parametrize("answer", [
    _refuse(subprocess.CalledProcessError(125, "docker")),
    _refuse(subprocess.TimeoutExpired("docker", 60)),
    _refuse(OSError("No Docker")),
    lambda _image: "unreadable\n",
])
def test_installer_that_cannot_be_asked_refuses_the_update_and_admits_nothing(
    h_host, monkeypatch, answer,
):
    monkeypatch.setattr(installer_step, "_installer_info", answer)
    monkeypatch.setattr(offline_bundles, "safe_path", Path)
    monkeypatch.setattr(offline_bundles, "load_host", lambda _: h_host.config)
    monkeypatch.setattr(offline_bundles, "local_trust", lambda *_: "trust")
    bundle = _bundle()
    bundle.index.update(distribution="debian", distribution_version="12", kind="update")
    monkeypatch.setattr(offline_bundles, "extract_bundle", lambda *_: bundle)
    monkeypatch.setattr(offline_bundles, "host_distribution", lambda _: ("debian", "12"))
    monkeypatch.setattr(offline_bundles, "_prepare", lambda *_: pytest.fail("No in-process path"))
    monkeypatch.setattr(
        offline_bundles, "_update_through_installer", lambda *_: pytest.fail("No admission"),
    )
    (h_host.data / CONTROL / "host.json").write_text("{}")
    args = _args(dir=str(h_host.data), bundle="archive.tar", version=None)
    with pytest.raises(offline_bundles.OfflineUpdateError, match="run the command again"):
        offline_bundles.run(args)
    assert h_host.store.active() is None
    assert h_host.events == []


def test_installer_before_installer_info_is_not_run(h_host, monkeypatch):
    # 1.24.0 would start its web manager when asked for installer-info.
    current = json.loads((h_host.data / CONTROL / "current-release.json").read_bytes())
    atomic_write(
        h_host.data / CONTROL / "current-release.json",
        canonical_json({**current, "version": "1.24.0"}),
    )
    monkeypatch.setattr(installer_step, "_installer_info", lambda _: pytest.fail("Not run"))
    assert offline_bundles._offline_step(h_host.config) is None


def test_installed_installer_with_the_offline_step_takes_a_continued_update(h_host, monkeypatch):
    monkeypatch.setattr(
        installer_step, "_installer_info", lambda _: json.dumps({**_INFO, "offline_steps": [1]}),
    )
    assert offline_bundles._offline_step(h_host.config) == h_host.info

    operation_id = uuid4()
    continued = []
    monkeypatch.setattr(offline_bundles, "safe_path", Path)
    monkeypatch.setattr(offline_bundles, "load_host", lambda _: h_host.config)
    monkeypatch.setattr(offline_bundles, "local_trust", lambda *_: "trust")
    monkeypatch.setattr(offline_bundles, "_prepare", lambda *_: pytest.fail("No in-process path"))
    monkeypatch.setattr(
        offline_bundles, "_update_through_installer",
        lambda *args: continued.append(args[3:]) or operation_id,
    )
    (h_host.data / CONTROL / "host.json").write_text("{}")
    args = _args(dir=str(h_host.data), bundle=None, operation_id=operation_id)
    assert offline_bundles.run(args) == {"operation_id": str(operation_id)}
    assert continued == [(None, h_host.info)]


def test_leftover_switch_is_settled_and_the_update_refused_before_admission(h_host, monkeypatch):
    _switch(h_host.data, h_host.instance, SwitchState.SWITCHING, SwitchState.SWITCHED)
    monkeypatch.setattr(
        offline_bundles, "launch", lambda _config, op: h_host.events.append(("settle", op)),
    )
    with pytest.raises(offline_bundles.OfflineUpdateError, match="retry shortly"):
        offline_bundles._update_through_installer(
            _args(), h_host.config, None, _bundle(), h_host.info,
        )
    (event,) = h_host.events
    assert event[0] == "settle"
    assert h_host.store.active() is None


def test_installed_installer_older_than_the_release_requires_is_refused_before_admission(h_host):
    with pytest.raises(InstallerTooOld) as error:
        offline_bundles._update_through_installer(
            _args(), h_host.config, None, _bundle(minimum="1.26.0"), h_host.info,
        )
    assert error.value.install_first == "1.26.0"
    assert h_host.events == []
    assert h_host.store.active() is None


def test_rerun_after_preparation_only_names_the_operation(h_host):
    operation = _admitted(h_host, *(
        (stage, ()) for stage in (OperationStage.INSTALLER, OperationStage.PREPARING)
    ), (OperationStage.PREPARED, (CheckpointOutcome.VERIFIED,)))
    args = _args(operation_id=operation.id)
    assert offline_bundles._update_through_installer(
        args, h_host.config, None, None, h_host.info,
    ) == operation.id
    assert h_host.events == []


def test_rerun_at_the_installer_stage_reloads_the_installer_and_waits(h_host, monkeypatch):
    operation = _admitted(h_host, (
        OperationStage.INSTALLER, (CheckpointOutcome.BLOCKED, FailureReason.INVALID_PACKAGE),
    ))
    published = _bundle()
    monkeypatch.setattr(offline_bundles, "read_bundle", lambda _store, bundle_id, _trust: published)

    def launch(_config, operation_id):
        h_host.events.append(("launch", operation_id))
        with h_host.store.claim(operation.id) as owner:
            owner.checkpoint(Checkpoint(OperationStage.PREPARING))
            owner.checkpoint(Checkpoint(OperationStage.PREPARED, CheckpointOutcome.VERIFIED))

    monkeypatch.setattr(offline_bundles, "launch", launch)
    args = _args(operation_id=operation.id)
    assert offline_bundles._update_through_installer(
        args, h_host.config, None, None, h_host.info,
    ) == operation.id
    assert h_host.events == [
        ("verify", frozenset({_TARGET_INSTALLER})),
        ("import", {"verified": 1}),
        ("local", _TARGET_INSTALLER),
        ("launch", str(operation.id)),
    ]
    assert read_selected_manifest(h_host.data, _PIN) == _SIGNED


def test_wait_reports_an_operation_at_rest_with_its_stage_and_reason(h_host):
    operation = _admitted(h_host, (
        OperationStage.INSTALLER, (CheckpointOutcome.BLOCKED, FailureReason.INVALID_PACKAGE),
    ))
    with pytest.raises(offline_bundles.OfflineUpdateError) as error:
        offline_bundles._wait(h_host.config, operation.id)
    assert str(error.value) == f"installer: invalid_package. Operation ID {operation.id}"
    assert h_host.clock["now"] == offline_bundles.REST_SECONDS


def test_wait_reports_an_ended_operation_at_once(h_host):
    operation = _admitted(h_host, (OperationStage.CANCELLED, (CheckpointOutcome.VERIFIED,)))
    with pytest.raises(offline_bundles.OfflineUpdateError, match=r"^cancelled\. Operation ID"):
        offline_bundles._wait(h_host.config, operation.id)
    assert h_host.clock["now"] == 0


def test_wait_names_an_unreadable_stage_unknown(h_host, monkeypatch):
    operation = _admitted(h_host)

    def unreadable(_config, _operation_id):
        raise installer_step.InstallerSwitchError("This installer cannot read the journal")

    monkeypatch.setattr(installer_step, "_journal_stage", unreadable)
    with pytest.raises(offline_bundles.OfflineUpdateError) as error:
        offline_bundles._wait(h_host.config, operation.id)
    assert str(error.value) == f"unknown. Operation ID {operation.id}"


def test_wait_tolerates_the_hand_over_gap_and_a_replaced_journal(h_host, monkeypatch, capsys):
    operation = _admitted(h_host, (OperationStage.INSTALLER, ()))
    original = installer_step._journal_stage
    polls = []

    def stage(config, operation_id):
        polls.append(h_host.clock["now"])
        if len(polls) == 3:
            raise installer_step.InstallerSwitchError("The journal is being replaced")
        return original(config, operation_id)

    def busy(_config):
        now = h_host.clock["now"]
        if now == 200:
            # The target's executor starts and prepares.
            with h_host.store.claim(operation.id) as owner:
                owner.checkpoint(Checkpoint(OperationStage.PREPARING))
                owner.checkpoint(Checkpoint(OperationStage.PREPARED, CheckpointOutcome.VERIFIED))
        # The old executor runs, then nothing runs for 110 seconds, then the new one runs.
        return now < 10 or now >= 120

    monkeypatch.setattr(installer_step, "_journal_stage", stage)
    monkeypatch.setattr(offline_bundles, "_busy", busy)
    offline_bundles._wait(h_host.config, operation.id)
    assert capsys.readouterr().err.splitlines() == ["Stage: installer", "Stage: prepared"]
    assert polls[-1] == 202


def test_offline_installer_refuses_legacy_schedule_target_before_handoff(h_host):
    bundle = _bundle()
    bundle.release.database_schema.target_revision = "0078"
    with pytest.raises(StagingError, match="0079"):
        offline_bundles._update_through_installer(
            _args(), h_host.config, None, bundle, h_host.info,
        )
    assert h_host.events == ["configuration"]
    assert h_host.store.active() is None
