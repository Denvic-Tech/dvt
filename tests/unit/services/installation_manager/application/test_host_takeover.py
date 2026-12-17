from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from tests.unit.services.installation_manager.application.test_installer_step import (
    _TO_SUCCESS,
    SOURCE,
    TARGET,
    _advance,
    _build,
    _commit,
    _run,
    _switched,
    _write,
)

from services.installation_manager import candidate_main, host_bootstrap
from services.installation_manager.application import host_takeover, installer_step
from services.installation_manager.application.host_takeover import (
    Caller,
    HostFiles,
    HostFilesState,
    after_executor,
    manager_pass,
    manager_start,
    take_over,
)
from services.installation_manager.domain.operation_state import (
    Checkpoint,
    CheckpointOutcome,
    FailureReason,
    OperationKind,
    OperationRequest,
    OperationStage,
    ReleasePin,
)
from services.installation_manager.domain.release_manifest import canonical_json
from services.installation_manager.infrastructure import host_files
from services.installation_manager.infrastructure.installer_snapshot import (
    SwitchInstaller,
    SwitchRecord,
    SwitchState,
    write_record,
)
from services.installation_manager.infrastructure.operation_files import executor_lock

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux file modes and locks"
)

FIRST = "registry.example.com/dvt/installation-manager@sha256:" + "f" * 64
FIRST_SCRIPT = b"# The launcher of the first installation.\n"
SCRIPT = host_files.own_bootstrap()


def _conf(image: str) -> bytes:
    return b"dvt\n" + image.encode() + b"\n/var/lib/docker\n\n8888\n"


def _launcher_files(host) -> None:
    """The files the public launcher saved at the first installation, naming its installer."""
    saved = json.loads((host.control / "host.json").read_bytes())
    _write(host.control / "host.json", json.dumps({
        **saved, "manager": FIRST, "candidate": FIRST,
        **({"executor": FIRST} if saved["executor"] == SOURCE else {}),
    }).encode())
    _write(host.control / "launch-host.conf", _conf(FIRST))
    _write(host.control / "host_bootstrap.py", FIRST_SCRIPT)
    _write(host.control / "launch-bootstrap.sha256", hashlib.sha256(FIRST_SCRIPT).hexdigest().encode())
    host_bootstrap.atomic_write(host.control / "host-launch.sh", b"#!/bin/sh\n", 0o700)


def _files(host) -> dict[str, bytes]:
    return {
        path.name: path.read_bytes()
        for path in sorted(host.control.iterdir())
        if path.is_file() and not path.name.endswith(".lock")
    }


def _refreshed(host, image: str) -> dict[str, bytes]:
    saved = json.loads((host.control / "host.json").read_bytes())
    return {
        "host.json": json.dumps(
            {**saved, "executor": image, "manager": image, "candidate": image}
        ).encode(),
        "launch-host.conf": _conf(image),
        "host_bootstrap.py": SCRIPT,
        "launch-bootstrap.sha256": hashlib.sha256(SCRIPT).hexdigest().encode(),
    }


def _executor_container(host, monkeypatch, image: str | None) -> None:
    """Answer the executor's question for the image of its own container."""
    fake = host.docker

    def docker(*args, check=True, timeout=None):
        if args[:4] == ("container", "inspect", "--format", "{{.Config.Image}}"):
            assert args[4] == fake.executor_name
            code = 0 if image else 1
            if check and code:
                raise subprocess.CalledProcessError(code, args)
            return SimpleNamespace(returncode=code, stdout=f"{image}\n" if image else "", stderr="")
        return fake(*args, check=check, timeout=timeout)

    monkeypatch.setattr(host_bootstrap, "docker", docker)


def _writes(monkeypatch, events: list) -> None:
    original = host_files.atomic_write

    def spy(path, content, mode=0o600):
        events.append(("write", path.name))
        original(path, content, mode)

    monkeypatch.setattr(host_files, "atomic_write", spy)


@pytest.fixture
def host(tmp_path, monkeypatch):
    return _build(tmp_path, monkeypatch, TARGET)


