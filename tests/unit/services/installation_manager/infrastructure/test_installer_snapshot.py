from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

from services.installation_manager.domain.operation_state import (
    FailureReason,
    InstanceIdentity,
    OperationKind,
    OperationRequest,
    ReleasePin,
)
from services.installation_manager.domain.release_manifest import canonical_json
from services.installation_manager.infrastructure import installer_snapshot
from services.installation_manager.infrastructure.installer_snapshot import (
    FROZEN_REASONS,
    HISTORY_KEEP,
    HOST_FILES,
    SnapshotError,
    SwitchInstaller,
    SwitchOutcome,
    SwitchRecord,
    SwitchRecordConflict,
    SwitchState,
    UnreadableSwitchRecord,
    archive,
    read_record,
    restore_snapshot,
    snapshot_bytes,
    support_copy,
    switched_installer,
    take_snapshot,
    write_record,
)
from services.installation_manager.infrastructure.operation_store import OperationStore

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux file modes and links"
)

_SOURCE = "registry.example.com/dvt/installation-manager@sha256:" + "a" * 64
_TARGET = "registry.example.com/dvt/installation-manager@sha256:" + "b" * 64
_RELEASE = ReleasePin("dvt-1.26.0", "sha256:" + "c" * 64)
_CONTROL_FILES = {
    "host.json": (b'{"version":1}', 0o600),
    "host-launch.sh": (b"#!/bin/sh\n", 0o700),
    "current-manager": (_SOURCE.encode(), 0o600),
    "release-catalog/catalog.json": (b'{"entries":[]}', 0o600),
    "release-catalog/nested/manifest.json": (b"{}", 0o600),
}
_EXCLUDED_FILES = {
    "launch.lock": b"lock",
    "release-catalog/catalog.lock": b"lock",
    ".new-partial": b"temporary",
}


def _excluded(name: str) -> bool:
    base = name.rsplit("/", 1)[-1]
    return (
        name.split("/", 1)[0] in {"installer-switch", "installer-history"}
        or base.endswith(".lock")
        or base.startswith(".new-")
    )


def _tree(directory: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.relative_to(directory).as_posix(): (
            path.read_bytes(),
            stat.S_IMODE(path.lstat().st_mode),
        )
        for path in sorted(directory.rglob("*"))
        if path.is_file() and not path.is_symlink()
    }


def _restorable(directory: Path) -> dict[str, tuple[bytes, int]]:
    return {name: item for name, item in _tree(directory).items() if not _excluded(name)}


def _dump(journal: Path) -> list[str]:
    with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro", uri=True)) as db:
        return list(db.iterdump())


