from types import SimpleNamespace
from uuid import uuid4

import pytest

from services.installation_manager.application import offline_bundles
from services.installation_manager.domain.operation_state import ReleasePin
from services.installation_manager.domain.release_manifest import (
    StagingError,
    canonical_json,
    digest_of,
)
from services.installation_manager.host_bootstrap import CONTROL, atomic_write
from services.installation_manager.infrastructure.installer_snapshot import (
    SwitchInstaller,
    SwitchOutcome,
    SwitchRecord,
    SwitchState,
    write_record,
)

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
