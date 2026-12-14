"""Hand an update to the target release's installer, and return from it.

The installer that is installed ("O") hands every update to the installer of the target
release ("N") before anything is prepared: it pulls N (an offline update finds N already
loaded from its archive), asks it who it is, saves a snapshot of the installer state, replaces
the manager with N, waits for N to answer, records the switch and starts N's executor, which
continues the same operation from the journal. If the update ends before migration, N puts O
back from the snapshot and O records the outcome.

An offline update reaches N only when N advertises offline step 1 in ``installer-info``. What
N then inherits is a contract with every later installer: the ``operations`` row (kind
``update``, the release pin, ``bundle_id`` and ``config_id`` set, no ``operator.json`` in the
config artifact) with the saved settings in that artifact, the published bundle under
``artifacts/bundle/<bundle_id>/`` (index format 1), the signed manifest under the selected
manifest path and N's image local under its signed reference.

The switch record says at every moment which direction is in progress, so that any executor
start can finish an interrupted switch or return (``settle_files`` and ``settle_journal``).

Everything another installer reads or writes here is part of the kernel; see
``infrastructure/installer_snapshot.py`` and ``kernel.py``.
"""

from __future__ import annotations

import errno
import json
import shutil
import sqlite3
import stat
import subprocess
import time
from contextlib import closing
from dataclasses import replace
from enum import StrEnum
from pathlib import Path
from uuid import UUID

from .. import host_bootstrap
from ..domain.operation_state import (
    ArtifactKind,
    Checkpoint,
    CheckpointOutcome,
    EventKind,
    FailureReason,
    Operation,
    OperationKind,
    OperationStage,
    OwnershipConflict,
)
from ..domain.release_manifest import StagingError, canonical_json, strict_json
from ..host_bootstrap import CONTROL, STATE, atomic_write, select_installer
from ..infrastructure.catalog_files import read_selected_manifest
from ..infrastructure.installer_snapshot import (
    HISTORY_DIRECTORY,
    INDEX_NAME,
    JOURNAL_NAME,
    MANAGER_COMPOSE_NAME,
    SNAPSHOT_NAME,
    SWITCH_DIRECTORY,
    SnapshotError,
    SwitchInstaller,
    SwitchOutcome,
    SwitchRecord,
    SwitchState,
    archive,
    read_record,
    restore_snapshot,
    snapshot_bytes,
    support_copy,
    take_snapshot,
    write_record,
)
from ..infrastructure.offline_host import local_trust
from ..infrastructure.operation_files import (
    _require_private,
    _require_regular_file,
    executor_lock,
    prepare_directory,
)
from ..infrastructure.operation_store import FORMAT_VERSION, OperationStore
from ..infrastructure.release_verification import invalid_package
from ..infrastructure.staging_artifacts import read_artifact
from ..infrastructure.staging_commands import Deadline, RetryPolicy
from ..infrastructure.staging_compose import COMPOSE_LIMIT
from ..infrastructure.staging_docker import StagingDocker
from ..kernel import (
    KERNEL,
    OFFLINE_STEP,
    InstallerInfoError,
    MissingPlatform,
    installer_version,
    kernel_allows,
    parse_installer_info,
    read_header,
    same_version,
)
from ..logger import logger
from .online_operations import is_online

MANAGER_SERVICE = "installation_manager"
HEALTH_SECONDS = 120
INFO_SECONDS = 60
REMOVE_SECONDS = 60
SNAPSHOT_MARGIN_BYTES = 64 * 1024 * 1024
MAX_RELEASE_BYTES = 1024 * 1024
EXECUTOR_LOCK = "executor.lock"
MANAGER_UNAVAILABLE = FailureReason.MANAGER_UNAVAILABLE.value
# Stages at which the application has not been touched, so a forced return is safe.
FORCE_RETURN_STAGES = frozenset({"installer", "preparing", "prepared"})
_MIGRATION_STAGES = frozenset({
    OperationStage.MIGRATING,
    OperationStage.APPLYING,
    OperationStage.VERIFYING,
    OperationStage.RESUMING,
})
_DOCKER_ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)