@pytest.fixture
def idle(host):
    """A host whose update succeeded in its own installer, with the first launcher's files."""
    _advance(host, OperationStage.INSTALLER, *_TO_SUCCESS)
    _launcher_files(host)
    return host


def _state(result: HostFiles) -> tuple[HostFilesState, str | None]:
    return result.state, result.reason


# Conditions


def test_take_over_refreshes_the_files_when_nothing_runs(idle, monkeypatch):
    expected = {**_files(idle), **_refreshed(idle, SOURCE)}
    assert _state(take_over(idle.config, idle.store, caller=Caller.MANAGER)) == (
        HostFilesState.CURRENT, None,
    )
    assert _files(idle) == expected
    events: list = []
    _writes(monkeypatch, events)
    assert _state(take_over(idle.config, idle.store, caller=Caller.MANAGER)) == (
        HostFilesState.CURRENT, None,
    )
    assert events == []


def _wizard(host, _locks):
    host.config["wizard_temporary"] = True


def _not_committed(host, _locks):
    (host.control / "current-release.json").unlink()


def _other_instance(host, _locks):
    current = json.loads((host.control / "current-release.json").read_bytes())
    _write(host.control / "current-release.json", canonical_json({**current, "instance": str(uuid4())}))


def _record(host, state=SwitchState.SWITCHING, operation=None):
    record = SwitchRecord(
        instance=host.config["instance"], operation=operation or uuid4(),
        release=ReleasePin("dvt-1.26.0", "sha256:" + "a" * 64),
        from_=SwitchInstaller(SOURCE, "1.25.0", 1), to=SwitchInstaller(TARGET, "1.26.0", 1),
        state=SwitchState.SWITCHING,
    )
    write_record(host.data, record)
    if state is not SwitchState.SWITCHING:
        record = replace(record, state=state)
        write_record(host.data, record)
    return record


def _switch_open(host, _locks):
    _record(host)


def _unreadable_record(host, _locks):
    (host.control / "installer-switch").mkdir(mode=0o700)
    _write(host.control / "installer-switch" / "switch.json", b"{not json")


def _active(host, _locks):
    host.store.admit(
        OperationRequest(OperationKind.UPDATE, ReleasePin("dvt-1.27.0", "sha256:" + "e" * 64)),
        idempotency_key="next",
    )


def _executor_lock(host, locks):
    locks.enter_context(executor_lock(host.data / host_bootstrap.STATE / "executor.lock"))


def _executor_running(host, _locks):
    host.docker.executor_running = True


def _admission_busy(host, locks):
    locks.enter_context(executor_lock(host.control / "operator-admission.lock"))


def _other_pointer(host, _locks):
    _write(host.control / "current-manager", TARGET.encode())


def _no_manager(host, _locks):
    host.docker.manager = None


def _other_manager(host, _locks):
    host.docker.local[TARGET] = "id-target"
    host.docker.start(TARGET)


def _docker_unavailable(_host, locks):
    def unavailable(*_args, **_kwargs):
        raise FileNotFoundError("docker")

    locks.enter_context(pytest.MonkeyPatch.context()).setattr(host_bootstrap, "docker", unavailable)


def _invalid_conf(host, _locks):
    _write(host.control / "launch-host.conf", b"dvt\n")


@pytest.mark.parametrize(("change", "expected"), [
    (_wizard, (HostFilesState.NOT_APPLICABLE, None)),
    (_not_committed, (HostFilesState.NOT_APPLICABLE, None)),
    (_other_instance, (HostFilesState.NOT_APPLICABLE, None)),
    (_switch_open, (HostFilesState.WAITING, "switch_open")),
    (_unreadable_record, (HostFilesState.FAILED, "switch_unreadable")),
    (_active, (HostFilesState.WAITING, "operation_active")),
    (_executor_lock, (HostFilesState.WAITING, "executor_running")),
    (_executor_running, (HostFilesState.WAITING, "executor_running")),
    (_admission_busy, (HostFilesState.WAITING, "busy")),
    (_other_pointer, (HostFilesState.FAILED, "manager_mismatch")),
    (_no_manager, (HostFilesState.FAILED, "manager_mismatch")),
    (_other_manager, (HostFilesState.FAILED, "manager_mismatch")),
    (_docker_unavailable, (HostFilesState.FAILED, "manager_mismatch")),
    (_invalid_conf, (HostFilesState.FAILED, "launch_config_invalid")),
])
def test_each_condition_blocks_the_take_over_with_nothing_changed(
    idle, monkeypatch, change, expected,
):
    events: list = []
    _writes(monkeypatch, events)
    with ExitStack() as locks:
        change(idle, locks)
        before = _files(idle)
        assert _state(take_over(idle.config, idle.store, caller=Caller.MANAGER)) == expected
    assert events == []
    assert _files(idle) == before


