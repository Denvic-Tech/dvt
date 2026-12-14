"""Journal one service change at a time, independent of the requesting browser."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from threading import Lock
from time import monotonic
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel

from core.settings_contract import (
    DeploymentConfig,
    DeploymentState,
    SettingsChange,
    SettingsOperation,
    SettingsPreview,
)

from ..domain.release_manifest import digest_of
from ..host_bootstrap import manager_origin
from ..infrastructure.deployment_host import (
    WORKER,
    DeploymentError,
    equivalent,
    interfaces,
    validate_network,
)
from ..infrastructure.installer_snapshot import read_record
from .deployment_runtime import DeploymentRuntime

STARTUP = timedelta(seconds=180)
CONFIRM = timedelta(seconds=120)


class Conflict(DeploymentError):
    pass


class Change(BaseModel):
    operation: SettingsOperation
    intent: str
    services: list[str]
    files: dict[str, str]
    drain: bool
    observed_before: DeploymentConfig | None = None
    phase: Literal[
        "drain",
        "switch",
        "verify",
        "confirm",
        "commit",
        "cancel",
        "rollback",
        "restore",
        "check_restore",
        "reopen",
    ]
    outcome: Literal["succeeded", "cancelled", "rolled_back", "failed"] | None = None

    def expected(self, *, rollback: bool = False) -> DeploymentConfig:
        """Verify the selected group against intent and the untouched group against reality."""
        op = self.operation
        target = op.before if rollback else op.after
        if self.observed_before is None:
            return target
        other = "network" if op.group == "workers" else "workers"
        return target.model_copy(update={other: getattr(self.observed_before, other)})


class DeploymentSettings:
    def __init__(self, config, store):
        self.config = config
        self.store = store
        self.host = DeploymentRuntime(config, store)
        self._admission = Lock()
        self._detected = []
        self._refresh_at = 0.0

    def pending(self) -> Change | None:
        raw = self.store.deployment_pending()
        return Change.model_validate_json(raw) if raw else None

    def _unavailable(self) -> str | None:
        if self.store.active() or read_record(self.host.data):
            return "Finish the active installation, update or restore before changing services"
        return None

    def state(self) -> DeploymentState:
        active = self.pending()
        if active:
            # The proxy or Gateway may be intentionally absent. Independent recovery must
            # not depend on the availability of Docker, the database, or either service.
            revision, confirmed, actual, detected = (
                str(active.operation.id),
                active.operation.before,
                None,
                [],
            )
        else:
            revision, confirmed, actual = self.host.inspect()
            if monotonic() >= self._refresh_at:
                self._detected = interfaces(self.config)
                self._refresh_at = monotonic() + 60
            detected = self._detected
        return DeploymentState(
            revision=revision,
            config=confirmed,
            observed=actual,
            interfaces=detected,
            manager_url=manager_origin(self.config),
            active=active.operation if active else None,
            history=[
                Change.model_validate_json(row).operation for row in self.store.deployment_history()
            ],
            blocked_reason=self._unavailable() if not active else None,
        )

    def preview(self, request: SettingsChange) -> SettingsPreview:
        if self.pending():
            raise Conflict("A service change is already active")
        if reason := self._unavailable():
            raise Conflict(reason)
        revision, before, actual = self.host.inspect()
        if revision != request.revision:
            raise Conflict("The installed revision changed. Reload and review the current values.")
        if not equivalent(before, actual) and not request.reconcile:
            raise Conflict("Review the running values and explicitly reconcile the local changes")
        after = DeploymentConfig(
            workers=request.workers or before.workers,
            network=request.network or before.network,
        )
        other = "workers" if request.network else "network"
        selected_actual = actual.model_copy(update={other: getattr(before, other)})
        if equivalent(before, after) and equivalent(before, selected_actual):
            raise DeploymentError("No service settings changed")

        # Send stable codes for localized warnings. The client renders drain and
        # browser confirmation instructions once, based on the selected group.
        warnings = []
        if not equivalent(selected_actual, actual):
            warnings.append(f"{other}_drift")
        drain = False
        if request.network:
            validate_network(
                self.config, after.network, actual.network.bindings, actual.network.public_urls[0]
            )
            if any(ip_address(row.address).is_unspecified for row in after.network.bindings):
                warnings.append("wildcard_binding")
            elif all(ip_address(row.address).is_loopback for row in after.network.bindings):
                warnings.append("loopback_only")
            elif any(row not in actual.network.bindings for row in after.network.bindings):
                warnings.append("new_binding")
            services = ["proxy"]
            if after.network.public_urls != actual.network.public_urls or (
                before.network.public_urls != actual.network.public_urls
            ):
                services.append("gateway")
        else:
            self.host.verify_capacity(after.workers)
            services = [WORKER]
            drain = (
                after.workers.count < actual.workers.count
                or after.workers.cpu_limit != actual.workers.cpu_limit
                or after.workers.memory_mib != actual.workers.memory_mib
            )
            if after.workers.count == 1:
                warnings.append("single_worker")
        return SettingsPreview(
            before=before, after=after, services=services, wait_for_tasks=drain, warnings=warnings
        )

    def apply(self, request: SettingsChange, key: UUID, actor: str) -> SettingsOperation:
        intent = digest_of(request.model_dump_json().encode())

        def replay():
            if raw := self.store.deployment_replay(key):
                change = Change.model_validate_json(raw)
                if change.intent != intent or change.operation.actor != actor:
                    raise Conflict("That operation key already belongs to a different request")
                return change.operation
            return None

        with self._admission:
            if existing := replay():
                return existing
            return self._admit(request, actor, key, intent)

    def _admit(self, request: SettingsChange, actor: str, key: UUID, intent: str):
        with self.store.deployment_lock():
            preview = self.preview(request)
            now = datetime.now(UTC)
            op = SettingsOperation(
                id=uuid4(),
                group="network" if request.network else "workers",
                stage="waiting" if preview.wait_for_tasks else "applying",
                actor=actor,
                created_at=now,
                before=preview.before,
                after=preview.after,
                deadline=None if preview.wait_for_tasks else now + STARTUP,
            )
            files = self.host.stage(op, preview)
            revision, _, actual = self.host.inspect()
            if revision != request.revision:
                raise Conflict("The installation changed during review. Reload before applying.")
            change = Change(
                operation=op,
                intent=intent,
                services=preview.services,
                drain=preview.wait_for_tasks,
                observed_before=actual,
                files=files,
                phase="drain" if preview.wait_for_tasks else "switch",
            )
            self.store.admit_deployment(op.id, key, change.model_dump_json())
            return op

    def _save(self, change: Change, *, finished=False):
        op = change.operation
        self.store.checkpoint_deployment(
            op.id,
            change.model_dump_json(),
            finished=finished,
            public_url=op.after.network.public_urls[0]
            if op.group == "network" and op.stage == "succeeded"
            else None,
        )
        return op

    def _rollback(self, change: Change, reason: str):
        op = change.operation
        op.stage, op.detail, op.deadline = "applying", reason, None
        change.phase = "rollback"
        return self._save(change)

    def action(self, operation_id: UUID, action: str, origin: str | None) -> SettingsOperation:
        with self.store.deployment_lock():
            change = self.pending()
            if not change or change.operation.id != operation_id:
                raise Conflict("This settings operation is no longer active")
            op = change.operation
            if action == "confirm" and change.phase == "confirm":
                if origin != op.after.network.public_urls[0]:
                    raise Conflict("Confirm from the new primary address")
                if op.deadline <= datetime.now(UTC):
                    return self._rollback(change, "The browser confirmation expired.")
                if not self.host.ready(op.group, change.expected()):
                    raise Conflict("The proposed network configuration is no longer healthy")
                if op.deadline <= datetime.now(UTC):
                    return self._rollback(change, "The browser confirmation expired.")
                change.phase = "commit"
                op.stage, op.deadline = "applying", None
                self._save(change)
                return self._commit(change)
            if action == "cancel" and change.phase == "drain":
                change.phase, change.outcome = "cancel", "cancelled"
                op.stage = "applying"
                return self._save(change)
            if action == "rollback" and (
                change.phase == "confirm"
                or (
                    op.stage == "recovery_required"
                    and change.phase in {"restore", "check_restore", "rollback"}
                )
            ):
                return self._rollback(change, "Manual rollback requested.")
            raise Conflict("This action is unavailable at the current stage")

    def _finish(self, change: Change):
        op = change.operation
        if op.group == "workers" and (change.drain or change.outcome != "succeeded"):
            self.host.reopen(op.id)
        op.stage, op.deadline = change.outcome, None
        if change.outcome == "succeeded":
            op.detail = None
        return self._save(change, finished=True)

    def _commit(self, change: Change):
        self.host.commit(change)
        change.outcome, change.phase = "succeeded", "reopen"
        self._save(change)
        return self._finish(change)

    def advance(self):
        """One bounded step. Restarting the manager re-enters the last durable phase."""
        if not self.store.deployment_pending():
            return
        with self.store.deployment_lock():
            change = self.pending()
            if not change:
                return
            op = change.operation
            if op.stage == "recovery_required" and change.phase not in {
                "commit",
                "reopen",
                "cancel",
            }:
                return
            try:
                self._step(change)
            except Exception:
                # Never include Docker output, SQL or exception strings in browser history.
                if change.phase == "drain":
                    change.phase, change.outcome = "cancel", "failed"
                    op.detail = "Could not pause worker admission. No workers were changed."
                    op.stage = "applying"
                elif change.phase in {"switch", "verify", "confirm"}:
                    self._rollback(
                        change,
                        "Service startup or verification failed. Restoring previous settings.",
                    )
                    return
                else:
                    op.stage = "recovery_required"
                    op.detail = (
                        "Check the host, database and Docker service. The manager will retry finalization."
                        if change.phase in {"commit", "cancel", "reopen"}
                        else "Recovery failed. Check the affected service and ports, then retry rollback in the Installation Manager."
                    )
                self._save(change)

    def _step(self, change: Change):
        op = change.operation
        now = datetime.now(UTC)
        expired = op.deadline is not None and now >= op.deadline
        if change.phase == "drain":
            if not self.host.drained(change, rollback=False):
                return
            op.stage, op.deadline, change.phase = "applying", now + STARTUP, "switch"
        elif change.phase == "switch":
            if expired:
                self._rollback(change, "The startup deadline expired.")
                return
            self.host.switch(change)
            change.phase = "verify"
        elif change.phase in {"verify", "check_restore"}:
            rollback = change.phase == "check_restore"
            if expired:
                raise DeploymentError("Service startup timed out")
            try:
                if not self.host.ready(op.group, change.expected(rollback=rollback)):
                    return
            except (KeyError, ValueError, OSError):
                return
            if rollback:
                change.outcome, change.phase = "rolled_back", "reopen"
            elif op.group == "network":
                op.stage, op.deadline, change.phase = (
                    "confirming",
                    datetime.now(UTC) + CONFIRM,
                    "confirm",
                )
            else:
                op.deadline, change.phase = None, "commit"
        elif change.phase == "confirm":
            if expired:
                self._rollback(change, "The browser confirmation expired.")
            return
        elif change.phase == "commit":
            self._commit(change)
        elif change.phase == "rollback":
            if op.group == "workers" and not self.host.drained(change, rollback=True):
                return
            op.deadline, change.phase = now + STARTUP, "restore"
        elif change.phase == "restore":
            self.host.switch(change, rollback=True)
            change.phase = "check_restore"
        elif change.phase in {"reopen", "cancel"}:
            self._finish(change)
        if op.stage in {"waiting", "applying", "confirming"}:
            self._save(change)
