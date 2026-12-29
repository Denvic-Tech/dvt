from __future__ import annotations

import ast
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from services.installation_manager import host_bootstrap
from services.installation_manager.domain.operation_state import ReleasePin
from services.installation_manager.infrastructure.installer_snapshot import (
    SwitchInstaller,
    SwitchOutcome,
    SwitchRecord,
    SwitchState,
    write_record,
)

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux file modes and links"
)

SOURCE = "registry.example.com/dvt/installation-manager@sha256:" + "1" * 64
TARGET = "registry.example.com/dvt/installation-manager@sha256:" + "2" * 64
RESTORE = "registry.example.com/dvt/installation-manager@sha256:" + "3" * 64
SCRIPT = Path(host_bootstrap.__file__)
INFO = '{"format":1,"version":"1.25.0","kernels":[1],"journal_formats":[1]}\n'


@pytest.fixture
def data(tmp_path):
    data = tmp_path / "dvt"
    data.mkdir(mode=0o700)
    (data / host_bootstrap.CONTROL).mkdir(mode=0o700)
    return data


def _config(data: Path, **changes) -> dict:
    return {
        "version": 1, "instance": str(uuid4()), "data": str(data), "project": "fixture",
        "address": "127.0.0.1", "port": 8888, "public_url": "http://fixture.invalid",
        "manager": SOURCE, "candidate": SOURCE, "executor": SOURCE,
        "temporary": str(data / "tmp"), "backup": str(data / "backup"), **changes,
    }


def _record(config: dict, operation=None) -> SwitchRecord:
    return SwitchRecord(
        instance=config["instance"], operation=operation or uuid4(),
        release=ReleasePin("dvt-1.26.0", "sha256:" + "a" * 64),
        from_=SwitchInstaller(SOURCE, "1.25.0", 1),
        to=SwitchInstaller(TARGET, "1.26.0", 1),
        state=SwitchState.SWITCHING,
    )


def _raw_record(data: Path, content: bytes) -> Path:
    folder = data / host_bootstrap.CONTROL / "installer-switch"
    folder.mkdir(mode=0o700, exist_ok=True)
    host_bootstrap.atomic_write(folder / "switch.json", content)
    return folder / "switch.json"


def _encoded(record: SwitchRecord, **changes) -> bytes:
    value = {
        "format": 1, "instance": str(record.instance), "operation": str(record.operation),
        "release": {"release_id": "dvt-1.26.0", "manifest_digest": "sha256:" + "a" * 64},
        "from": {"image": SOURCE, "version": "1.25.0", "kernel": 1},
        "to": {"image": TARGET, "version": "1.26.0", "kernel": 1},
        "state": "switching", "outcome": None, **changes,
    }
    return json.dumps(value).encode()


def _unreadable_journal(data: Path) -> None:
    state = data / host_bootstrap.STATE
    state.mkdir(mode=0o700)
    host_bootstrap.atomic_write(state / "journal.sqlite3", b"not a journal")


@pytest.fixture
def host(monkeypatch):
    calls = []
    monkeypatch.setattr(host_bootstrap, "launch", lambda _config, op: calls.append(("launch", op)))
    monkeypatch.setattr(host_bootstrap, "init_container", lambda _config, action: calls.append(action))
    monkeypatch.setattr(host_bootstrap, "start_verified_manager", lambda _: calls.append("manager"))
    return calls