class InstallerSwitchError(RuntimeError):
    """This installer cannot settle the recorded switch; nothing was changed."""


class Settle(StrEnum):
    """What the calling executor does after a settle.

    CONTINUE: carry on with the action in this process. STOP: exit without running the
    action; the operation was handed to the other installer or its outcome was recorded.
    """

    CONTINUE = "continue"
    STOP = "stop"


class _Step(StrEnum):
    CONTINUE = "continue"
    STOP = "stop"
    RETURN = "return"
    HAND_OVER = "hand_over"


def _executor():
    # The executor starts this step, so importing it at module level would be circular.
    from .. import candidate_executor

    return candidate_executor


def _data(config: dict) -> Path:
    return Path(config["data"])


def _locked(config: dict):
    return executor_lock(_data(config) / STATE / EXECUTOR_LOCK)


def _is_target(config: dict, record: SwitchRecord) -> bool:
    """Return True when this process is the target installer N, False when it is O."""
    if str(record.instance) != config["instance"]:
        raise InstallerSwitchError("The installer switch belongs to a different installation")
    version = installer_version()
    target = same_version(version, record.to.version)
    if target == same_version(version, record.from_.version):
        raise InstallerSwitchError(
            f"Installer {version} is not part of the recorded switch from "
            f"{record.from_.version} to {record.to.version}"
        )
    return target


def _committed(config: dict) -> dict:
    content = read_artifact(_data(config) / CONTROL / "current-release.json", MAX_RELEASE_BYTES)
    if content is None:
        raise ValueError("No release is committed")
    current = strict_json(content)
    if current["instance"] != config["instance"]:
        raise ValueError("The committed release belongs to a different installation")
    return current


def _compose_model(config: dict) -> dict:
    content = read_artifact(_data(config) / "docker-compose.yaml", 8 * COMPOSE_LIMIT)
    if content is None:
        raise ValueError("The committed Compose file is missing")
    return strict_json(content)


def _switch_compose(config: dict, image: str) -> Path:
    """Write the committed Compose with only the manager image replaced."""
    model = _compose_model(config)
    model["services"][MANAGER_SERVICE]["image"] = image
    path = prepare_directory(_data(config) / CONTROL / SWITCH_DIRECTORY) / MANAGER_COMPOSE_NAME
    atomic_write(path, canonical_json(model))
    return path


def _compose_up(config: dict, path: Path, profiles: list[str]) -> bool:
    # Mirrors ComposeApplicationHost.up for one service of the committed release.
    args = [
        "compose",
        "--project-name",
        config["project"],
        "--project-directory",
        config["data"],
        "--env-file",
        "/dev/null",
        "--file",
        str(path),
    ]
    for profile in profiles:
        args.extend(("--profile", profile))
    args.extend(("up", "--detach", "--pull", "never", "--no-build", MANAGER_SERVICE))
    try:
        return host_bootstrap.docker(*args, check=False, timeout=100).returncode == 0
    except subprocess.TimeoutExpired:
        # Docker may already be starting the manager; the health check decides.
        return False


def _manager_filter(config: dict) -> list[str]:
    return [
        "--filter", f"label=com.docker.compose.project={config['project']}",
        "--filter", f"label=com.docker.compose.service={MANAGER_SERVICE}",
    ]


def _running_manager(config: dict, image: str) -> str:
    """Return the ID of the single running web manager of the project, run from ``image``."""
    ids = host_bootstrap.docker(
        "container", "ls", "--quiet", "--no-trunc", *_manager_filter(config),
    ).stdout.split()
    if len(ids) != 1:
        raise ValueError("Exactly one running installation manager is required")
    (manager,) = json.loads(host_bootstrap.docker("container", "inspect", ids[0]).stdout)
    if (
        not manager["State"]["Running"]
        or manager["Image"] != host_bootstrap.check_image(image)
        or manager["Config"]["Cmd"] != ["candidate-web", config["data"]]
    ):
        raise ValueError("The running installation manager is not the expected installer")
    return manager["Id"]