def test_admission_already_holds_its_lock(idle):
    with executor_lock(idle.control / "operator-admission.lock"):
        result = take_over(idle.config, idle.store, caller=Caller.ADMISSION)
    assert result.state is HostFilesState.CURRENT
    assert _files(idle)["launch-host.conf"] == _conf(SOURCE)


def test_conditions_are_checked_again_under_the_locks(idle, monkeypatch):
    original = host_takeover._launch_lock

    @contextmanager
    def lock(config):
        with original(config):
            # A switch starts while the take-over waited for launch.lock.
            _record(idle)
            yield

    monkeypatch.setattr(host_takeover, "_launch_lock", lock)
    before = _files(idle)
    assert _state(take_over(idle.config, idle.store, caller=Caller.MANAGER)) == (
        HostFilesState.WAITING, "switch_open",
    )
    assert _files(idle) == before


@pytest.mark.parametrize(("image", "expected"), [
    (SOURCE, (HostFilesState.CURRENT, None)),
    (TARGET, (HostFilesState.FAILED, "manager_mismatch")),
    (None, (HostFilesState.FAILED, "manager_mismatch")),
])
def test_the_executor_must_run_the_committed_installer(idle, monkeypatch, image, expected):
    _executor_container(idle, monkeypatch, image)
    before = _files(idle)
    assert _state(take_over(idle.config, idle.store, caller=Caller.EXECUTOR)) == expected
    if expected[0] is HostFilesState.CURRENT:
        assert _files(idle) == {**before, **_refreshed(idle, SOURCE)}
    else:
        assert _files(idle) == before


# C2: after the executor


def _quiet_executor(monkeypatch) -> list:
    calls = []
    monkeypatch.setattr(candidate_main, "execute", lambda *_: calls.append("execute"))
    return calls


def test_executor_archives_the_committed_switch_before_the_first_host_file_write(
    host, monkeypatch,
):
    _launcher_files(host)
    _switched(host)
    host.me["version"] = "1.26.0"
    _advance(host, *_TO_SUCCESS)
    _commit(host, TARGET)
    _executor_container(host, monkeypatch, TARGET)
    events: list = []
    original_archive = installer_step.archive

    def archive(data):
        events.append(("archive",))
        original_archive(data)

    monkeypatch.setattr(installer_step, "archive", archive)
    _writes(monkeypatch, events)
    _quiet_executor(monkeypatch)
    expected = {**_files(host), **_refreshed(host, TARGET)}

    _run(host, monkeypatch, "candidate-executor", host.operation.id)

    assert events == [
        ("archive",), ("write", "host.json"), ("write", "launch-host.conf"),
        ("write", "host_bootstrap.py"), ("write", "launch-bootstrap.sha256"),
    ]
    assert _files(host) == expected


def test_executor_leaves_the_files_after_a_middle_route_step(host, monkeypatch):
    following = ReleasePin("dvt-1.27.0", "sha256:" + "e" * 64)
    host.store.attach_route(host.operation.id, (following,), host.operation.request.config_id)
    _advance(host, OperationStage.INSTALLER, *_TO_SUCCESS)
    assert host.store.active() is not None
    _launcher_files(host)
    _executor_container(host, monkeypatch, SOURCE)
    calls = _quiet_executor(monkeypatch)
    before = _files(host)

    _run(host, monkeypatch, "candidate-executor", host.operation.id)

    assert calls == ["execute"]
    assert _files(host) == before