@pytest.mark.parametrize("contained", [True, False])
@pytest.mark.parametrize(
    "case",
    ["active", "record", "unreadable_record", "unreadable_journal", "unreadable_journal_record",
     "intent", "nothing"],
)
def test_resume_starts_the_executor_of_an_open_operation_or_switch_before_any_manager(
    data, host, monkeypatch, case, contained,
):
    config = _config(data)
    active, switched = str(uuid4()), uuid4()
    if case == "active":
        monkeypatch.setattr(host_bootstrap, "active_id", lambda _: active)
        write_record(data, _record(config, switched))  # The active operation comes first.
    if case in ("record", "unreadable_journal_record"):
        write_record(data, _record(config, switched))
    if case == "unreadable_record":
        _raw_record(data, b"{not json")
    if case.startswith("unreadable_journal"):
        _unreadable_journal(data)
    if case in ("intent", "unreadable_record"):
        host_bootstrap.atomic_write(data / host_bootstrap.CONTROL / "install-intent.json", b"{}")

    code = host_bootstrap.resume_host(config, contained=contained)

    manager = ["manager"] if contained else []
    assert (host, code) == {
        "active": ([("launch", active)], 0),
        "record": ([("launch", str(switched))], 0),
        "unreadable_record": (manager, 1),
        "unreadable_journal": (manager, 1),
        "unreadable_journal_record": ([("launch", str(switched))], 1),
        "intent": (["candidate-init", "manager"] if contained else [], 0),
        "nothing": (manager, 0),
    }[case]


def test_record_reader_accepts_every_record_the_snapshot_module_writes(data):
    config = _config(data)
    record = _record(config)
    for state, outcome in (
        (SwitchState.SWITCHING, None),
        (SwitchState.SWITCHED, None),
        (SwitchState.RETURNING, SwitchOutcome("blocked", "manager_unavailable")),
        (SwitchState.RETURNED, SwitchOutcome("blocked", "manager_unavailable")),
    ):
        record = replace(record, state=state, outcome=outcome)
        write_record(data, record)
        assert host_bootstrap.switch_operation(data) == str(record.operation)
    _raw_record(data, _encoded(record, later={"nested": [1]}, state="returned"))
    assert host_bootstrap.switch_operation(data) == str(record.operation)


@pytest.mark.parametrize(
    "damage",
    ["json", "duplicate", "format", "format_bool", "operation_case", "operation_zero",
     "not_object", "too_large", "file_mode", "directory_mode", "link"],
)
def test_record_reader_refuses_what_the_snapshot_module_cannot_read(data, damage):
    record = _record(_config(data))
    content = {
        "json": b"{not json",
        "duplicate": b'{"format":1,"format":1,"operation":"%s"}' % str(record.operation).encode(),
        "format": _encoded(record, format=2),
        "format_bool": _encoded(record, format=True),
        "operation_case": _encoded(record, operation=str(record.operation).upper()),
        "operation_zero": _encoded(record, operation="00000000-0000-0000-0000-000000000000"),
        "not_object": b"[1]",
        "too_large": _encoded(record, padding="x" * 64 * 1024),
    }.get(damage, _encoded(record))
    path = _raw_record(data, content)
    if damage == "file_mode":
        path.chmod(0o644)
    if damage == "directory_mode":
        path.parent.chmod(0o755)
    if damage == "link":
        path.rename(path.with_name("elsewhere.json"))
        path.symlink_to("elsewhere.json")
    with pytest.raises((OSError, ValueError)):
        host_bootstrap.switch_operation(data)


def test_no_record_reads_as_none(data):
    assert host_bootstrap.switch_operation(data) is None


def test_script_runs_under_python_3_9_with_the_standard_library_only():
    source = SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(source, feature_version=(3, 9))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            modules.add(node.module.split(".")[0])
    assert modules <= set(sys.stdlib_module_names)
    # A saved copy runs alone, outside the package.
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--help"], capture_output=True, check=False, timeout=60,
    )
    assert result.returncode == 0


def _main(monkeypatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["host_bootstrap.py", *argv])
    return host_bootstrap.main()


@pytest.fixture
def root(monkeypatch):
    """Run main as root on a test-user tree: the ownership checks accept the test user."""
    monkeypatch.setattr(host_bootstrap.os, "geteuid", lambda: 0)
    monkeypatch.setattr(host_bootstrap.os, "umask", lambda _mask: 0o022)
    monkeypatch.setattr(host_bootstrap, "safe_path", Path)
    monkeypatch.setattr(
        host_bootstrap, "load_host",
        lambda path: json.loads((path / host_bootstrap.CONTROL / "host.json").read_bytes()),
    )