def _remove_managers(config: dict) -> None:
    """Stop and remove every manager container of the project and wait until none is left."""
    deadline = time.monotonic() + REMOVE_SECONDS
    while True:
        ids = host_bootstrap.docker(
            "container", "ls", "--all", "--quiet", "--no-trunc", *_manager_filter(config),
        ).stdout.split()
        if not ids:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("The installation manager container could not be removed")
        host_bootstrap.docker("container", "stop", "--time", "20", *ids, check=False, timeout=60)
        host_bootstrap.docker("container", "rm", "--force", *ids, check=False, timeout=60)
        time.sleep(1)


def _wait(config: dict, record: SwitchRecord, installer: SwitchInstaller) -> None:
    _executor().wait_for_installer(
        config,
        version=installer.version,
        instance=record.instance,
        operation_id=record.operation,
        seconds=HEALTH_SECONDS,
    )


def _hand_over_to(config: dict, record: SwitchRecord, installer: SwitchInstaller, compose) -> None:
    """Start the operation's executor through the manager of ``installer``.

    The manager is started from ``compose()`` first when it is not running.
    """
    try:
        manager = _running_manager(config, installer.image)
    except _DOCKER_ERRORS:
        _compose_up(config, compose(), _committed(config)["profiles"])
        _wait(config, record, installer)
        manager = _running_manager(config, installer.image)
    _executor().hand_over(config, manager, record.operation)


def _support_copied(data: Path, operation_id: UUID) -> bool:
    """Whether the journal was already kept for support since this switch's snapshot."""
    copy = data / CONTROL / HISTORY_DIRECTORY / str(operation_id) / JOURNAL_NAME
    index = data / CONTROL / SWITCH_DIRECTORY / SNAPSHOT_NAME / INDEX_NAME
    try:
        return copy.lstat().st_mtime_ns >= index.lstat().st_mtime_ns
    except FileNotFoundError:
        return False


def _return_files(config: dict, record: SwitchRecord, outcome: SwitchOutcome) -> SwitchRecord:
    """Perform R1 to R7 of the return; each step can be repeated after a crash.

    The executor lock is held throughout, so no claim may be held by the caller, and no
    connection of this process holds the journal open while it is replaced.
    """
    data = _data(config)
    with _locked(config):
        if record.state in (SwitchState.SWITCHING, SwitchState.SWITCHED):
            record = replace(record, state=SwitchState.RETURNING, outcome=outcome)
            write_record(data, record)  # R1
        if record.state is SwitchState.RETURNING:
            _remove_managers(config)  # R2
            if not _support_copied(data, record.operation):
                support_copy(data, record.operation)  # R3
            restore_snapshot(data)  # R3 and R4
            _compose_up(config, data / "docker-compose.yaml", _committed(config)["profiles"])  # R5
            _wait(config, record, record.from_)  # R6
            record = replace(record, state=SwitchState.RETURNED)
            write_record(data, record)  # R7
    return record


def _outcome_written(store: OperationStore, operation: Operation, outcome: SwitchOutcome) -> bool:
    events = store.recent_events(operation.id, limit=1)
    if not events or events[-1].kind is not EventKind.CHECKPOINT:
        return False
    checkpoint = events[-1].checkpoint
    expected = (
        CheckpointOutcome.RETRYABLE_ERROR if outcome.result == "retry" else CheckpointOutcome.BLOCKED
    )
    return (
        checkpoint is not None
        and checkpoint.stage is OperationStage.INSTALLER
        and checkpoint.outcome is expected
        and checkpoint.reason is _outcome_reason(outcome)
    )


