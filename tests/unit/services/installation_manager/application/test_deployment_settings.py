from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from core.settings_contract import DeploymentConfig, SettingsChange

from services.installation_manager.application import deployment_settings
from services.installation_manager.application.deployment_settings import (
    Conflict,
    DeploymentSettings,
)
from services.installation_manager.candidate_main import _identity
from services.installation_manager.domain.operation_state import (
    OperationConflict,
    OperationKind,
    OperationRequest,
    ReleasePin,
)
from services.installation_manager.infrastructure.operation_store import OperationStore


class Host:
    def __init__(self, path):
        self.data = path
        self.confirmed = DeploymentConfig.model_validate(
            {
                "network": {
                    "bindings": [{"address": "0.0.0.0", "port": 80}],
                    "public_urls": ["http://old"],
                },
                "workers": {"count": 2},
            }
        )
        self.actual = self.confirmed
        self.idle = False
        self.effects = []
        self.fail = False
        self.ready_now = True

    def inspect(self):
        return "revision", self.confirmed, self.actual

    def verify_capacity(self, *_args):
        pass

    def stage(self, *_args):
        return {}

    def drained(self, operation_id, *, rollback):
        return self.idle

    def switch(self, change, *, rollback=False):
        self.effects.append("restore" if rollback else "switch")
        if self.fail:
            raise RuntimeError("sensitive content")
        group = change.operation.group
        target = change.operation.before if rollback else change.operation.after
        self.actual = self.actual.model_copy(update={group: getattr(target, group)})

    def ready(self, group, expected):
        return self.ready_now and self.actual == expected

    def reopen(self, operation_id):
        self.effects.append("reopen")

    def commit(self, change):
        self.effects.append("commit")
        self.confirmed = change.operation.after


@pytest.fixture
def manager(tmp_path, monkeypatch):
    host = Host(tmp_path)
    monkeypatch.setattr(deployment_settings, "DeploymentRuntime", lambda *_: host)
    monkeypatch.setattr(deployment_settings, "validate_network", lambda *_: [])
    monkeypatch.setattr(deployment_settings, "interfaces", lambda *_: [])
    config = {
        "data": str(tmp_path),
        "address": "127.0.0.1",
        "project": "dvt",
        "port": 8888,
        "instance": str(uuid4()),
        "public_url": "http://old",
    }
    store = OperationStore.for_host(tmp_path)
    store.establish_identity(_identity(config))
    return DeploymentSettings(config, store)


def workers(count):
    return SettingsChange.model_validate({"revision": "revision", "workers": {"count": count}})


def network():
    return SettingsChange.model_validate(
        {
            "revision": "revision",
            "network": {
                "bindings": [{"address": "127.0.0.1", "port": 81}],
                "public_urls": ["https://new", "http://old"],
            },
        }
    )


def finish(manager, steps=8):
    for _ in range(steps):
        manager.advance()
    assert not manager.pending()
    return manager.state().history[0]


def test_idempotent_concurrent_apply_excludes_update_and_replays_result(manager):
    key = uuid4()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(lambda _: manager.apply(workers(4), key, "admin"), range(2))
    assert first == second
    with pytest.raises(Conflict):
        manager.apply(workers(1), key, "admin")
    with pytest.raises(OperationConflict):
        manager.store.admit(
            OperationRequest(OperationKind.UPDATE, ReleasePin("release", "sha256:" + "a" * 64)),
            idempotency_key="update",
        )
    assert finish(manager).stage == "succeeded"
    assert manager.host.effects == ["switch", "commit"]
    assert manager.apply(workers(4), key, "admin").stage == "succeeded"


def test_reduction_waits_across_restart_and_cancels_without_recreation(manager):
    op = manager.apply(workers(1), uuid4(), "admin")
    for _ in range(3):
        manager.advance()
    restarted = DeploymentSettings(manager.config, OperationStore.for_host(manager.host.data))
    assert restarted.state().active.stage == "waiting"
    restarted.action(op.id, "cancel", None)
    assert finish(restarted).stage == "cancelled"
    assert restarted.host.effects == ["reopen"]


def test_failed_scale_up_drains_before_rollback_and_never_leaks_errors(manager):
    manager.apply(workers(4), uuid4(), "admin")
    manager.host.fail = True
    manager.advance()
    manager.advance()
    assert manager.host.effects == ["switch"]
    manager.host.fail = False
    manager.host.idle = True
    result = finish(manager)
    assert result.stage == "rolled_back" and "sensitive" not in result.detail
    assert manager.host.effects == ["switch", "restore", "reopen"]


