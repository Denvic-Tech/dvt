"""The committed installer takes over the host files once nothing else runs.

After an update the host files (``infrastructure/host_files.py``) still name the installer
that wrote them. The installer of the committed release refreshes them, but only when it can
prove that it is that installer and that nothing can change the host at the same time:

- (a) a release of this instance is committed and this is not the temporary wizard manager;
- (b) no installer switch record exists;
- (c) no operation is active;
- (d) the executor lock is free and the executor container does not run (the executor that
  calls this is itself that container, which must run the committed installer);
- (e) ``current-manager`` names the committed installer;
- (f) the single running manager runs the committed installer.

The conditions are checked, then checked again under ``operator-admission.lock`` (taken
without waiting, unless admission already holds it) and ``launch.lock``, in that order, as
admission takes them. ``launch`` holds ``launch.lock``, so no executor starts until the
refresh is done.

Callers: the executor after its final settle (C2), admission before it names the executor,
the manager's background pass and the operator's refresh (C3). ``manager_start`` (C6) starts
at manager start the executor that a boot would start.
"""

from __future__ import annotations

import sqlite3
import subprocess
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from .. import host_bootstrap
from ..domain.operation_state import OwnershipConflict
from ..domain.release_manifest import StagingError
from ..host_bootstrap import CONTROL
from ..infrastructure import host_files
from ..infrastructure.host_files import HostFilesRefused
from ..infrastructure.installer_snapshot import UnreadableSwitchRecord, read_record
from ..infrastructure.operation_files import executor_lock
from ..infrastructure.operation_store import OperationStore
from ..infrastructure.staging_artifacts import read_artifact
from ..logger import logger
from .installer_step import _running_manager
from .recovery import last_failure

ADMISSION_LOCK = "operator-admission.lock"
LAUNCH_LOCK = "launch.lock"
# The manager's background pass: first after start, then while not current, then idle.
FIRST_PASS_SECONDS = 30
RETRY_SECONDS = 60
IDLE_SECONDS = 600
RESUME_SECONDS = 60
_DOCKER_ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)
_LAUNCH_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)


class Caller(StrEnum):
    EXECUTOR = "executor"
    ADMISSION = "admission"
    MANAGER = "manager"


class HostFilesState(StrEnum):
    CURRENT = "current"
    WAITING = "waiting"
    FAILED = "failed"
    NOT_APPLICABLE = "not_applicable"


@dataclass(frozen=True)
class HostFiles:
    """The outcome of a take-over or a check.

    ``reason`` for WAITING: ``operation_active``, ``switch_open``, ``executor_running`` or
    ``busy``. For FAILED: ``manager_mismatch`` (the pointer, the running manager or this
    executor is not the committed installer, or Docker could not confirm it),
    ``manifest_unavailable``, ``launcher_mismatch``, ``launch_config_invalid``,
    ``switch_unreadable`` or ``write_failed``. None for CURRENT and NOT_APPLICABLE.
    """

    state: HostFilesState
    reason: str | None
    checked_at: datetime


def _result(state: HostFilesState, reason: str | None = None) -> HostFiles:
    return HostFiles(state, reason, datetime.now(UTC))


def _waiting(reason: str) -> HostFiles:
    return _result(HostFilesState.WAITING, reason)


def _failed(reason: str) -> HostFiles:
    return _result(HostFilesState.FAILED, reason)


def _control(config: dict) -> Path:
    return Path(config["data"]) / CONTROL


@contextmanager
def _launch_lock(config: dict) -> Iterator[None]:
    # The lock that launch and select_installer hold while they read or write host.json.
    import fcntl

    with (_control(config) / LAUNCH_LOCK).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _executor_running(config: dict) -> bool:
    # The inspect of force_return: an executor holds its lock only while it owns a claim.
    result = host_bootstrap.docker(
        "container", "inspect", "--format", "{{.State.Running}}",
        host_bootstrap.container_name(config), check=False,
    )
    return result.returncode == 0 and result.stdout.strip() == "true"