def _outcome_reason(outcome: SwitchOutcome) -> FailureReason:
    if outcome.result == "retry":
        return FailureReason.MANAGER_UNAVAILABLE
    return FailureReason(outcome.reason or MANAGER_UNAVAILABLE)


def _apply_outcome(config: dict, store: OperationStore, record: SwitchRecord) -> None:
    """R9, as O: record the outcome of the return in O's journal, then archive the switch."""
    if record is None or record.state is not SwitchState.RETURNED:
        raise InstallerSwitchError("The installer return has not finished")
    operation = store.get(record.operation)
    if operation is None:
        raise InstallerSwitchError("The returned operation is not in the installation journal")
    outcome = record.outcome
    if operation.stage.terminal or _outcome_written(store, operation, outcome):
        with _locked(config):
            archive(_data(config))
        return
    with store.claim(operation.id) as owner:
        current = store.get(operation.id)
        if current.stage is OperationStage.ADMITTED:
            owner.checkpoint(Checkpoint(OperationStage.INSTALLER))
        if outcome.result == "cancelled":
            owner.checkpoint(Checkpoint(OperationStage.CANCELLED, CheckpointOutcome.VERIFIED))
        else:
            failed = (
                CheckpointOutcome.RETRYABLE_ERROR
                if outcome.result == "retry"
                else CheckpointOutcome.BLOCKED
            )
            owner.checkpoint(
                Checkpoint(OperationStage.INSTALLER, failed, _outcome_reason(outcome))
            )
        archive(_data(config))


def _migration_started(store: OperationStore, operation: Operation) -> bool:
    after = 0
    while True:
        events = store.events(operation.id, after=after, limit=100)
        if any(event.stage in _MIGRATION_STAGES for event in events):
            return True
        if len(events) < 100:
            break
        after = events[-1].cursor
    # The apply step writes this context only after it has entered migration.
    context = store.artifact_path(ArtifactKind.STAGING, operation.id) / "migration-context.json"
    return context.exists() or context.is_symlink()


def settle_files(config: dict) -> Settle:
    """Finish whatever part of a switch needs no journal; run before the store is opened.

    The journal may belong to the other installer at this point, so this function never
    opens it. It must be called with no claim held.

    Returns STOP when the operation was handed to the other installer: the caller must exit
    without opening the store. Returns CONTINUE when the caller may open the store; it must
    then call ``settle_journal`` before running its action.

    Raises ``UnreadableSwitchRecord`` for an unreadable record and ``InstallerSwitchError``
    when this installer is neither side of the switch (nothing is changed); other errors
    (Docker, health checks, the snapshot) leave the record for the next settle. On any
    exception the caller must stop.
    """
    data = _data(config)
    record = read_record(data)
    if record is None:
        return Settle.CONTINUE
    target = _is_target(config, record)
    if record.state is SwitchState.SWITCHED:
        if target:
            return Settle.CONTINUE
        # The switch is committed; finish the hand-over that was interrupted.
        select_installer(config, record.to.image)
        _hand_over_to(
            config, record, record.to, lambda: _switch_compose(config, record.to.image),
        )
        return Settle.STOP
    record = _return_files(config, record, SwitchOutcome("retry", MANAGER_UNAVAILABLE))
    if target:
        _hand_over_to(config, record, record.from_, lambda: data / "docker-compose.yaml")  # R8
        return Settle.STOP
    return Settle.CONTINUE


