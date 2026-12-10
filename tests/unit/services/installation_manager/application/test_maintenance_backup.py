from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from services.installation_manager.application import (
    application_apply,
    installer_step,
    maintenance_backup as backup,
)
from services.installation_manager.domain.operation_state import (
    ArtifactKind,
    Checkpoint,
    CheckpointOutcome,
    InstanceIdentity,
    Observation,
    OperationKind,
    OperationRequest,
    OperationStage,
    ReleasePin,
)
from services.installation_manager.domain.release_manifest import canonical_json
from services.installation_manager.host_bootstrap import CONTROL
from services.installation_manager.infrastructure.installer_snapshot import (
    SwitchInstaller,
    SwitchOutcome,
    SwitchRecord,
    SwitchState,
    read_record,
    write_record,
)
from services.installation_manager.infrastructure.maintenance_database import (
    frozen_sql,
    open_for_defer_sql,
    reopen_sql,
)
from services.installation_manager.infrastructure.operation_store import OperationStore
from services.installation_manager.infrastructure.staging_artifacts import (
    artifact_directory,
    write_artifact,
)

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux file modes and locks"
)

SOURCE_DIGEST = "sha256:" + "5" * 64
COMMITTED = "registry.example.com/dvt/installation-manager@sha256:" + "a" * 64
TARGET = "registry.example.com/dvt/installation-manager@sha256:" + "b" * 64
GATEWAY = "registry.example.com/dvt/gateway@sha256:" + "c" * 64
# After a committed switch the plan observes the target installer as the source manager.
OBSERVED = {"gateway": GATEWAY, "installation_manager": TARGET}


class Host:
    """The maintenance host of a frozen-ready source project."""

    def __init__(self, config, operation_id, source_images):
        self.data = Path(config["data"])
        self.pgdata = self.data / "pgdata"
        self.source_images = source_images
        self.answers = {
            open_for_defer_sql(operation_id): "safe",
            reopen_sql(operation_id): "open",
            frozen_sql(operation_id): "frozen",
        }

    def validate(self, _containers, _revision):
        return "pg"

    def sql(self, _pg, statement):
        return self.answers[statement]

    def stop_writers(self, _containers):
        pass

    def assert_frozen(self, _containers, _revision):
        return "pg"


@pytest.fixture
def window(tmp_path, monkeypatch):
    data = tmp_path / "dvt"
    data.mkdir(mode=0o700)
    (data / CONTROL).mkdir(mode=0o700)
    (data / "pgdata").mkdir()
    (tmp_path / "backup").mkdir()
    instance = uuid4()
    store = OperationStore.for_host(data)
    store.establish_identity(
        InstanceIdentity(instance, str(data), "dvt", "127.0.0.1", 8888, "https://dvt.test")
    )
    pin = ReleasePin("dvt-1.26.0", "sha256:" + "b" * 64)
    operation = store.admit(
        OperationRequest(OperationKind.UPDATE, pin, config_id=uuid4()), idempotency_key="update",
    )
    with store.claim(operation.id) as owner:
        owner.checkpoint(Checkpoint(OperationStage.PREPARING))
        owner.checkpoint(Checkpoint(
            OperationStage.PREPARED, CheckpointOutcome.VERIFIED,
            observation=Observation(
                source_digest=SOURCE_DIGEST, source_revision="0070", staging_id=operation.id,
            ),
        ))
        owner.checkpoint(Checkpoint(OperationStage.MAINTENANCE))
    staging = artifact_directory(store, ArtifactKind.STAGING, operation.id)
    write_artifact(staging / "plan.json", canonical_json({
        "format_version": 1, "manifest_digest": pin.manifest_digest,
        "config_id": str(operation.request.config_id), "applied_manifest_digest": SOURCE_DIGEST,
        "transition": {"migration": "0071"}, "observed_revision": "0070",
        "observed_images": OBSERVED, "profiles": [],
    }))
    saved = {
        "operation_id": str(operation.id), "instance_id": str(instance),
        "source_revision": "0070", "source_digest": SOURCE_DIGEST, "source_images": OBSERVED,
        "compose_project": "dvt", "profiles": [], "containers": [],
        "layout": {"postgres_data": "pgdata", "separate_filesystem": False, "excluded_paths": []},
        "backup_id": str(operation.id),
    }
    write_artifact(staging / "maintenance.json", canonical_json(saved))
    config = {
        "instance": str(instance), "data": str(data), "project": "dvt",
        "backup": str(tmp_path / "backup"), "temporary": str(tmp_path),
    }
    copies = []
    monkeypatch.setattr(backup, "ComposeMaintenanceHost", Host)
    monkeypatch.setattr(backup, "safe_path", Path)
    monkeypatch.setattr(backup, "create_copy", lambda _b, _o, metadata, *_a, **_k: copies.append(
        metadata,
    ))
    record = SwitchRecord(
        instance, operation.id, pin, SwitchInstaller(COMMITTED, "1.25.0", 1),
        SwitchInstaller(TARGET, "1.26.0", 1), SwitchState.SWITCHING,
    )
    return SimpleNamespace(
        data=data, store=store, operation=operation, config=config, staging=staging,
        saved=saved, copies=copies, record=record,
    )


def _switched(window) -> None:
    write_record(window.data, window.record)
    write_record(window.data, replace(window.record, state=SwitchState.SWITCHED))


@pytest.mark.parametrize("switched", [False, True])
def test_deferral_ends_the_update_or_leaves_it_to_the_installer_return(
    window, monkeypatch, switched,
):
    if switched:
        _switched(window)
        monkeypatch.setattr(installer_step, "installer_version", lambda: "1.26.0")

    backup.MaintenanceBackup(window.store, window.config).execute(window.operation.id, defer=True)

    current = window.store.get(window.operation.id)
    assert (window.staging / "maintenance-defer.json").is_file()
    if switched:
        # The caller's settle returns to the previous installer, which records the end.
        assert current.stage is OperationStage.MAINTENANCE
        record = read_record(window.data)
        assert (record.state, record.outcome) == (
            SwitchState.RETURNING, SwitchOutcome("cancelled", None),
        )
    else:
        assert current.stage is OperationStage.CANCELLED
        assert read_record(window.data) is None


@pytest.mark.parametrize("switched", [False, True])
def test_backup_copy_names_the_committed_installer_and_the_apply_verifies_the_same(
    window, monkeypatch, switched,
):
    with window.store.claim(window.operation.id) as owner:
        owner.checkpoint(Checkpoint(OperationStage.BACKUP))
    if switched:
        _switched(window)

    backup.MaintenanceBackup(window.store, window.config).execute(window.operation.id)

    committed = {**OBSERVED, "installation_manager": COMMITTED} if switched else OBSERVED
    assert window.copies == [{"format_version": 1, **window.saved, "source_images": committed}]
    # The in-flight window keeps the running installer.
    saved = json.loads((window.staging / "maintenance.json").read_bytes())
    assert saved["source_images"] == OBSERVED
    assert window.store.get(window.operation.id).observation.backup_id == window.operation.id

    verified = []
    monkeypatch.setattr(application_apply, "safe_path", Path)
    monkeypatch.setattr(
        application_apply, "verify_copy",
        lambda _path, metadata, *_: verified.append(metadata),
    )
    apply = application_apply.ApplicationApply(window.store, window.config, lambda *_: None)
    apply._check_copy(window.store.get(window.operation.id), saved, "pg")
    assert verified == window.copies