def _executor_image(config: dict) -> str | None:
    result = host_bootstrap.docker(
        "container", "inspect", "--format", "{{.Config.Image}}",
        host_bootstrap.container_name(config), check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _blocked(  # noqa: PLR0911 - one return per condition, in check order
    config: dict, store: OperationStore, caller: Caller,
) -> HostFiles | dict:
    """Return the committed release when (a) to (f) hold, otherwise the blocking outcome.

    Docker is asked last, so that a host with an operation running sees no Docker call.
    """
    if config.get("wizard_temporary"):
        return _result(HostFilesState.NOT_APPLICABLE)
    try:
        current = host_files.read_current(config)
    except (StagingError, ValueError):
        return _failed("manifest_unavailable")
    if current is None:
        return _result(HostFilesState.NOT_APPLICABLE)
    try:
        if read_record(Path(config["data"])) is not None:
            return _waiting("switch_open")
    except UnreadableSwitchRecord:
        return _failed("switch_unreadable")
    if store.active() is not None:
        return _waiting("operation_active")
    try:
        image = host_files.installer_image(current)
    except HostFilesRefused as error:
        return _failed(error.reason)
    try:
        pointer = read_artifact(_control(config) / "current-manager", 4096)
    except StagingError:
        pointer = None
    if pointer is None or pointer.decode("ascii", "replace").strip() != image:
        return _failed("manager_mismatch")
    try:
        if caller is Caller.EXECUTOR:
            if _executor_image(config) != image:
                return _failed("manager_mismatch")
        elif _executor_running(config):
            return _waiting("executor_running")
        # Probed after the container check: the probe must not meet a running executor's claim.
        if store.executor_busy():
            return _waiting("executor_running")
        _running_manager(config, image)
    except _DOCKER_ERRORS:
        return _failed("manager_mismatch")
    return current


def take_over(config: dict, store: OperationStore, *, caller: Caller) -> HostFiles:
    """Refresh the host files when conditions (a) to (f) hold; never raises for them.

    ``caller`` ADMISSION means the caller holds ``operator-admission.lock`` already.
    """
    checked = _blocked(config, store, caller)
    if isinstance(checked, HostFiles):
        return checked
    try:
        with ExitStack() as locks:
            if caller is not Caller.ADMISSION:
                locks.enter_context(executor_lock(_control(config) / ADMISSION_LOCK))
            locks.enter_context(_launch_lock(config))
            checked = _blocked(config, store, caller)
            if isinstance(checked, HostFiles):
                return checked
            written = host_files.refresh(config, checked)
    except OwnershipConflict:
        return _waiting("busy")
    except HostFilesRefused as error:
        return _failed(error.reason)
    if written:
        logger.info("Host files now name the committed installer: %s", ", ".join(written))
    return _result(HostFilesState.CURRENT)


def after_executor(config: dict, store: OperationStore) -> None:
    """C2: take over the host files when the executor's final settle continued; never raises."""
    try:
        result = take_over(config, store, caller=Caller.EXECUTOR)
    except Exception:
        logger.exception("The host files were not refreshed after the operation")
        return
    if result.state is HostFilesState.FAILED:
        logger.warning("The host files were not refreshed after the operation: %s", result.reason)


def manager_pass(config: dict, store: OperationStore, previous: HostFiles | None) -> HostFiles:
    """One pass of the manager's background task.

    While the files are current only a read-only comparison runs; a take-over follows a drift.
    """
    if previous is not None and previous.state is HostFilesState.CURRENT:
        try:
            current = host_files.read_current(config)
            if current is not None and not host_files.status(config, current):
                return _result(HostFilesState.CURRENT)
        except (StagingError, ValueError, HostFilesRefused):
            pass  # The take-over reports it.
    return take_over(config, store, caller=Caller.MANAGER)


def next_delay(result: HostFiles | None) -> int:
    if result is not None and result.state is HostFilesState.CURRENT:
        return IDLE_SECONDS
    return RETRY_SECONDS


def manager_start(config: dict, store: OperationStore) -> None:
    """C6: start the executor that a boot would start; once per manager process; never raises.

    An active operation gets its executor unless the executor runs or holds its lock, or the
    operation stopped with a failure at its stage (a return to the installer stage restarts
    the manager, so that failure must not be retried at every start). Otherwise a switch
    record left without an active operation gets the executor of its operation, which
    settles it. ``launch`` serializes with every other launch on ``launch.lock`` and does not
    start a second executor for the same operation.
    """
    if config.get("wizard_temporary"):
        return
    try:
        operation = store.active()
        if operation is not None:
            if (
                _executor_running(config)
                or store.executor_busy()
                or last_failure(store.recent_events(operation.id), stage=operation.stage)
                is not None
            ):
                return
            host_bootstrap.launch(config, str(operation.id))
        elif (record := read_record(Path(config["data"]))) is not None:
            if not _executor_running(config):
                host_bootstrap.launch(config, str(record.operation))
    except UnreadableSwitchRecord:
        logger.warning("The installer switch record cannot be read; no executor was started")
    except (*_LAUNCH_ERRORS, sqlite3.Error):
        logger.warning("The executor was not started at manager start", exc_info=True)