def _settle_switched_target(config: dict, store: OperationStore, record: SwitchRecord) -> Settle:
    data = _data(config)
    operation = store.get(record.operation)
    if operation is None:
        raise InstallerSwitchError("The switched operation is not in the installation journal")
    if not operation.stage.terminal:
        return Settle.CONTINUE
    committed = _committed(config)["images"][MANAGER_SERVICE]
    if operation.stage is OperationStage.SUCCEEDED and committed == record.to.image:
        with _locked(config):
            archive(data)  # Commit: the target installer is now the committed one.
        return Settle.CONTINUE
    if (
        operation.stage is OperationStage.SUCCEEDED
        or committed != record.from_.image
        or _migration_started(store, operation)
    ):
        # No known path leads here (a restore from backup runs in a fresh directory without
        # a switch record), so nothing is changed and the record is kept as evidence.
        logger.warning("The finished operation does not match the recorded installer switch")
        return Settle.CONTINUE
    # An end before migration that was not written through end_before_migration.
    record = _return_files(config, record, SwitchOutcome("cancelled", None))
    _hand_over_to(config, record, record.from_, lambda: data / "docker-compose.yaml")
    return Settle.STOP


def settle_journal(config: dict, store: OperationStore) -> Settle:
    """Settle the switch after the store was opened; run at the start and end of an action.

    Must be called with no claim held. It performs everything ``settle_files`` does, so it
    is also the settle to run at the end of an action that called ``end_before_migration``.

    - No record, or N at ``switched`` while the operation is not finished, or N after a
      commit (the record is archived): returns CONTINUE.
    - O at ``returned`` (also after finishing a return here): records the outcome in O's
      journal (R9), archives the record and returns STOP. A ``retry`` outcome is not retried
      automatically; Resume or the next boot starts the installer step again.
    - N at ``switched`` when the operation ended before migration: performs the return,
      hands the operation to O and returns STOP.
    - Every other case is handed to the other installer as in ``settle_files``: STOP.

    Raises as ``settle_files`` does; on any exception the caller must stop.
    """
    data = _data(config)
    record = read_record(data)
    if record is None:
        return Settle.CONTINUE
    if record.state is SwitchState.SWITCHED and _is_target(config, record):
        return _settle_switched_target(config, store, record)
    if settle_files(config) is Settle.STOP:
        return Settle.STOP
    # Only O with a returned record continues from settle_files.
    _apply_outcome(config, store, read_record(data))
    return Settle.STOP


def end_before_migration(
    config: dict, store: OperationStore, owner, operation: Operation,  # noqa: ARG001
) -> bool:
    """End an update that has not started migration, as a cancellation.

    The caller holds the claim ``owner`` of ``operation``. When this process is the target
    installer N of a switch of this operation, the record moves to ``returning`` with the
    outcome ``cancelled`` and no checkpoint is written: the caller must leave the claim and
    run ``settle_journal``, which returns to O; O then records the cancellation. Returns True
    in that case. Otherwise writes the CANCELLED checkpoint and returns False.
    """
    data = _data(config)
    record = read_record(data)
    if (
        record is not None
        and record.operation == operation.id
        and same_version(installer_version(), record.to.version)
        and not same_version(record.to.version, record.from_.version)
    ):
        if record.state in (SwitchState.SWITCHING, SwitchState.SWITCHED):
            write_record(
                data,
                replace(
                    record,
                    state=SwitchState.RETURNING,
                    outcome=SwitchOutcome("cancelled", None),
                ),
            )
        return True
    owner.checkpoint(Checkpoint(OperationStage.CANCELLED, CheckpointOutcome.VERIFIED))
    return False


def _journal_stage(config: dict, operation_id: UUID) -> str | None:
    """Read the stage with plain SQL; the journal may be another installer's."""
    journal = _data(config) / STATE / JOURNAL_NAME
    try:
        directory = journal.parent.lstat()
        if not stat.S_ISDIR(directory.st_mode):
            raise PermissionError("Unsafe installation journal")
        _require_private(directory, 0o700)
        _require_regular_file(journal.lstat())
        with closing(sqlite3.connect(f"{journal.as_uri()}?mode=rw", uri=True)) as db:
            if (
                db.execute("PRAGMA application_id").fetchone()[0] != 0x44565449
                or db.execute("PRAGMA user_version").fetchone()[0] != 1
            ):
                raise InstallerSwitchError("This installer cannot read the installation journal")
            row = db.execute(
                "SELECT stage FROM operations WHERE id = ?", (str(operation_id),),
            ).fetchone()
    except (OSError, sqlite3.Error):
        raise InstallerSwitchError("This installer cannot read the installation journal") from None
    return row[0] if row else None