def test_executor_that_handed_the_operation_over_does_not_take_over(host, monkeypatch):
    _launcher_files(host)
    _switched(host)
    taken = []
    monkeypatch.setattr(candidate_main, "after_executor", lambda *_: taken.append(1))
    _quiet_executor(monkeypatch)

    _run(host, monkeypatch, "candidate-executor", host.operation.id)

    assert taken == []
    assert _files(host)["launch-host.conf"] == _conf(FIRST)


def test_executor_of_another_installer_leaves_the_files(idle, monkeypatch):
    _executor_container(idle, monkeypatch, TARGET)
    _quiet_executor(monkeypatch)
    before = _files(idle)
    _run(idle, monkeypatch, "candidate-executor", idle.operation.id)
    assert _files(idle) == before


def test_after_executor_never_raises(idle, monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(host_takeover, "take_over", broken)
    after_executor(idle.config, idle.store)


# C3: the manager's pass


def test_manager_pass_only_compares_while_the_files_are_current(idle, monkeypatch):
    first = manager_pass(idle.config, idle.store, None)
    assert first.state is HostFilesState.CURRENT

    def no_docker(*args, **_kwargs):
        raise AssertionError(f"Docker was asked: {args}")

    monkeypatch.setattr(host_bootstrap, "docker", no_docker)
    again = manager_pass(idle.config, idle.store, first)
    assert again.state is HostFilesState.CURRENT and again.checked_at >= first.checked_at
    assert host_takeover.next_delay(again) == host_takeover.IDLE_SECONDS

    # A drift is taken over.
    monkeypatch.setattr(host_bootstrap, "docker", idle.docker)
    _write(idle.control / "launch-host.conf", _conf(FIRST))
    assert manager_pass(idle.config, idle.store, again).state is HostFilesState.CURRENT
    assert _files(idle)["launch-host.conf"] == _conf(SOURCE)

    waiting = manager_pass(idle.config, idle.store, HostFiles(
        HostFilesState.WAITING, "busy", first.checked_at,
    ))
    assert waiting.state is HostFilesState.CURRENT
    assert host_takeover.next_delay(None) == host_takeover.RETRY_SECONDS


# C6: the manager resumes at its own start


def _retryable(host, _locks):
    with host.store.claim(host.operation.id) as owner:
        owner.checkpoint(Checkpoint(OperationStage.INSTALLER))
        owner.checkpoint(Checkpoint(
            OperationStage.INSTALLER, CheckpointOutcome.RETRYABLE_ERROR,
            FailureReason.MANAGER_UNAVAILABLE,
        ))


def _finished_with_record(host, _locks):
    _advance(host, OperationStage.INSTALLER, *_TO_SUCCESS)
    return _record(host, SwitchState.SWITCHED, host.operation.id)


def _finished(host, _locks):
    _advance(host, OperationStage.INSTALLER, *_TO_SUCCESS)


def _nothing(_host, _locks):
    return None


@pytest.mark.parametrize(("change", "launched"), [
    (_nothing, "active"),
    (_retryable, None),
    (_executor_running, None),
    (_executor_lock, None),
    (_wizard, None),
    (_finished_with_record, "record"),
    (_finished, None),
])
def test_manager_start_launches_what_a_boot_would(host, monkeypatch, change, launched):
    calls = []
    monkeypatch.setattr(host_bootstrap, "launch", lambda _config, op: calls.append(op))
    with ExitStack() as locks:
        record = change(host, locks)
        manager_start(host.config, host.store)
    expected = {
        "active": [str(host.operation.id)],
        "record": [str(record.operation)] if record else None,
        None: [],
    }[launched]
    assert calls == expected


def test_manager_start_logs_a_launch_failure(host, monkeypatch):
    def refused(_config, _operation):
        raise RuntimeError("The executor name belongs to a different container")

    monkeypatch.setattr(host_bootstrap, "launch", refused)
    manager_start(host.config, host.store)