def test_worker_replacement_verifies_before_commit_and_resume(manager):
    data = workers(4)
    data.workers.memory_mib = 512
    assert manager.apply(data, uuid4(), "admin").stage == "waiting"
    manager.host.idle = True
    manager.host.ready_now = False
    for _ in range(4):
        manager.advance()
    assert manager.host.effects == ["switch"]
    manager.host.ready_now = True
    assert finish(manager).stage == "succeeded"
    assert manager.host.effects == ["switch", "commit", "reopen"]


def test_startup_and_confirmation_have_independent_deadlines_and_require_new_origin(manager):
    op = manager.apply(network(), uuid4(), "admin")
    assert op.deadline is not None
    manager.advance()
    manager.advance()
    pending = manager.state().active
    assert pending.stage == "confirming"
    assert 118 < (pending.deadline - datetime.now(UTC)).total_seconds() <= 120
    assert manager.store.identity().public_url == "http://old"
    with pytest.raises(Conflict):
        manager.action(op.id, "confirm", "http://old")
    assert manager.action(op.id, "confirm", "https://new").stage == "succeeded"
    assert manager.store.identity().public_url == "https://new"


@pytest.mark.parametrize("startup", [True, False])
def test_restart_after_deadline_rolls_back_without_a_browser(manager, startup):
    manager.apply(network(), uuid4(), "admin")
    manager.advance()
    if not startup:
        manager.advance()
    change = manager.pending()
    change.operation.deadline = datetime.now(UTC) - timedelta(seconds=1)
    manager.store.checkpoint_deployment(change.operation.id, change.model_dump_json())
    restarted = DeploymentSettings(manager.config, OperationStore.for_host(manager.host.data))
    assert finish(restarted).stage == "rolled_back"
    assert restarted.store.identity().public_url == "http://old"
    assert restarted.host.effects == ["switch", "restore"]


def test_failed_recovery_stays_visible_and_can_be_retried(manager):
    op = manager.apply(network(), uuid4(), "admin")
    manager.host.fail = True
    for _ in range(4):
        manager.advance()
    assert manager.state().active.stage == "recovery_required"
    manager.host.fail = False
    manager.action(op.id, "rollback", None)
    assert finish(manager).stage == "rolled_back"


def test_drift_needs_review_and_stale_requests_never_stage(manager):
    manager.host.actual = manager.host.confirmed.model_copy(update={"workers": workers(4).workers})
    request = workers(2)
    with pytest.raises(Conflict, match="reconcile"):
        manager.preview(request)
    request.reconcile = True
    assert manager.preview(request).wait_for_tasks
    request.revision = "old"
    with pytest.raises(Conflict, match="revision"):
        manager.apply(request, uuid4(), "admin")
    assert not manager.pending()


@pytest.mark.parametrize("group", ["network", "workers"])
@pytest.mark.parametrize("rollback", [False, True])
def test_two_drifted_groups_are_reconciled_independently_after_restart(manager, group, rollback):
    original = manager.host.confirmed
    actual = DeploymentConfig(network=network().network, workers=workers(4).workers)
    manager.host.actual = actual
    manager.host.idle = True
    request = SettingsChange.model_validate(
        {
            "revision": "revision",
            group: getattr(original, group).model_dump(),
        }
    )
    with pytest.raises(Conflict, match="reconcile"):
        manager.preview(request)
    request.reconcile = True
    preview = manager.preview(request)
    other = "workers" if group == "network" else "network"
    assert any(other in warning for warning in preview.warnings)
    op = manager.apply(request, uuid4(), "admin")
    restarted = DeploymentSettings(manager.config, OperationStore.for_host(manager.host.data))
    if rollback and group == "workers":
        manager.host.fail = True
        restarted.advance()
        restarted.advance()
        manager.host.fail = False
    if group == "network":
        restarted.advance()
        restarted.advance()
        restarted.action(op.id, "rollback" if rollback else "confirm", "http://old")
    result = finish(restarted)
    assert result.stage == ("rolled_back" if rollback else "succeeded")
    state = restarted.state()
    assert getattr(state.observed, other) == getattr(actual, other)
    assert getattr(state.observed, group) == getattr(original, group)
    assert state.config == original


def test_adopting_changed_gateway_origins_includes_gateway_in_rollback(manager):
    original = manager.host.confirmed
    request = network()
    manager.host.actual = original.model_copy(update={"network": request.network})
    request.reconcile = True
    op = manager.apply(request, uuid4(), "admin")
    assert "gateway" in manager.pending().services
    manager.advance()
    manager.advance()
    manager.action(op.id, "rollback", None)
    assert finish(manager).stage == "rolled_back"
    assert manager.host.actual == original