def force_return(config: dict) -> None:
    """Return to this, the previous, installer when the target installer cannot run (B10).

    Runs with the previous installer image. From ``switching`` and ``switched`` it is allowed
    only while the application is untouched: the live journal shows the operation at
    ``installer``, ``preparing`` or ``prepared``. A return the target installer started
    (``returning``) is finished at any stage. A ``returned`` record only has its outcome
    recorded. An outcome already recorded is kept;
    otherwise the outcome is ``blocked`` with ``manager_unavailable``.

    Must be called with no claim held. Refused while the operation's executor container
    runs. Raises InstallerSwitchError when refused; nothing is changed then.
    """
    data = _data(config)
    record = read_record(data)
    if record is None:
        raise InstallerSwitchError("No installer switch is recorded")
    if _is_target(config, record):
        raise InstallerSwitchError("Run the forced return with the previous installer image")
    # An executor holds the lock only while it owns the operation, so the container is checked.
    executor = host_bootstrap.docker(
        "container", "inspect", "--format", "{{.State.Running}}",
        host_bootstrap.container_name(config), check=False,
    )
    if executor.returncode == 0 and executor.stdout.strip() == "true":
        raise InstallerSwitchError(
            "The operation executor is running; stop its container before a forced return"
        )
    if record.state is not SwitchState.RETURNED:
        # A return that the target installer already decided needs no stage check: it wrote
        # ``returning`` only after the application was back at the source release.
        if record.state is not SwitchState.RETURNING:
            stage = _journal_stage(config, record.operation)
            if stage not in FORCE_RETURN_STAGES:
                raise InstallerSwitchError(
                    f"The operation is at the {stage} stage, so the application may have "
                    "changed. Use restore from backup instead of a forced return."
                )
        _return_files(
            config, record, record.outcome or SwitchOutcome("blocked", MANAGER_UNAVAILABLE),
        )
    store = OperationStore.for_host(data)
    identity = store.identity()
    if identity is None or identity.instance_id != UUID(config["instance"]):
        raise InstallerSwitchError("The journal does not belong to the configured instance")
    _apply_outcome(config, store, read_record(data))


def _applies(store: OperationStore, operation: Operation) -> bool:
    return (
        operation.request.kind is OperationKind.UPDATE
        and operation.stage in (OperationStage.ADMITTED, OperationStage.INSTALLER)
        # An offline update is one with a published bundle; see the module docstring.
        and (operation.request.bundle_id is not None or is_online(store, operation))
    )


def _pull(config: dict, image: str, platform: str) -> None:
    # The registry rules of an online preparation (prepare_online and VerifiedStaging).
    data = _data(config)
    settings = config["release_catalog"]
    docker = StagingDocker(
        data, data / CONTROL / "docker",
        registry_hosts=frozenset({
            "docker.io", "cr.distribution.denvic.tech", *settings.get("registry_hosts", ()),
        }),
    )
    deadline = Deadline(RetryPolicy(), Path(config["temporary"]))
    docker.check_registries({image}, docker.info(deadline))
    if not docker.local_image(image, platform, deadline):
        docker.pull(image, platform, deadline)


def _require_local(config: dict, image: str, platform: str) -> None:
    # The command-line tool loads the target installer from the archive before admission.
    data = _data(config)
    docker = StagingDocker(data, data / CONTROL / "docker", registry_hosts=frozenset())
    if not docker.local_image(image, platform, Deadline(RetryPolicy(), Path(config["temporary"]))):
        raise invalid_package(
            "The target installer image is not loaded; run the offline update command again"
        )


def _installer_info(image: str) -> str:
    return host_bootstrap.docker(
        "run",
        "--rm",
        "--pull=never",
        "--network",
        "none",
        "--label",
        "com.docker.compose.project=",
        "--label",
        "com.docker.compose.service=",
        image,
        "installer-info",
        timeout=INFO_SECONDS,
    ).stdout