@pytest.mark.parametrize(
    ("argv", "contained"),
    [
        # The saved host-launch.sh and the Python unit.
        (("resume", "--contained", "--dir", "{data}", "--non-interactive"), True),
        (("resume", "--dir", "{data}"), False),
    ],
)
def test_resume_command_line_returns_the_resume_exit_code(data, root, monkeypatch, argv, contained):
    config = _config(data)
    host_bootstrap.atomic_write(data / host_bootstrap.CONTROL / "host.json", json.dumps(config).encode())
    seen = []

    def resume_host(saved, *, contained):
        seen.append((saved, contained))
        return 1

    monkeypatch.setattr(host_bootstrap, "resume_host", resume_host)
    assert _main(monkeypatch, *(item.format(data=data) for item in argv)) == 1
    assert seen == [(config, contained)]


@pytest.fixture
def restore(data, root, monkeypatch):
    """A host with an active restore operation whose recovery data is prepared."""
    operation = str(uuid4())
    config = _config(data)
    control = data / host_bootstrap.CONTROL
    host_bootstrap.atomic_write(control / "host.json", json.dumps(config).encode())
    marker = data / host_bootstrap.STATE / "artifacts" / "staging" / operation
    marker.mkdir(parents=True)
    (marker / "restored-data.json").write_bytes(b"{}")
    monkeypatch.setattr(host_bootstrap, "active_id", lambda _: operation)
    monkeypatch.setattr(host_bootstrap, "check_image", lambda _image: "sha256:" + "f" * 64)
    calls = []
    monkeypatch.setattr(
        host_bootstrap, "launch", lambda saved, op, action: calls.append((saved, op, action)),
    )
    monkeypatch.setattr(host_bootstrap, "install_unit", lambda *_: calls.append("unit"))
    return SimpleNamespace(
        config=config,
        operation=operation,
        calls=calls,
        argv=lambda *extra: (
            "restore-start", *extra, "--dir", str(data), "--operation-id", operation,
        ),
        host=(control / "host.json").read_bytes,
    )


@pytest.mark.parametrize("contained", [True, False])
def test_restore_start_installs_the_unit_only_on_the_host(restore, monkeypatch, contained):
    extra = ("--contained", "--non-interactive") if contained else ()
    assert _main(monkeypatch, *restore.argv(*extra)) == 0
    launch = (restore.config, restore.operation, "candidate-restore-start")
    assert restore.calls == ([launch] if contained else ["unit", launch])


def test_restore_start_saves_a_supported_executor_before_launching_it(restore, monkeypatch):
    commands = []

    def docker(*args, **_kwargs):
        commands.append(args)
        return subprocess.CompletedProcess(args, 0, INFO, "")

    monkeypatch.setattr(host_bootstrap, "docker", docker)
    assert _main(monkeypatch, *restore.argv("--executor", RESTORE)) == 0

    saved = {**restore.config, "executor": RESTORE}
    assert json.loads(restore.host()) == saved
    assert list(json.loads(restore.host())) == list(restore.config)
    (command,) = commands
    assert command[:2] == ("run", "--rm") and command[-2:] == (RESTORE, "installer-info")
    assert "none" in command
    launch = (saved, restore.operation, "candidate-restore-start")
    assert restore.calls == ["unit", launch]