def _write(path: Path, content: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_bytes(content)
    path.chmod(mode)


@pytest.fixture
def data(tmp_path: Path) -> Path:
    data = tmp_path / "dvt"
    data.mkdir(mode=0o700)
    store = OperationStore.for_host(data)
    store.establish_identity(
        InstanceIdentity(uuid4(), "/var/lib/dvt", "dvt", "127.0.0.1", 8888, "https://dvt.test")
    )
    control = data / ".bootstrap"
    control.mkdir(mode=0o700)
    for name, (content, mode) in _CONTROL_FILES.items():
        _write(control / name, content, mode)
    for name, content in _EXCLUDED_FILES.items():
        _write(control / name, content)
    return data


def _journal(data: Path) -> Path:
    return data / ".installation-state" / "journal.sqlite3"


def _change_journal(data: Path, rows: int = 5) -> None:
    OperationStore.for_host(data).admit(
        OperationRequest(OperationKind.UPDATE, _RELEASE), idempotency_key=str(uuid4())
    )
    with closing(sqlite3.connect(_journal(data))) as db:
        db.execute("CREATE TABLE IF NOT EXISTS newer_installer (value INTEGER)")
        db.executemany("INSERT INTO newer_installer VALUES (?)", [(i,) for i in range(rows)])
        db.commit()


def _change_control(control: Path) -> None:
    _write(control / "host.json", b'{"version":1,"executor":"newer"}', 0o644)
    (control / "host-launch.sh").write_bytes(b"#!/bin/sh\nnewer\n")
    (control / "current-manager").unlink()
    _write(control / "added-token", b"newer")
    _write(control / "added" / "deeper" / "file.json", b"{}")
    _write(control / "release-catalog" / "nested" / "extra.json", b"{}")
    for name in ("new.lock", ".new-after", "release-catalog/.new-after"):
        _write(control / name, b"excluded after the snapshot")
    _write(control / "installer-history" / str(uuid4()) / "journal.sqlite3", b"history")


def test_restore_returns_control_files_and_journal_to_snapshot_time(data):
    control = data / ".bootstrap"
    expected_files = _restorable(control)
    expected_journal = _dump(_journal(data))
    take_snapshot(data, uuid4())

    index = json.loads((control / "installer-switch/snapshot/index.json").read_bytes())
    assert set(index["files"]) == set(_CONTROL_FILES)
    assert {name: entry["mode"] for name, entry in index["files"].items()} == {
        name: mode for name, (_, mode) in _CONTROL_FILES.items()
    }
    copies = control / "installer-switch/snapshot/control"
    assert all(mode == 0o600 for _, mode in _tree(copies).values())

    _change_journal(data)
    _change_control(control)
    excluded_before = {
        name: item
        for name, item in _tree(control).items()
        if _excluded(name) and not name.startswith("installer-switch/")
    }
    assert _dump(_journal(data)) != expected_journal

    restore_snapshot(data)
    assert _restorable(control) == expected_files
    assert not (control / "added").exists()
    assert not (control / "release-catalog" / "nested" / "extra.json").exists()
    assert _dump(_journal(data)) == expected_journal
    assert {
        name: item
        for name, item in _tree(control).items()
        if _excluded(name) and not name.startswith("installer-switch/")
    } == excluded_before
    assert (control / "installer-switch/snapshot/index.json").exists()

    restore_snapshot(data)
    assert _restorable(control) == expected_files
    assert _dump(_journal(data)) == expected_journal
    assert OperationStore.for_host(data).active() is None


def test_restore_interrupted_after_the_journal_step_is_repaired_by_repeating(data, monkeypatch):
    control = data / ".bootstrap"
    expected_files = _restorable(control)
    expected_journal = _dump(_journal(data))
    take_snapshot(data, uuid4())
    _change_journal(data)
    _change_control(control)
    changed_files = _restorable(control)

    def crash(*_args):
        raise OSError("interrupted")

    monkeypatch.setattr(installer_snapshot, "_restore_files", crash)
    with pytest.raises(OSError, match="interrupted"):
        restore_snapshot(data)
    assert _dump(_journal(data)) == expected_journal
    assert _restorable(control) == changed_files

    monkeypatch.undo()
    restore_snapshot(data)
    assert _restorable(control) == expected_files
    assert _dump(_journal(data)) == expected_journal


def _hot_journal(journal: Path, copy: Path) -> None:
    """Copy the rollback journal of a write transaction that spilled to disk, then roll back."""
    db = sqlite3.connect(journal, isolation_level=None)
    try:
        db.execute("PRAGMA cache_size=1")
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE newer_installer SET value = value + 1000000")
        db.execute("INSERT INTO newer_installer SELECT value FROM newer_installer")
        shutil.copyfile(journal.with_name(journal.name + "-journal"), copy)
        db.execute("ROLLBACK")
    finally:
        db.close()


def _wal(journal: Path, work: Path, copy: Path) -> None:
    """Copy the write-ahead log of a WAL-mode copy of the journal before it is checkpointed."""
    database = work / "wal.sqlite3"
    shutil.copyfile(journal, database)
    db = sqlite3.connect(database, isolation_level=None)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("INSERT INTO newer_installer SELECT value FROM newer_installer")
        db.execute("CREATE TABLE from_the_log (value INTEGER)")
        shutil.copyfile(database.with_name(database.name + "-wal"), copy)
    finally:
        db.close()


def _dump_or_error(journal: Path) -> object:
    try:
        with closing(sqlite3.connect(journal)) as db:
            return list(db.iterdump())
    except sqlite3.Error as error:
        return repr(error)


@pytest.mark.parametrize("suffix", ["-journal", "-wal"])
def test_stale_sidecar_of_the_newer_journal_does_not_reach_the_restored_journal(
    data, tmp_path, suffix
):
    expected_journal = _dump(_journal(data))
    take_snapshot(data, uuid4())
    _change_journal(data, rows=3000)
    stale = tmp_path / "stale-sidecar"
    work = tmp_path / "work"
    work.mkdir()
    if suffix == "-journal":
        _hot_journal(_journal(data), stale)
    else:
        _wal(_journal(data), work, stale)

    # The fixture is meaningful: beside the snapshot journal, SQLite would replay it.
    probe = work / "probe.sqlite3"
    shutil.copyfile(data / ".bootstrap/installer-switch/snapshot/journal.sqlite3", probe)
    shutil.copyfile(stale, probe.with_name(probe.name + suffix))
    assert _dump_or_error(probe) != expected_journal

    sidecar = _journal(data).with_name("journal.sqlite3" + suffix)
    shutil.copyfile(stale, sidecar)
    sidecar.chmod(0o600)
    restore_snapshot(data)
    assert not sidecar.exists()
    assert _dump(_journal(data)) == expected_journal
    assert not any(
        path.name.startswith(("journal.sqlite3-", ".restore-journal-"))
        for path in _journal(data).parent.iterdir()
    )


def _snapshot_with_changes(data: Path) -> Path:
    take_snapshot(data, uuid4())
    _change_journal(data)
    _change_control(data / ".bootstrap")
    return data / ".bootstrap/installer-switch/snapshot"


def _corrupt_file(snapshot: Path) -> None:
    (snapshot / "control/host.json").write_bytes(b"tampered")


def _corrupt_journal(snapshot: Path) -> None:
    with (snapshot / "journal.sqlite3").open("ab") as stream:
        stream.write(b"\0")


def _index_entry(snapshot: Path, name: str) -> None:
    index = json.loads((snapshot / "index.json").read_bytes())
    index["files"][name] = index["files"].pop("host.json")
    (snapshot / "index.json").write_bytes(canonical_json(index))


def _missing_file(snapshot: Path) -> None:
    (snapshot / "control/host-launch.sh").unlink()


def _live_symlink(snapshot: Path) -> None:
    (snapshot.parents[1] / "release-catalog" / "link").symlink_to("../host.json")


@pytest.mark.parametrize(
    "damage",
    [
        _corrupt_file,
        _corrupt_journal,
        lambda snapshot: _index_entry(snapshot, "../outside"),
        lambda snapshot: _index_entry(snapshot, "/etc/passwd"),
        lambda snapshot: _index_entry(snapshot, "release-catalog/./catalog.json"),
        lambda snapshot: _index_entry(snapshot, "installer-switch/switch.json"),
        lambda snapshot: _index_entry(snapshot, "launch.lock"),
        _missing_file,
        _live_symlink,
    ],
    ids=[
        "file-digest",
        "journal-digest",
        "parent-path",
        "absolute-path",
        "dot-path",
        "excluded-directory",
        "excluded-lock",
        "missing-file",
        "live-symlink",
    ],
)
def test_refused_restore_changes_nothing(data, damage):
    control = data / ".bootstrap"
    snapshot = _snapshot_with_changes(data)
    damage(snapshot)
    before = (_tree(control), _tree(data / ".installation-state"))

    with pytest.raises(SnapshotError):
        restore_snapshot(data)
    assert (_tree(control), _tree(data / ".installation-state")) == before


def test_snapshot_refuses_links_and_existing_snapshot_and_drops_partial_copies(data):
    control = data / ".bootstrap"
    switch = control / "installer-switch"
    switch.mkdir(mode=0o700)
    leftover = switch / "snapshot.tmp-crashed"
    _write(leftover / "control" / "host.json", b"partial")

    (control / "release-catalog" / "link").symlink_to("catalog.json")
    with pytest.raises(SnapshotError):
        take_snapshot(data, uuid4())
    assert sorted(path.name for path in switch.iterdir()) == []
    (control / "release-catalog" / "link").unlink()

    os.mkfifo(control / "pipe")
    with pytest.raises(SnapshotError):
        take_snapshot(data, uuid4())
    (control / "pipe").unlink()

    take_snapshot(data, uuid4())
    with pytest.raises(FileExistsError):
        take_snapshot(data, uuid4())
    assert sorted(path.name for path in switch.iterdir()) == ["snapshot"]


def test_restore_writes_host_files_last_in_their_order_and_skips_equal_files(data, monkeypatch):
    control = data / ".bootstrap"
    for name in ("launch-host.conf", "host_bootstrap.py", "launch-bootstrap.sha256"):
        _write(control / name, f"saved {name}".encode())
    expected = _restorable(control)
    take_snapshot(data, uuid4())
    for name in (*HOST_FILES, "current-manager", "release-catalog/catalog.json"):
        (control / name).write_bytes(b"newer")
    (control / "host-launch.sh").chmod(0o755)  # A changed mode alone is restored too.
    written = []
    original = installer_snapshot.atomic_write

    def record(path, content, mode=0o600):
        written.append(path.relative_to(control).as_posix())
        original(path, content, mode)

    monkeypatch.setattr(installer_snapshot, "atomic_write", record)
    restore_snapshot(data)

    assert written == [
        "current-manager", "host-launch.sh", "release-catalog/catalog.json", *HOST_FILES,
    ]
    assert _restorable(control) == expected
    written.clear()
    restore_snapshot(data)
    assert written == []


def test_snapshot_bytes_counts_the_journal_and_the_copied_files(data):
    expected = _journal(data).stat().st_size + sum(
        len(content) for content, _ in _CONTROL_FILES.values()
    )
    assert snapshot_bytes(data) == expected


def _installer(image: str, version: str) -> SwitchInstaller:
    return SwitchInstaller(image, version, 1)


def _record(state: SwitchState = SwitchState.SWITCHING, outcome=None) -> SwitchRecord:
    return SwitchRecord(
        instance=_INSTANCE,
        operation=_OPERATION,
        release=_RELEASE,
        from_=_installer(_SOURCE, "1.25.0"),
        to=_installer(_TARGET, "1.26.0"),
        state=state,
        outcome=outcome,
    )


_INSTANCE = uuid4()
_OPERATION = uuid4()
_CANCELLED = SwitchOutcome("cancelled", None)
_BLOCKED = SwitchOutcome("blocked", "manager_unavailable")


def _at(state: SwitchState, outcome=_CANCELLED) -> SwitchRecord:
    returning = state in (SwitchState.RETURNING, SwitchState.RETURNED)
    return _record(state, outcome if returning else None)


@pytest.mark.parametrize(
    "path",
    [
        ["switching", "switched", "returning", "returned"],
        ["switching", "returning", "returned"],
    ],
)
def test_record_moves_forward_and_is_written_as_private_canonical_json(data, path):
    path_ = data / ".bootstrap/installer-switch/switch.json"
    assert read_record(data) is None
    for state in path:
        record = _at(SwitchState(state))
        write_record(data, record)
        write_record(data, record)
        assert read_record(data) == record
        assert stat.S_IMODE(path_.stat().st_mode) == 0o600
        assert path_.read_bytes() == canonical_json(json.loads(path_.read_bytes()))
    assert json.loads(path_.read_bytes()) == {
        "format": 1,
        "instance": str(_INSTANCE),
        "operation": str(_OPERATION),
        "release": {"release_id": "dvt-1.26.0", "manifest_digest": "sha256:" + "c" * 64},
        "from": {"image": _SOURCE, "version": "1.25.0", "kernel": 1},
        "to": {"image": _TARGET, "version": "1.26.0", "kernel": 1},
        "state": "returned",
        "outcome": {"result": "cancelled", "reason": None},
    }


_PREFIXES = {
    "switching": ["switching"],
    "switched": ["switching", "switched"],
    "returning": ["switching", "returning"],
    "returned": ["switching", "returning", "returned"],
}


@pytest.mark.parametrize(
    ("current", "requested"),
    [
        (None, "switched"),
        (None, "returning"),
        (None, "returned"),
        ("switching", "returned"),
        ("switched", "switching"),
        ("switched", "returned"),
        ("returning", "switching"),
        ("returning", "switched"),
        ("returned", "switching"),
        ("returned", "switched"),
        ("returned", "returning"),
    ],
)
def test_record_refuses_backward_or_skipping_moves(data, current, requested):
    for state in _PREFIXES.get(current, []):
        write_record(data, _at(SwitchState(state)))
    with pytest.raises(SwitchRecordConflict):
        write_record(data, _at(SwitchState(requested)))
    assert read_record(data) == (None if current is None else _at(SwitchState(current)))


@pytest.mark.parametrize(
    "change",
    [
        {"instance": uuid4()},
        {"operation": uuid4()},
        {"release": ReleasePin("dvt-1.27.0", "sha256:" + "c" * 64)},
        {"from_": SwitchInstaller(_SOURCE, "1.25.1", 1)},
        {"to": SwitchInstaller(_TARGET, "1.26.0", 2)},
    ],
)
def test_record_identity_cannot_change(data, change):
    write_record(data, _at(SwitchState.SWITCHING))
    for state in (SwitchState.SWITCHING, SwitchState.SWITCHED):
        with pytest.raises(SwitchRecordConflict):
            write_record(data, replace(_at(state), **change))
    assert read_record(data) == _at(SwitchState.SWITCHING)


def test_record_outcome_is_set_once_when_returning(data):
    with pytest.raises(ValueError):
        _record(SwitchState.SWITCHING, _BLOCKED)
    with pytest.raises(ValueError):
        _record(SwitchState.RETURNING, None)
    with pytest.raises(ValueError):
        SwitchOutcome("failed", None)
    with pytest.raises(ValueError):
        SwitchOutcome("blocked", "installer_too_new")

    write_record(data, _at(SwitchState.SWITCHING))
    write_record(data, _at(SwitchState.RETURNING, _BLOCKED))
    with pytest.raises(SwitchRecordConflict):
        write_record(data, _at(SwitchState.RETURNING, _CANCELLED))
    with pytest.raises(SwitchRecordConflict):
        write_record(data, _at(SwitchState.RETURNED, _CANCELLED))
    write_record(data, _at(SwitchState.RETURNED, _BLOCKED))
    assert read_record(data).outcome == _BLOCKED


def test_frozen_reasons_are_failure_reasons():
    assert {reason.value for reason in FailureReason} >= FROZEN_REASONS


def _raw_record(data: Path, value: object) -> None:
    _write(
        data / ".bootstrap/installer-switch/switch.json",
        value if isinstance(value, bytes) else json.dumps(value).encode(),
    )


def _encoded(**changes) -> dict:
    value = {
        "format": 1,
        "instance": str(_INSTANCE),
        "operation": str(_OPERATION),
        "release": {"release_id": "dvt-1.26.0", "manifest_digest": "sha256:" + "c" * 64},
        "from": {"image": _SOURCE, "version": "1.25.0", "kernel": 1},
        "to": {"image": _TARGET, "version": "1.26.0", "kernel": 1},
        "state": "switched",
        "outcome": None,
    }
    value.update(changes)
    return value


def test_record_reader_ignores_unknown_keys_at_every_level(data):
    value = _encoded(later=True, outcome=None)
    for key in ("release", "from", "to"):
        value[key] = {**value[key], "later": [1]}
    _raw_record(data, value)
    assert read_record(data) == _at(SwitchState.SWITCHED)

    _raw_record(
        data, _encoded(state="returning", outcome={"result": "retry", "reason": None, "later": {}})
    )
    assert read_record(data).outcome == SwitchOutcome("retry", None)


@pytest.mark.parametrize(
    "content",
    [
        b"{not json",
        b'{"format":1,"format":1}',
        json.dumps(_encoded(format=2)).encode(),
        json.dumps(_encoded(format=True)).encode(),
        json.dumps(_encoded(instance=str(_INSTANCE).upper())).encode(),
        json.dumps(_encoded(operation="00000000-0000-0000-0000-000000000000")).encode(),
        json.dumps(_encoded(state="committed")).encode(),
        json.dumps(_encoded(outcome={"result": "retry", "reason": None})).encode(),
        json.dumps(_encoded(release={"release_id": "dvt-1.26.0"})).encode(),
        json.dumps(_encoded(to={"image": "dvt:latest", "version": "1.26.0", "kernel": 1})).encode(),
        json.dumps(_encoded(to={"image": _TARGET, "version": "latest", "kernel": 1})).encode(),
        json.dumps(_encoded(to={"image": _TARGET, "version": "1.26.0", "kernel": True})).encode(),
        json.dumps([1]).encode(),
    ],
)
def test_unreadable_record_raises_and_blocks_writes(data, content):
    _raw_record(data, content)
    with pytest.raises(UnreadableSwitchRecord):
        read_record(data)
    with pytest.raises(UnreadableSwitchRecord):
        switched_installer(data)
    with pytest.raises(UnreadableSwitchRecord):
        write_record(data, _at(SwitchState.SWITCHING))


def test_record_with_open_permissions_or_link_is_unreadable(data):
    write_record(data, _at(SwitchState.SWITCHING))
    path = data / ".bootstrap/installer-switch/switch.json"
    path.chmod(0o644)
    with pytest.raises(UnreadableSwitchRecord):
        read_record(data)
    path.chmod(0o600)
    path.rename(path.with_name("elsewhere.json"))
    path.symlink_to("elsewhere.json")
    with pytest.raises(UnreadableSwitchRecord):
        read_record(data)


def test_switched_installer_names_the_target_only_while_switched(data):
    assert switched_installer(data) is None
    write_record(data, _at(SwitchState.SWITCHING))
    assert switched_installer(data) is None
    write_record(data, _at(SwitchState.SWITCHED))
    assert switched_installer(data) == _TARGET
    write_record(data, _at(SwitchState.RETURNING))
    assert switched_installer(data) is None


def test_support_copy_and_archive_keep_the_newest_history(data):
    control = data / ".bootstrap"
    history = control / "installer-history"
    history.mkdir(mode=0o700)
    for age in range(12):
        entry = history / str(uuid4())
        entry.mkdir(mode=0o700)
        os.utime(entry, (1_000_000 + age, 1_000_000 + age))
    newest_old = sorted(history.iterdir(), key=lambda path: path.stat().st_mtime)[-9:]

    write_record(data, _at(SwitchState.SWITCHING))
    take_snapshot(data, _OPERATION)
    _change_journal(data)
    expected = _dump(_journal(data))
    assert support_copy(data, _OPERATION) == "backup"
    write_record(data, _at(SwitchState.RETURNING))
    archive(data)

    entry = history / str(_OPERATION)
    assert _dump(entry / "journal.sqlite3") == expected
    assert json.loads((entry / "switch.json").read_bytes())["state"] == "returning"
    assert stat.S_IMODE((entry / "journal.sqlite3").stat().st_mode) == 0o600
    assert not (control / "installer-switch").exists()
    assert read_record(data) is None
    assert set(history.iterdir()) == {entry, *newest_old}
    assert len(list(history.iterdir())) == HISTORY_KEEP

    archive(data)
    assert set(history.iterdir()) == {entry, *newest_old}


def test_archive_drops_partial_snapshots_and_keeps_other_switch_files(data):
    switch = data / ".bootstrap/installer-switch"
    write_record(data, _at(SwitchState.SWITCHING))
    take_snapshot(data, _OPERATION)
    _write(switch / "snapshot.tmp-crashed" / "index.json", b"{}")
    _write(switch / "manager.compose.json", b"{}")
    _write(switch / "later-installer.json", b"{}")
    archive(data)
    assert sorted(path.name for path in switch.iterdir()) == ["later-installer.json"]


def test_archive_removes_the_switch_directory_with_the_manager_compose(data):
    write_record(data, _at(SwitchState.SWITCHING))
    take_snapshot(data, _OPERATION)
    _write(data / ".bootstrap/installer-switch/manager.compose.json", b"{}")
    archive(data)
    assert not (data / ".bootstrap/installer-switch").exists()


def test_support_copy_falls_back_to_a_file_copy_and_never_raises(data):
    journal = _journal(data)
    journal.write_bytes(b"not a database")
    operation = uuid4()
    assert support_copy(data, operation) == "file"
    copy = data / ".bootstrap/installer-history" / str(operation) / "journal.sqlite3"
    assert copy.read_bytes() == b"not a database"

    journal.unlink()
    assert support_copy(data, uuid4()) == "none"