def _forward(  # noqa: PLR0911 - one return per step outcome, in protocol order
    config: dict, store: OperationStore, owner, operation_id: UUID,
) -> tuple[_Step, SwitchRecord | None]:
    operation = store.get(operation_id)
    if operation.stage not in (OperationStage.ADMITTED, OperationStage.INSTALLER):
        return _Step.CONTINUE, None
    if operation.stage is OperationStage.ADMITTED:
        owner.checkpoint(Checkpoint(OperationStage.INSTALLER))  # Step 1

    def stop(reason: FailureReason, outcome=CheckpointOutcome.BLOCKED):
        owner.checkpoint(Checkpoint(OperationStage.INSTALLER, outcome, reason))
        return _Step.STOP, None

    def staging_failure(error: StagingError):
        retryable = CheckpointOutcome.RETRYABLE_ERROR
        return stop(error.reason, retryable if error.retryable else CheckpointOutcome.BLOCKED)

    data = _data(config)
    pin = operation.request.release
    offline = operation.request.bundle_id is not None
    settings = config.get("release_catalog") or {}
    try:  # Step 2; the command-line tool saves the manifest of an offline update.
        content = read_selected_manifest(data, pin)
        if content is None:
            raise invalid_package("The selected release manifest is not saved")
        trust = local_trust(data, settings.get("trust"))
        # An offline host may have no catalog settings; offline archives are amd64 only.
        platform = (settings.get("platform") or "linux/amd64") if offline else settings["platform"]
        header = read_header(trust.verify_signed(content, pin), platform)
    except StagingError as error:
        return staging_failure(error)
    except MissingPlatform:
        return stop(FailureReason.INCOMPATIBLE_RELEASE)
    except (OSError, ValueError, KeyError, TypeError):
        return stop(FailureReason.INVALID_PACKAGE)
    if not kernel_allows(installer_version(), header.minimum_preparer_version):
        return stop(FailureReason.INCOMPATIBLE_RELEASE)

    try:  # Step 3: everything must name the installed installer.
        committed = _committed(config)
        source = committed["images"][MANAGER_SERVICE]
        from_ = SwitchInstaller(source, installer_version(), KERNEL)
        to = SwitchInstaller(header.installer_image, header.version, KERNEL)
        _running_manager(config, source)
        current = read_artifact(data / CONTROL / "current-manager", 4096)
        if current is None or current.decode("ascii").strip() != source:
            raise ValueError("The current manager pointer names another installer")
        if _compose_model(config)["services"][MANAGER_SERVICE]["image"] != source:
            raise ValueError("The committed Compose names another installer")
    except (*_DOCKER_ERRORS, StagingError):
        return stop(FailureReason.MANAGER_UNAVAILABLE)

    if to.image == from_.image:  # Step 4: the caller prepares in this process.
        return _Step.CONTINUE, None

    try:  # Step 5; an offline update never pulls.
        if offline:
            _require_local(config, to.image, platform)
        else:
            _pull(config, to.image, platform)
        host_bootstrap.check_image(to.image)
    except StagingError as error:
        return staging_failure(error)
    except _DOCKER_ERRORS:
        return stop(FailureReason.INVALID_PACKAGE)

    try:  # Step 6
        info = parse_installer_info(_installer_info(to.image))
    except (subprocess.TimeoutExpired, OSError):
        return stop(FailureReason.COMPOSE, CheckpointOutcome.RETRYABLE_ERROR)
    except (subprocess.CalledProcessError, InstallerInfoError):
        return stop(FailureReason.INCOMPATIBLE_RELEASE)
    if (
        not same_version(info.version, header.version)
        # Each side later recognises itself in the record by its own version.
        or same_version(info.version, from_.version)
        or KERNEL not in info.kernels
        or FORMAT_VERSION not in info.journal_formats
        # Only an installer with the offline step prepares from the published bundle.
        or (offline and OFFLINE_STEP not in info.offline_steps)
    ):
        return stop(FailureReason.INCOMPATIBLE_RELEASE)
    # The record keeps each installer's version as that installer reports it.
    to = replace(to, version=info.version)

    # Step 7. Without a record a leftover snapshot is stale.
    stale = data / CONTROL / SWITCH_DIRECTORY / SNAPSHOT_NAME
    if stale.exists() or stale.is_symlink():
        archive(data)
    try:
        if shutil.disk_usage(data).free < 2 * snapshot_bytes(data) + SNAPSHOT_MARGIN_BYTES:
            return stop(FailureReason.DISK_SPACE)
        take_snapshot(data, operation.id)
    except OSError as error:
        full = error.errno in {errno.ENOSPC, errno.EDQUOT}
        return stop(FailureReason.DISK_SPACE if full else FailureReason.MANAGER_UNAVAILABLE)
    except SnapshotError:
        return stop(FailureReason.MANAGER_UNAVAILABLE)
    record = SwitchRecord(
        UUID(config["instance"]), operation.id, pin, from_, to, SwitchState.SWITCHING,
    )
    write_record(data, record)

    try:  # Steps 8 and 9
        _compose_up(config, _switch_compose(config, to.image), committed["profiles"])
        _wait(config, record, to)
    except (*_DOCKER_ERRORS, RuntimeError):
        return _Step.RETURN, record

    record = replace(record, state=SwitchState.SWITCHED)
    write_record(data, record)  # Step 10: the commit point.
    try:
        select_installer(config, to.image)
    except (OSError, ValueError, KeyError):
        logger.warning("The installer pointers were not written; the next start finishes them")
        return _Step.STOP, record
    return _Step.HAND_OVER, record