@pytest.mark.parametrize(
    "output",
    [
        '{"format":1,"version":"1.25.0","kernels":[2],"journal_formats":[1]}\n',
        '{"format":1,"version":"1.25.0","kernels":[1],"journal_formats":[2]}\n',
        '{"format":1,"version":"1.25.0","kernels":[true],"journal_formats":[1]}\n',
        '{"format":2,"version":"1.25.0","kernels":[1],"journal_formats":[1]}\n',
        INFO + INFO,
        "Usage: python -m services.installation_manager\n",
        "",
        None,
    ],
)
def test_restore_start_refuses_an_unsupported_executor_and_keeps_the_host_file(
    restore, monkeypatch, output,
):
    def docker(*args, **_kwargs):
        if output is None:  # An image without the action exits with an error.
            raise subprocess.CalledProcessError(2, ["docker"])
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(host_bootstrap, "docker", docker)
    before = restore.host()
    assert _main(monkeypatch, *restore.argv("--executor", RESTORE)) == 1
    assert restore.host() == before
    assert restore.calls == []


def test_restore_start_refused_unit_keeps_the_host_file(restore, monkeypatch):
    def refuse(*_args):
        raise ValueError("A different resume service already owns this project")

    monkeypatch.setattr(
        host_bootstrap, "docker", lambda *args, **_: subprocess.CompletedProcess(args, 0, INFO, ""),
    )
    monkeypatch.setattr(host_bootstrap, "install_unit", refuse)
    before = restore.host()
    assert _main(monkeypatch, *restore.argv("--executor", RESTORE)) == 1
    assert restore.host() == before
    assert restore.calls == []


@pytest.fixture
def unit_host(data, monkeypatch, tmp_path):
    units = tmp_path / "units"
    units.mkdir()
    monkeypatch.setattr(host_bootstrap, "UNIT_DIR", units)
    systemctl = []
    monkeypatch.setattr(host_bootstrap, "command", lambda args, **_: systemctl.append(args))
    script = data / host_bootstrap.CONTROL / "host_bootstrap.py"
    host_bootstrap.atomic_write(script, b"# the saved script\n")
    return _config(data), units / "dvt-bootstrap-fixture.service", script, systemctl


def test_install_unit_writes_the_script_and_the_python_unit(data, unit_host):
    config, unit, script, systemctl = unit_host
    host_bootstrap.install_unit(data, config)
    assert script.read_bytes() == SCRIPT.read_bytes()
    assert f"{script} resume --dir {data}" in unit.read_text()
    assert [args[:2] for args in systemctl] == [
        ["systemctl", "daemon-reload"], ["systemctl", "enable"],
    ]


@pytest.mark.parametrize("conflict", ["shell_unit", "launch_digest"])
def test_install_unit_refuses_before_the_saved_script_changes(data, unit_host, conflict):
    config, unit, script, systemctl = unit_host
    if conflict == "shell_unit":
        unit.write_bytes(b"ExecStart=/bin/sh host-launch.sh resume /var/lib/dvt\n")
    else:
        host_bootstrap.atomic_write(script.with_name(host_bootstrap.LAUNCH_DIGEST), b"0" * 64)
    units = {path.name: path.read_bytes() for path in unit.parent.iterdir()}
    with pytest.raises(ValueError):
        host_bootstrap.install_unit(data, config)
    assert script.read_bytes() == b"# the saved script\n"
    assert {path.name: path.read_bytes() for path in unit.parent.iterdir()} == units
    assert systemctl == []


def test_installation_zone_detected_outside_container(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("DVT_INITIAL_TIME_ZONE", "Europe/Moscow")
    monkeypatch.setenv("DVT_INITIAL_TIME_ZONE_SOURCE", "host")
    assert host_bootstrap.initial_time_zone() == {
        "initial_time_zone": "Europe/Moscow",
        "initial_time_zone_source": "host",
    }
    monkeypatch.setenv("DVT_INITIAL_TIME_ZONE", "../etc/localtime")
    assert not host_bootstrap.initial_time_zone()
    monkeypatch.setenv("DVT_INITIAL_TIME_ZONE_SOURCE", "explicit")
    with pytest.raises(ValueError, match="IANA"):
        host_bootstrap.initial_time_zone()
