from uuid import uuid4

import pytest

from services.installation_manager.application.recovery import (
    Action,
    MigrationState,
    actions,
    cancel_preparation,
    classify_migration,
)
from services.installation_manager.domain.operation_state import (
    Checkpoint,
    CheckpointOutcome,
    FailureReason,
    InstanceIdentity,
    OperationKind,
    OperationRequest,
    OperationStage,
    ReleasePin,
)
from services.installation_manager.infrastructure.operation_store import OperationStore


@pytest.mark.parametrize(
    ("phase", "revision", "running", "locked", "expected"),
    [
        (None, "0069", False, False, MigrationState.NOT_STARTED),
        (None, "0070", True, False, MigrationState.IN_PROGRESS),
        (None, "0070", False, True, MigrationState.IN_PROGRESS),
        (None, "0070", False, False, MigrationState.UNKNOWN),
        ("unrecognized", "0070", False, False, MigrationState.UNKNOWN),
        ("core", "0070", False, False, MigrationState.CORE_COMMITTED),
        ("done", "0069", False, False, MigrationState.UNKNOWN),
        ("done", "0070", False, False, MigrationState.TARGET_CONFIRMED),
        ("resumed", "0070", False, False, MigrationState.RESUMED),
    ],
)
def test_restart_classification_requires_observed_revision_and_receipt(
    phase, revision, running, locked, expected,
):
    assert classify_migration(
        phase=phase, revision=revision, source="0069", target="0070", running=running, locked=locked
    ) is expected


@pytest.fixture
def store(tmp_path):
    store = OperationStore.for_host(tmp_path)
    store.establish_identity(
        InstanceIdentity(uuid4(), "/var/lib/dvt", "dvt", "127.0.0.1", 8888, "https://dvt.test")
    )
    return store


def _at_installer_step(store):
    operation = store.admit(
        OperationRequest(OperationKind.UPDATE, ReleasePin("dvt-1.26.0", "sha256:" + "a" * 64)),
        idempotency_key="installer-step",
    )
    with store.claim(operation.id) as owner:
        owner.checkpoint(Checkpoint(OperationStage.INSTALLER))
        return owner.checkpoint(Checkpoint(
            OperationStage.INSTALLER, CheckpointOutcome.BLOCKED, FailureReason.MANAGER_UNAVAILABLE,
        ))


def test_installer_step_offers_the_same_actions_as_an_unprepared_update(store):
    operation = _at_installer_step(store)
    for failure in (None, FailureReason.MANAGER_UNAVAILABLE):
        assert actions(operation, failure) == [Action.CANCEL_PREPARATION]


def test_cancel_at_installer_step_ends_the_update_as_verified(store, tmp_path):
    operation = _at_installer_step(store)
    cancel_preparation({"data": str(tmp_path)}, store, operation.id)
    cancelled = store.get(operation.id)
    assert cancelled.stage is OperationStage.CANCELLED and cancelled.finished_at is not None
    assert store.events(operation.id)[-1].checkpoint.outcome is CheckpointOutcome.VERIFIED
    assert store.events(operation.id)[-1].previous_stage is OperationStage.INSTALLER
    assert store.active() is None