def forward(config: dict, store: OperationStore, operation: Operation) -> bool:
    """Hand an update at ``admitted`` or ``installer`` to its target's installer.

    Must be called after ``settle_files`` and ``settle_journal`` and with no claim held.
    An offline update (with a bundle) takes the target installer image that the command-line
    tool loaded from its archive and requires the target to advertise the offline step.

    Returns False when the caller continues with preparation in this process: the
    operation is not an update at those stages (nothing is touched), the target release
    uses the installed installer image, or this process is the target installer that the
    operation was handed to. Returns True when the caller must stop
    executing this operation: it was handed to the target installer, the switch failed and
    returned (the operation is BLOCKED at ``installer``), a check left it RETRYABLE or
    BLOCKED at ``installer``, the executor lock is busy, or another switch record exists
    (its settle owns it).

    Raises ``UnreadableSwitchRecord`` for an unreadable record. Other exceptions during an
    in-process return leave the record for the next settle; the caller must stop.
    """
    if not _applies(store, operation):
        return False
    record = read_record(_data(config))
    if record is not None:
        # The target installer prepares the operation it was handed; every other record
        # belongs to a settle.
        return not (
            record.state is SwitchState.SWITCHED
            and record.operation == operation.id
            and _is_target(config, record)
        )
    try:
        with store.claim(operation.id) as owner:
            step, record = _forward(config, store, owner, operation.id)
    except OwnershipConflict:
        return True
    if step is _Step.CONTINUE:
        return False
    if step is _Step.RETURN:
        _return_files(config, record, SwitchOutcome("blocked", MANAGER_UNAVAILABLE))
        _apply_outcome(config, store, read_record(_data(config)))
        return True
    if step is _Step.HAND_OVER:  # Step 11
        try:
            _executor().hand_over(config, _running_manager(config, record.to.image), operation.id)
        except (*_DOCKER_ERRORS, RuntimeError):
            # The operation waits at the installer stage under the target installer, which
            # resumes it from its interface or at the next boot.
            logger.warning("The target installer did not accept the hand-over")
    return True

