"""The installer switch record and the snapshot of the installer state.

Both formats are part of the kernel: an installer released later must read what this one
writes, and the reverse. Readers ignore unknown keys and rely only on the keys listed here;
writers write nothing else.

The functions take no locks. Callers hold the operation claim (executor lock) while they write
a record, take a snapshot or archive, and must have stopped every manager container before a
restore.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from uuid import UUID

from ..domain.operation_state import ReleasePin
from ..domain.release_manifest import canonical_json, strict_json
from ..host_bootstrap import CONTROL, STATE, atomic_write
from ..kernel import IMAGE_REFERENCE_MAX_LENGTH, IMAGE_REFERENCE_PATTERN, VERSION_PATTERN
from .operation_files import (
    _require_private,
    _require_regular_file,
    prepare_directory,
    sync_directory,
)

SWITCH_DIRECTORY = "installer-switch"
HISTORY_DIRECTORY = "installer-history"
RECORD_NAME = "switch.json"
SNAPSHOT_NAME = "snapshot"
JOURNAL_NAME = "journal.sqlite3"
INDEX_NAME = "index.json"
CONTROL_COPY = "control"
MANAGER_COMPOSE_NAME = "manager.compose.json"
RECORD_FORMAT = 1
SNAPSHOT_FORMAT = 1
HISTORY_KEEP = 10
MAX_RECORD_BYTES = 64 * 1024
MAX_INDEX_BYTES = 4 * 1024 * 1024

# The FailureReason values of the first kernel release. This set is frozen: a newer installer
# maps its own reasons onto it before it writes a switch record.
FROZEN_REASONS = frozenset(
    {
        "distributor_unavailable",
        "registry_unavailable",
        "tls",
        "disk_space",
        "inodes",
        "incompatible_release",
        "invalid_package",
        "compose",
        "database_unavailable",
        "migration",
        "incompatible_schema",
        "gateway_unavailable",
        "profile_unhealthy",
        "backup",
        "maintenance_drain_timeout",
        "manager_unavailable",
    }
)
OUTCOME_RESULTS = frozenset({"retry", "blocked", "cancelled"})

_EXCLUDED_DIRECTORIES = frozenset({SWITCH_DIRECTORY, HISTORY_DIRECTORY})
_PARTIAL_SNAPSHOT = "snapshot.tmp-"
_PARTIAL_JOURNAL = ".restore-journal-"
_JOURNAL_SIDECARS = ("-journal", "-wal", "-shm")
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

# The host launcher's files, in the order they are written: the script right before the digest
# the saved host-launch.sh checks it against. A restore writes them after the other control
# files, so current-manager comes before host.json as in select_installer.
HOST_FILES = ("host.json", "launch-host.conf", "host_bootstrap.py", "launch-bootstrap.sha256")


class SwitchState(StrEnum):
    SWITCHING = "switching"
    SWITCHED = "switched"
    RETURNING = "returning"
    RETURNED = "returned"


_MOVES = {
    None: {SwitchState.SWITCHING},
    SwitchState.SWITCHING: {SwitchState.SWITCHED, SwitchState.RETURNING},
    SwitchState.SWITCHED: {SwitchState.RETURNING},
    SwitchState.RETURNING: {SwitchState.RETURNED},
    SwitchState.RETURNED: set(),
}


class UnreadableSwitchRecord(RuntimeError):
    """A switch record exists but cannot be read; the caller must stop rather than guess."""


class SwitchRecordConflict(RuntimeError):
    """The requested record write is not an allowed forward move."""


class SnapshotError(RuntimeError):
    """The installer state or its snapshot cannot be copied or restored safely."""


def _uuid(value: object) -> UUID:
    if isinstance(value, UUID):
        result = value
    elif isinstance(value, str):
        result = UUID(value)
        if str(result) != value:
            raise ValueError("Expected a canonical UUID")
    else:
        raise TypeError("Expected a UUID")
    if not result.int:
        raise ValueError("Expected a nonzero UUID")
    return result


def _sha256_hex(value: object) -> str:
    if not isinstance(value, str) or _SHA256_HEX.fullmatch(value) is None:
        raise ValueError("Expected a SHA-256 hex digest")
    return value


@dataclass(frozen=True)
class SwitchInstaller:
    image: str
    version: str
    kernel: int

    def __post_init__(self) -> None:
        if (
            not isinstance(self.image, str)
            or len(self.image) > IMAGE_REFERENCE_MAX_LENGTH
            or re.fullmatch(IMAGE_REFERENCE_PATTERN, self.image) is None
        ):
            raise ValueError("Expected a digest-pinned installer image")
        if not isinstance(self.version, str) or re.fullmatch(VERSION_PATTERN, self.version) is None:
            raise ValueError("Expected an installer version")
        if type(self.kernel) is not int or self.kernel < 1:
            raise ValueError("Expected a positive kernel number")


@dataclass(frozen=True)
class SwitchOutcome:
    result: str
    reason: str | None

    def __post_init__(self) -> None:
        if not isinstance(self.result, str) or self.result not in OUTCOME_RESULTS:
            raise ValueError("Unsupported switch outcome")
        if self.reason is not None and (
            not isinstance(self.reason, str) or self.reason not in FROZEN_REASONS
        ):
            raise ValueError("Unsupported switch outcome reason")


@dataclass(frozen=True)
class SwitchRecord:
    instance: UUID
    operation: UUID
    release: ReleasePin
    from_: SwitchInstaller
    to: SwitchInstaller
    state: SwitchState
    outcome: SwitchOutcome | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "instance", _uuid(self.instance))
        object.__setattr__(self, "operation", _uuid(self.operation))
        if not isinstance(self.state, str):
            raise TypeError("Expected a switch state")
        object.__setattr__(self, "state", SwitchState(self.state))
        if (
            not isinstance(self.release, ReleasePin)
            or not isinstance(self.from_, SwitchInstaller)
            or not isinstance(self.to, SwitchInstaller)
            or not (self.outcome is None or isinstance(self.outcome, SwitchOutcome))
        ):
            raise ValueError("Invalid switch record field types")
        returning = self.state in (SwitchState.RETURNING, SwitchState.RETURNED)
        if returning != (self.outcome is not None):
            raise ValueError("A switch outcome is required exactly from the returning state on")

    def _identity(self) -> tuple:
        return self.instance, self.operation, self.release, self.from_, self.to


def _member(value: object, key: str) -> object:
    if not isinstance(value, dict):
        raise TypeError(f"Expected an object holding {key}")
    return value.get(key)


def _installer(value: object) -> SwitchInstaller:
    return SwitchInstaller(
        _member(value, "image"), _member(value, "version"), _member(value, "kernel")
    )


def _decode_record(value: object) -> SwitchRecord:
    if (format_ := _member(value, "format")) != RECORD_FORMAT or type(format_) is not int:
        raise ValueError("Unsupported switch record format")
    release = _member(value, "release")
    outcome = _member(value, "outcome")
    return SwitchRecord(
        instance=_uuid(_member(value, "instance")),
        operation=_uuid(_member(value, "operation")),
        release=ReleasePin(_member(release, "release_id"), _member(release, "manifest_digest")),
        from_=_installer(_member(value, "from")),
        to=_installer(_member(value, "to")),
        state=_member(value, "state"),
        outcome=None
        if outcome is None
        else SwitchOutcome(_member(outcome, "result"), _member(outcome, "reason")),
    )


def _encode_record(record: SwitchRecord) -> dict:
    def installer(item: SwitchInstaller) -> dict:
        return {"image": item.image, "version": item.version, "kernel": item.kernel}

    return {
        "format": RECORD_FORMAT,
        "instance": str(record.instance),
        "operation": str(record.operation),
        "release": {
            "release_id": record.release.release_id,
            "manifest_digest": record.release.manifest_digest,
        },
        "from": installer(record.from_),
        "to": installer(record.to),
        "state": record.state.value,
        "outcome": None
        if record.outcome is None
        else {
            "result": record.outcome.result,
            "reason": record.outcome.reason,
        },
    }


def _private_directory(path: Path) -> Path:
    """Require an existing owner-only real directory, as the operation store does."""
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise PermissionError(f"Installer state requires a real directory: {path.name}")
    _require_private(info, 0o700)
    return path


def _read_regular(path: Path, limit: int | None = None) -> tuple[bytes, os.stat_result]:
    with os.fdopen(os.open(path, os.O_RDONLY | _NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError(f"Installer state requires a regular file: {path.name}")
        content = stream.read() if limit is None else stream.read(limit + 1)
    if limit is not None and len(content) > limit:
        raise ValueError(f"Installer state file is too large: {path.name}")
    return content, info


def _read_protected(path: Path, limit: int) -> bytes:
    _private_directory(path.parent)
    content, info = _read_regular(path, limit)
    _require_regular_file(info)
    return content


def read_record(data: Path) -> SwitchRecord | None:
    """Return the switch record, or None when none exists. An unreadable record raises."""
    path = data / CONTROL / SWITCH_DIRECTORY / RECORD_NAME
    try:
        content = _read_protected(path, MAX_RECORD_BYTES)
    except FileNotFoundError:
        if not os.path.lexists(path):
            return None
        raise UnreadableSwitchRecord("The installer switch record cannot be opened") from None
    except (OSError, ValueError) as error:
        raise UnreadableSwitchRecord(f"The installer switch record is unsafe: {error}") from None
    try:
        return _decode_record(strict_json(content))
    except (ValueError, TypeError, RecursionError) as error:
        raise UnreadableSwitchRecord(f"The installer switch record is invalid: {error}") from None


def _check_move(current: SwitchRecord | None, record: SwitchRecord) -> None:
    if current is None:
        if record.state is not SwitchState.SWITCHING:
            raise SwitchRecordConflict("A new installer switch must start in the switching state")
        return
    if current._identity() != record._identity():
        raise SwitchRecordConflict("The identity of an installer switch cannot change")
    if record.state is current.state:
        if record != current:
            raise SwitchRecordConflict("A repeated installer switch state must be identical")
        return
    if record.state not in _MOVES[current.state]:
        raise SwitchRecordConflict(
            f"An installer switch cannot move from {current.state} to {record.state}"
        )
    if record.state is SwitchState.RETURNED and record.outcome != current.outcome:
        raise SwitchRecordConflict("The outcome of an installer return cannot change")


def write_record(data: Path, record: SwitchRecord) -> None:
    """Write the record atomically after checking that it is an allowed forward move."""
    if not isinstance(record, SwitchRecord):
        raise TypeError("Expected a switch record")
    _check_move(read_record(data), record)
    directory = prepare_directory(data / CONTROL / SWITCH_DIRECTORY)
    atomic_write(directory / RECORD_NAME, canonical_json(_encode_record(record)), 0o600)


def switched_installer(data: Path) -> str | None:
    """Return the target installer image while a switch is committed, otherwise None."""
    record = read_record(data)
    if record is None or record.state is not SwitchState.SWITCHED:
        return None
    return record.to.image


def committed_images(data: Path, images: dict[str, str]) -> dict[str, str]:
    """Return ``images`` as the committed release names them, for a durable recovery point.

    While a switch is committed, in-flight artifacts name the target installer as the source
    manager; a backup copy may be restored later or on another host, so it names the
    committed release's installer instead.
    """
    record = read_record(data)
    if (
        record is None
        or record.state is not SwitchState.SWITCHED
        or images.get("installation_manager") != record.to.image
    ):
        return images
    return {**images, "installation_manager": record.from_.image}


def _excluded(parts: tuple[str, ...], directory: bool) -> bool:
    if parts[0] in _EXCLUDED_DIRECTORIES:
        return True
    return not directory and (parts[-1].endswith(".lock") or parts[-1].startswith(".new-"))


def _walk(root: Path) -> tuple[list[tuple[str, Path, os.stat_result]], list[Path]]:
    """List regular files and directories (deepest first) that are not excluded.

    A symlink or any other non-regular, non-directory entry in that tree is refused.
    """
    files: list[tuple[str, Path, os.stat_result]] = []
    directories: list[Path] = []

    def visit(directory: Path, parts: tuple[str, ...]) -> None:
        with os.scandir(directory) as scan:
            entries = sorted(scan, key=lambda entry: entry.name)
        for entry in entries:
            child = (*parts, entry.name)
            info = entry.stat(follow_symlinks=False)
            is_directory = stat.S_ISDIR(info.st_mode)
            if _excluded(child, is_directory):
                continue
            if is_directory:
                visit(Path(entry.path), child)
                directories.append(Path(entry.path))
            elif stat.S_ISREG(info.st_mode):
                files.append(("/".join(child), Path(entry.path), info))
            else:
                raise SnapshotError(
                    f"The installer state holds a link or special file: {'/'.join(child)}"
                )

    visit(root, ())
    return files, directories


def _write_new(path: Path, content: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        if os.name == "posix":
            os.fchmod(stream.fileno(), 0o600)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def _digest(path: Path) -> str:
    """Return the SHA-256 of a private regular file, after syncing it to disk."""
    with os.fdopen(os.open(path, os.O_RDONLY | _NOFOLLOW), "rb") as stream:
        _require_regular_file(os.fstat(stream.fileno()))
        os.fsync(stream.fileno())
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _backup(source: Path, target: Path) -> None:
    """Copy a live SQLite database into an existing empty private file with the backup API."""
    if not stat.S_ISREG(source.lstat().st_mode):
        raise SnapshotError("The installation journal is not a regular file")
    # Read-write, so that SQLite rolls back a hot journal before copying; it never creates.
    with (
        closing(sqlite3.connect(f"{source.absolute().as_uri()}?mode=rw", uri=True)) as live,
        closing(sqlite3.connect(target)) as copy,
    ):
        live.backup(copy)


def _remove(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path)
    else:
        path.unlink()
    sync_directory(path.parent)


def _remove_partial_snapshots(switch: Path) -> None:
    for path in switch.glob(f"{_PARTIAL_SNAPSHOT}*"):
        _remove(path)


def snapshot_bytes(data: Path) -> int:
    """Return the bytes a snapshot needs: the journal and the control files it would copy."""
    control = _private_directory(data / CONTROL)
    files, _ = _walk(control)
    journal = (data / STATE / JOURNAL_NAME).lstat()
    return journal.st_size + sum(info.st_size for _, _, info in files)


def take_snapshot(data: Path, operation_id: UUID) -> None:
    """Save the journal and the control files; an existing snapshot is always complete."""
    operation = _uuid(operation_id)
    control = _private_directory(data / CONTROL)
    switch = prepare_directory(control / SWITCH_DIRECTORY)
    _remove_partial_snapshots(switch)
    final = switch / SNAPSHOT_NAME
    if os.path.lexists(final):
        raise FileExistsError("An installer snapshot already exists")
    temporary = Path(tempfile.mkdtemp(prefix=_PARTIAL_SNAPSHOT, dir=switch))
    try:
        temporary.chmod(0o700)
        journal = temporary / JOURNAL_NAME
        _write_new(journal, b"")
        _backup(data / STATE / JOURNAL_NAME, journal)
        copies = temporary / CONTROL_COPY
        copies.mkdir(mode=0o700)
        copies.chmod(0o700)
        directories = [copies]
        files = {}
        for name, path, _ in _walk(control)[0]:
            content, info = _read_regular(path)
            target = copies
            for part in name.split("/")[:-1]:
                target = target / part
                if target not in directories:
                    target.mkdir(mode=0o700)
                    target.chmod(0o700)
                    directories.append(target)
            _write_new(target / name.rsplit("/", 1)[-1], content)
            files[name] = {
                "sha256": hashlib.sha256(content).hexdigest(),
                "mode": stat.S_IMODE(info.st_mode),
            }
        _write_new(
            temporary / INDEX_NAME,
            canonical_json(
                {
                    "format": SNAPSHOT_FORMAT,
                    "operation": str(operation),
                    "journal": {"sha256": _digest(journal)},
                    "files": files,
                }
            ),
        )
        for directory in reversed(directories):
            sync_directory(directory)
        sync_directory(temporary)
        temporary.rename(final)
        sync_directory(switch)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def _safe_name(name: object) -> tuple[str, ...]:
    if not isinstance(name, str) or not name or name.startswith("/") or "\0" in name:
        raise ValueError("Unsafe path in the installer snapshot index")
    parts = tuple(name.split("/"))
    if any(part in ("", ".", "..") for part in parts) or _excluded(parts, False):
        raise ValueError("Unsafe path in the installer snapshot index")
    return parts


def _read_index(snapshot: Path) -> tuple[str, dict[str, tuple[str, int]]]:
    index = strict_json(_read_protected(snapshot / INDEX_NAME, MAX_INDEX_BYTES))
    if (format_ := _member(index, "format")) != SNAPSHOT_FORMAT or type(format_) is not int:
        raise ValueError("Unsupported installer snapshot format")
    _uuid(_member(index, "operation"))
    journal = _sha256_hex(_member(_member(index, "journal"), "sha256"))
    entries = _member(index, "files")
    if not isinstance(entries, dict):
        raise TypeError("The installer snapshot index lists no files")
    files: dict[str, tuple[str, int]] = {}
    for name, entry in entries.items():
        _safe_name(name)
        mode = _member(entry, "mode")
        if type(mode) is not int or not 0 <= mode <= 0o7777:
            raise ValueError("Invalid file mode in the installer snapshot index")
        files[name] = (_sha256_hex(_member(entry, "sha256")), mode)
    if any(other.startswith(f"{name}/") for name in files for other in files):
        raise ValueError("A file in the installer snapshot index is also a directory")
    return journal, files


def _verified_snapshot(snapshot: Path) -> tuple[str, dict[str, tuple[bytes, int]]]:
    """Read and check the whole snapshot against its index without changing anything."""
    try:
        journal, index = _read_index(snapshot)
        found, _ = _walk(_private_directory(snapshot / CONTROL_COPY))
        if {name for name, _, _ in found} != set(index):
            raise ValueError("The installer snapshot files do not match the index")
        files = {}
        for name, path, _ in found:
            content, info = _read_regular(path)
            _require_regular_file(info)
            digest, mode = index[name]
            if hashlib.sha256(content).hexdigest() != digest:
                raise ValueError(f"The installer snapshot file does not match the index: {name}")
            files[name] = (content, mode)
        if _digest(snapshot / JOURNAL_NAME) != journal:
            raise ValueError("The installer snapshot journal does not match the index")
    except (OSError, ValueError, TypeError, RecursionError) as error:
        raise SnapshotError(f"The installer snapshot cannot be used: {error}") from None
    return journal, files


def _restore_journal(source: Path, state: Path, digest: str) -> None:
    journal = state / JOURNAL_NAME
    for leftover in state.glob(f"{_PARTIAL_JOURNAL}*"):
        leftover.unlink()
    fd, name = tempfile.mkstemp(prefix=_PARTIAL_JOURNAL, dir=state)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as target:
            if os.name == "posix":
                os.fchmod(target.fileno(), 0o600)
            with os.fdopen(os.open(source, os.O_RDONLY | _NOFOLLOW), "rb") as stream:
                shutil.copyfileobj(stream, target)
            target.flush()
            os.fsync(target.fileno())
        if _digest(temporary) != digest:
            raise SnapshotError("The installer snapshot journal changed while it was copied")
        # Sidecars go first: a stale rollback journal or WAL left beside the restored file would
        # be replayed into it by the next SQLite open. A crash after this step leaves only the
        # discarded journal without its sidecars, and a repeated restore replaces it.
        for suffix in _JOURNAL_SIDECARS:
            (state / f"{JOURNAL_NAME}{suffix}").unlink(missing_ok=True)
        sync_directory(state)
        temporary.replace(journal)
        sync_directory(state)
    finally:
        temporary.unlink(missing_ok=True)


def _restore_order(name: str) -> tuple[int, str]:
    """The other control files by name first, then HOST_FILES in their write order."""
    return (HOST_FILES.index(name), "") if name in HOST_FILES else (-1, name)


def _restore_files(control: Path, files: dict[str, tuple[bytes, int]]) -> None:
    present, directories = _walk(control)
    for name, path, _ in present:
        if name not in files:
            path.unlink()
            sync_directory(path.parent)
    for directory in directories:
        try:
            directory.rmdir()
        except OSError as error:
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
        else:
            sync_directory(directory.parent)
    for name in sorted(files, key=_restore_order):
        content, mode = files[name]
        parent = control
        for part in name.split("/")[:-1]:
            parent = parent / part
            try:
                info = parent.lstat()
            except FileNotFoundError:
                parent.mkdir(mode=0o700)
                parent.chmod(0o700)
                sync_directory(parent.parent)
            else:
                if not stat.S_ISDIR(info.st_mode):
                    raise SnapshotError(f"A restored control file needs a directory: {name}")
        target = parent / name.rsplit("/", 1)[-1]
        if os.path.lexists(target):
            info = target.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise SnapshotError(f"A restored control file is blocked by another entry: {name}")
            # An equal file is kept, so a repeated restore rewrites nothing.
            if stat.S_IMODE(info.st_mode) == mode and _read_regular(target)[0] == content:
                continue
        atomic_write(target, content, mode)


def restore_snapshot(data: Path) -> None:
    """Put the journal and the control files back as the snapshot saved them.

    Precondition: no manager container runs and the caller holds the executor lock. Every
    step is idempotent, so a crash at any point is repaired by calling this again. The
    snapshot is checked completely before anything changes and is left in place.
    """
    control = _private_directory(data / CONTROL)
    state = _private_directory(data / STATE)
    snapshot = _private_directory(_private_directory(control / SWITCH_DIRECTORY) / SNAPSHOT_NAME)
    journal, files = _verified_snapshot(snapshot)
    _walk(control)  # Refuse links and special files before anything changes.
    _restore_journal(snapshot / JOURNAL_NAME, state, journal)
    _restore_files(control, files)


def support_copy(data: Path, operation_id: UUID) -> str:
    """Keep the live journal in the installer history for support; never raises for it.

    Returns "backup" for a consistent copy made with the SQLite backup API, "file" when SQLite
    could not open the journal and a plain file copy was made instead, and "none" when no copy
    could be made at all.
    """
    try:
        history = prepare_directory(
            prepare_directory(data / CONTROL / HISTORY_DIRECTORY) / str(_uuid(operation_id))
        )
        source = data / STATE / JOURNAL_NAME
        fd, name = tempfile.mkstemp(prefix=".new-", dir=history)
        temporary = Path(name)
        try:
            os.close(fd)
            if os.name == "posix":
                temporary.chmod(0o600)
            try:
                _backup(source, temporary)
                method = "backup"
            except (sqlite3.Error, SnapshotError):
                content, _ = _read_regular(source)
                with temporary.open("wb") as stream:
                    stream.write(content)
                method = "file"
            _digest(temporary)
            temporary.replace(history / JOURNAL_NAME)
            sync_directory(history)
            return method
        finally:
            temporary.unlink(missing_ok=True)
    except (OSError, ValueError, sqlite3.Error):
        return "none"


def archive(data: Path) -> None:
    """Move the record into the history, drop the snapshot and the manager Compose file of the
    switch, and keep the newest history."""
    control = data / CONTROL
    switch = control / SWITCH_DIRECTORY
    record = read_record(data)
    if record is not None:
        history = prepare_directory(
            prepare_directory(control / HISTORY_DIRECTORY) / str(record.operation)
        )
        (switch / RECORD_NAME).replace(history / RECORD_NAME)
        sync_directory(history)
        sync_directory(switch)
    if os.path.lexists(switch) and stat.S_ISDIR(switch.lstat().st_mode):
        _remove(switch / SNAPSHOT_NAME)
        _remove(switch / MANAGER_COMPOSE_NAME)
        _remove_partial_snapshots(switch)
        try:
            switch.rmdir()
        except OSError as error:
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
        else:
            sync_directory(control)
    history_root = control / HISTORY_DIRECTORY
    if not os.path.lexists(history_root) or not stat.S_ISDIR(history_root.lstat().st_mode):
        return
    with os.scandir(history_root) as scan:
        entries = sorted(
            scan,
            key=lambda entry: (entry.stat(follow_symlinks=False).st_mtime_ns, entry.name),
            reverse=True,
        )
    for entry in entries[HISTORY_KEEP:]:
        _remove(Path(entry.path))
