from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from packaging.version import Version
from tests.data.installation_manager.verified_staging.fixtures import (
    ROOT,
    make_compose,
    make_manifest,
    sign_manifest,
)

from services.installation_manager import candidate_executor, candidate_main, host_bootstrap
from services.installation_manager.application import installer_step
from services.installation_manager.application.installer_step import (
    InstallerSwitchError,
    Settle,
    end_before_migration,
    force_return,
    forward,
    settle_files,
    settle_journal,
)
from services.installation_manager.domain.operation_state import (
    ArtifactKind,
    Checkpoint,
    CheckpointOutcome,
    FailureReason,
    InstanceIdentity,
    Observation,
    OperationKind,
    OperationRequest,
    OperationStage,
)
from services.installation_manager.domain.release_manifest import StagingError, canonical_json
from services.installation_manager.infrastructure.catalog_files import write_selected_manifest
from services.installation_manager.infrastructure.installer_snapshot import (
    SwitchOutcome,
    SwitchState,
    read_record,
)
from services.installation_manager.infrastructure.operation_files import executor_lock
from services.installation_manager.infrastructure.operation_store import OperationStore
from services.installation_manager.infrastructure.staging_artifacts import (
    artifact_directory,
    write_artifact,
)

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux file modes and locks"
)

SOURCE = "registry.example.com/dvt/installation-manager@sha256:" + "a" * 64
TARGET = "registry.example.com/dvt/installation-manager@sha256:" + "b" * 64
GATEWAY = "registry.example.com/dvt/gateway@sha256:" + "c" * 64
OLD, NEW = "1.25.0", "1.26.0"
VERSIONS = {SOURCE: OLD, TARGET: NEW}
INFO = '{"format":1,"version":"1.26.0","kernels":[1],"journal_formats":[1]}\n'
OFFLINE_INFO = INFO.replace("}\n", ',"offline_steps":[1]}\n')
CONTROL = host_bootstrap.CONTROL


class Crash(BaseException):
    """A process death at an exact point; no handler of the code under test catches it."""


class Docker:
    """The Docker CLI as seen through host_bootstrap.docker, with one manager container."""

    def __init__(self, data: Path, events: list) -> None:
        self.data = data
        self.events = events
        self.local = {SOURCE: "id-source"}
        self.registry = {TARGET: "id-target"}
        self.info = {TARGET: INFO}
        self.unhealthy: set[str] = set()
        self.on_start: dict[str, object] = {}
        self.manager: dict | None = None
        self.executor_name = ""
        self.executor_running = False
        self.count = 0
        self.start(SOURCE)

    def start(self, reference: str) -> None:
        self.count += 1
        self.manager = {"id": f"manager-{self.count}", "ref": reference, "running": True}
        if hook := self.on_start.get(reference):
            hook()

    def __call__(self, *args, check=True, timeout=None):
        del timeout
        stdout, code = "", 0
        if args[:2] == ("image", "inspect"):
            reference = args[2]
            if reference in self.local:
                stdout = json.dumps([{
                    "Id": self.local[reference], "RepoDigests": [reference],
                    "Os": "linux", "Architecture": "amd64",
                }])
            else:
                code = 1
        elif args[:2] == ("container", "ls"):
            manager = self.manager
            if manager is not None and (manager["running"] or "--all" in args):
                stdout = manager["id"] + "\n"
        elif args[:2] == ("container", "inspect") and args[2] == "--format":
            # The executor container, looked up by name.
            assert args[3:] == ("{{.State.Running}}", self.executor_name)
            stdout, code = ("true\n", 0) if self.executor_running else ("", 1)
        elif args[:2] == ("container", "inspect"):
            manager = self.manager
            assert manager is not None and args[2] == manager["id"]
            stdout = json.dumps([{
                "Id": manager["id"], "Image": self.local[manager["ref"]],
                "State": {"Running": manager["running"]},
                "Config": {"Cmd": ["candidate-web", str(self.data)]},
            }])
        elif args[:2] == ("container", "stop"):
            self.manager["running"] = False
        elif args[:2] == ("container", "rm"):
            self.manager = None
        elif args[0] == "compose":
            path = Path(args[args.index("--file") + 1])
            reference = json.loads(path.read_bytes())["services"]["installation_manager"]["image"]
            profiles = [args[i + 1] for i, item in enumerate(args) if item == "--profile"]
            # The command line of ComposeApplicationHost.up for one service.
            assert args == (
                "compose", "--project-name", "dvt", "--project-directory", str(self.data),
                "--env-file", "/dev/null", "--file", str(path),
                *(item for profile in profiles for item in ("--profile", profile)),
                "up", "--detach", "--pull", "never", "--no-build", "installation_manager",
            )
            self.events.append(("up", reference, tuple(profiles)))
            manager = self.manager
            if manager is None or manager["ref"] != reference or not manager["running"]:
                self.start(reference)
        elif args[0] == "run":
            image = args[-2]
            self.events.append(("info", image))
            if image not in self.info:
                raise subprocess.CalledProcessError(1, args)
            stdout = self.info[image]
        elif args[:3] == ("container", "exec", "--detach"):
            manager = self.manager
            assert manager is not None and manager["id"] == args[3] and manager["running"]
            self.events.append(("exec", manager["ref"], args[4:]))
        else:
            raise AssertionError(f"Unexpected Docker call {args}")
        if check and code:
            raise subprocess.CalledProcessError(code, args)
        return SimpleNamespace(returncode=code, stdout=stdout, stderr="")


def _write(path: Path, content: bytes) -> None:
    host_bootstrap.atomic_write(path, content)


def _stage_in_journal(data: Path, operation_id) -> str:
    journal = data / ".installation-state" / "journal.sqlite3"
    with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro", uri=True)) as db:
        return db.execute(
            "SELECT stage FROM operations WHERE id = ?", (str(operation_id),),
        ).fetchone()[0]


def _build(
    tmp_path: Path, monkeypatch, reference: str, version: str = NEW, *,
    offline: bool = False, kind: OperationKind = OperationKind.UPDATE,
) -> SimpleNamespace:
    """A host with one admitted operation; ``offline`` admits it as the offline tool does."""
    data = tmp_path / "dvt"
    data.mkdir(mode=0o700)
    instance = uuid4()
    store = OperationStore.for_host(data)
    store.establish_identity(
        InstanceIdentity(instance, str(data), "dvt", "127.0.0.1", 8888, "https://dvt.test")
    )
    control = data / CONTROL
    control.mkdir(mode=0o700)
    config = {
        "version": 1, "data": str(data), "instance": str(instance), "project": "dvt",
        "address": "127.0.0.1", "port": 8888, "public_url": "https://dvt.test",
        "temporary": str(tmp_path / "temporary"), "backup": str(tmp_path / "backup"),
        "manager": SOURCE, "candidate": SOURCE, "executor": SOURCE,
        "release_catalog": {
            "origin": "https://releases.example.com", "platform": "linux/amd64",
            "registry_hosts": ["registry.example.com"],
            "trust": {
                "roots": {"beta-root": ROOT.public_key().public_bytes_raw().hex()},
                "revoked_signers": [],
            },
        },
    }
    _write(control / "host.json", json.dumps(config).encode())
    _write(control / "current-manager", SOURCE.encode())
    _write(control / "machine-token", b"token")
    _write(data / "docker-compose.yaml", canonical_json({"services": {
        "installation_manager": {"image": SOURCE, "command": ["candidate-web", str(data)]},
        "gateway": {"image": GATEWAY},
    }}))
    _write(control / "current-release.json", canonical_json({
        "format_version": 1, "instance": str(instance), "version": OLD, "profiles": ["ai-mcp"],
        "images": {"installation_manager": SOURCE, "gateway": GATEWAY},
    }))
    manifest = make_manifest(make_compose(reference), reference=reference)
    manifest.update(release_id="dvt-1.26.0", version=version)
    manifest["compatibility"]["minimum_preparer_version"] = "1.24.0"
    pin, signed = sign_manifest(manifest)
    write_selected_manifest(data, pin, signed)
    config_id = uuid4()
    if offline:
        # The command-line tool saves no operator intent and names the published bundle.
        artifact_directory(store, ArtifactKind.CONFIG, config_id)
        request = OperationRequest(kind, pin, bundle_id=uuid4(), config_id=config_id)
    else:
        write_artifact(
            artifact_directory(store, ArtifactKind.CONFIG, config_id) / "operator.json", b"{}",
        )
        request = OperationRequest(kind, pin, config_id=config_id)
    operation = store.admit(request, idempotency_key="update")

    events: list = []
    docker = Docker(data, events)
    docker.executor_name = host_bootstrap.container_name({"instance": str(instance)})
    if offline:
        # The tool loaded the target installer from the archive; there is no registry.
        docker.local[TARGET] = docker.registry.pop(TARGET)
        docker.info[TARGET] = OFFLINE_INFO
    me = {"version": OLD}

    class Staging:
        def __init__(self, _directory, _config_dir, *, registry_hosts):
            self.registry_hosts = registry_hosts

        def info(self, _deadline):
            return {}

        def check_registries(self, references, _info):
            assert {item.partition("/")[0] for item in references} <= self.registry_hosts

        def local_image(self, image, platform, _deadline):
            assert platform == "linux/amd64"
            return image in docker.local

        def pull(self, image, _platform, _deadline):
            events.append(("pull", image))
            if image not in docker.registry:
                raise StagingError(
                    FailureReason.REGISTRY_UNAVAILABLE, "Unavailable", "Retry", retryable=True,
                )
            docker.local[image] = docker.registry[image]

    def wait(config, *, version, instance, operation_id, seconds):
        assert seconds == installer_step.HEALTH_SECONDS
        events.append(("wait", version))
        manager = docker.manager
        if (
            manager is None
            or not manager["running"]
            or manager["ref"] in docker.unhealthy
            or Version(VERSIONS[manager["ref"]]) != Version(version)
            or str(instance) != config["instance"]
            or _stage_in_journal(data, operation_id) != "installer"
        ):
            raise RuntimeError("No answer")

    original_write = installer_step.write_record
    original_select = installer_step.select_installer

    def write_record(path, record):
        original_write(path, record)
        events.append(("record", record.state.value))

    def select_installer(settings, image):
        original_select(settings, image)
        events.append(("pointers", image))

    monkeypatch.setattr(host_bootstrap, "docker", docker)
    monkeypatch.setattr(candidate_executor, "docker", docker)
    monkeypatch.setattr(candidate_executor, "wait_for_installer", wait)
    # The file checks of the root-owned host are replaced by the test user's ownership.
    monkeypatch.setattr(
        host_bootstrap, "load_host",
        lambda path: json.loads((path / CONTROL / "host.json").read_bytes()),
    )
    monkeypatch.setattr(installer_step, "StagingDocker", Staging)
    monkeypatch.setattr(installer_step, "installer_version", lambda: me["version"])
    monkeypatch.setattr(installer_step, "write_record", write_record)
    monkeypatch.setattr(installer_step, "select_installer", select_installer)
    monkeypatch.setattr(installer_step.time, "sleep", lambda _: None)
    return SimpleNamespace(
        data=data, control=control, config=config, store=store, operation=operation,
        docker=docker, events=events, me=me,
    )


@pytest.fixture
def host(tmp_path, monkeypatch):
    return _build(tmp_path, monkeypatch, TARGET)


def _tree(control: Path) -> dict[str, bytes]:
    return {
        path.relative_to(control).as_posix(): path.read_bytes()
        for path in sorted(control.rglob("*"))
        if path.is_file()
        and path.relative_to(control).parts[0] not in {"installer-switch", "installer-history"}
        and not path.name.endswith(".lock")
    }


def _pointers(host) -> tuple[str, str]:
    executor = json.loads((host.control / "host.json").read_bytes())["executor"]
    return (host.control / "current-manager").read_text(), executor


def _current(host):
    return host.store.get(host.operation.id)


def _last_checkpoint(host) -> Checkpoint:
    return host.store.recent_events(host.operation.id, limit=1)[-1].checkpoint


def _history(host, name: str) -> Path:
    return host.control / "installer-history" / str(host.operation.id) / name


def _handoff(host) -> tuple:
    return (
        "python3", "-m", "services.installation_manager", "candidate-executor-handoff",
        str(host.data), str(host.operation.id),
    )


def _switched(host) -> None:
    assert forward(host.config, host.store, host.operation) is True
    host.events.clear()


def _advance(host, *stages: OperationStage) -> None:
    with host.store.claim(host.operation.id) as owner:
        for stage in stages:
            if stage is OperationStage.BACKUP:
                owner.checkpoint(
                    Checkpoint(stage, observation=Observation(backup_id=host.operation.id))
                )
            elif stage is OperationStage.SUCCEEDED:
                owner.checkpoint(Checkpoint(stage, CheckpointOutcome.VERIFIED))
            else:
                owner.checkpoint(Checkpoint(stage))


def _target_works(host) -> None:
    """As N: leave a trace in the journal and the control files that the return must undo."""
    host.me["version"] = NEW
    host.store.log_message(host.operation.id, "written by the target installer")
    _write(host.control / "written-by-target", b"target")


def _has_target_trace(journal: Path) -> bool:
    with closing(sqlite3.connect(f"{journal.as_uri()}?mode=ro", uri=True)) as db:
        return db.execute(
            "SELECT count(*) FROM operator_log WHERE message = 'written by the target installer'"
        ).fetchone()[0] == 1


def _crash_once(monkeypatch, name: str, *, after: bool = True) -> None:
    original = getattr(installer_step, name)
    calls = []

    def wrapper(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1 and not after:
            raise Crash(name)
        result = original(*args, **kwargs)
        if len(calls) == 1:
            raise Crash(name)
        return result

    monkeypatch.setattr(installer_step, name, wrapper)


# Forward step


def test_forward_hands_the_update_to_the_target_installer(host):
    before = _tree(host.control)
    assert forward(host.config, host.store, host.operation) is True

    assert host.events == [
        ("pull", TARGET),
        ("info", TARGET),
        ("record", "switching"),
        ("up", TARGET, ("ai-mcp",)),
        ("wait", NEW),
        ("record", "switched"),
        ("pointers", TARGET),
        ("exec", TARGET, _handoff(host)),
    ]
    assert _current(host).stage is OperationStage.INSTALLER
    assert read_record(host.data).state is SwitchState.SWITCHED
    assert _pointers(host) == (TARGET, TARGET)
    saved = json.loads((host.control / "host.json").read_bytes())
    assert saved == {**host.config, "executor": TARGET}
    switch_compose = json.loads(
        (host.control / "installer-switch" / "manager.compose.json").read_bytes()
    )
    committed = json.loads((host.data / "docker-compose.yaml").read_bytes())
    committed["services"]["installation_manager"]["image"] = TARGET
    assert switch_compose == committed
    assert _tree(host.control) == {
        **before, "current-manager": TARGET.encode(), "host.json": json.dumps(saved).encode(),
    }


def _unchanged(host, before: dict) -> None:
    assert not (host.control / "installer-switch").exists()
    assert read_record(host.data) is None
    assert _tree(host.control) == before
    assert _pointers(host) == (SOURCE, SOURCE)
    assert host.docker.manager["ref"] == SOURCE


def test_pull_failure_leaves_the_update_retryable_at_the_installer_stage(host):
    host.docker.registry.clear()
    before = _tree(host.control)
    assert forward(host.config, host.store, host.operation) is True
    assert _current(host).stage is OperationStage.INSTALLER
    assert _last_checkpoint(host) == Checkpoint(
        OperationStage.INSTALLER, CheckpointOutcome.RETRYABLE_ERROR,
        FailureReason.REGISTRY_UNAVAILABLE,
    )
    _unchanged(host, before)


@pytest.mark.parametrize("info", [
    INFO.replace(NEW, "1.27.0"),
    INFO.replace(NEW, OLD),
    INFO.replace('"kernels":[1]', '"kernels":[2]'),
    INFO.replace('"journal_formats":[1]', '"journal_formats":[2]'),
    "unreadable\n",
    None,
])
def test_installer_info_mismatch_blocks_before_any_snapshot(host, info):
    if info is None:
        del host.docker.info[TARGET]
    else:
        host.docker.info[TARGET] = info
    before = _tree(host.control)
    assert forward(host.config, host.store, host.operation) is True
    assert _last_checkpoint(host) == Checkpoint(
        OperationStage.INSTALLER, CheckpointOutcome.BLOCKED, FailureReason.INCOMPATIBLE_RELEASE,
    )
    assert ("record", "switching") not in host.events
    _unchanged(host, before)


def _other_pointer(host):
    _write(host.control / "current-manager", TARGET.encode())


def _other_compose(host):
    _write(host.data / "docker-compose.yaml", canonical_json({"services": {
        "installation_manager": {"image": TARGET}, "gateway": {"image": GATEWAY},
    }}))


def _no_manager(host):
    host.docker.manager = None


def _other_command(host):
    host.docker.data = Path("/elsewhere")


@pytest.mark.parametrize("change", [_other_pointer, _other_compose, _no_manager, _other_command])
def test_precondition_mismatch_blocks_with_nothing_changed(host, change):
    change(host)
    before = _tree(host.control)
    compose = (host.data / "docker-compose.yaml").read_bytes()
    assert forward(host.config, host.store, host.operation) is True
    assert _last_checkpoint(host) == Checkpoint(
        OperationStage.INSTALLER, CheckpointOutcome.BLOCKED, FailureReason.MANAGER_UNAVAILABLE,
    )
    assert host.events == []
    assert not (host.control / "installer-switch").exists()
    assert _tree(host.control) == before
    assert (host.data / "docker-compose.yaml").read_bytes() == compose


def test_same_installer_image_continues_in_process_without_a_switch(tmp_path, monkeypatch):
    host = _build(tmp_path, monkeypatch, SOURCE)
    assert forward(host.config, host.store, host.operation) is False
    assert _current(host).stage is OperationStage.INSTALLER
    assert host.events == []
    assert not (host.control / "installer-switch").exists()


def test_release_candidate_written_in_either_form_is_one_installer(tmp_path, monkeypatch):
    host = _build(tmp_path, monkeypatch, TARGET, version="1.26.0-rc1")
    monkeypatch.setitem(VERSIONS, TARGET, "1.26.0rc1")
    host.docker.info[TARGET] = INFO.replace(NEW, "1.26.0rc1")
    assert forward(host.config, host.store, host.operation) is True
    record = read_record(host.data)
    assert (record.state, record.to.version) == (SwitchState.SWITCHED, "1.26.0rc1")

    host.me["version"] = "1.26.0-rc1"
    assert settle_files(host.config) is Settle.CONTINUE
    assert forward(host.config, host.store, _current(host)) is False


def test_later_stage_is_not_touched(host):
    with host.store.claim(host.operation.id) as owner:
        owner.checkpoint(Checkpoint(OperationStage.PREPARING))
    assert forward(host.config, host.store, _current(host)) is False
    assert host.events == []


def _offline_host(tmp_path, monkeypatch, reference=TARGET, **settings):
    return _build(tmp_path, monkeypatch, reference, offline=True, **settings)


def test_offline_update_switches_with_the_loaded_installer_and_never_pulls(tmp_path, monkeypatch):
    host = _offline_host(tmp_path, monkeypatch)
    assert forward(host.config, host.store, host.operation) is True
    assert host.events == [
        ("info", TARGET),
        ("record", "switching"),
        ("up", TARGET, ("ai-mcp",)),
        ("wait", NEW),
        ("record", "switched"),
        ("pointers", TARGET),
        ("exec", TARGET, _handoff(host)),
    ]
    assert read_record(host.data).state is SwitchState.SWITCHED
    assert _pointers(host) == (TARGET, TARGET)


def test_offline_host_without_catalog_settings_still_switches(tmp_path, monkeypatch):
    host = _offline_host(tmp_path, monkeypatch)
    trust = host.config.pop("release_catalog")["trust"]
    _write(host.control / "release-trust.json", canonical_json(trust))
    _write(host.control / "host.json", json.dumps(host.config).encode())
    assert forward(host.config, host.store, host.operation) is True
    assert read_record(host.data).state is SwitchState.SWITCHED
    assert ("pull", TARGET) not in host.events


def test_offline_update_without_the_loaded_installer_blocks_before_a_snapshot(
    tmp_path, monkeypatch,
):
    host = _offline_host(tmp_path, monkeypatch)
    del host.docker.local[TARGET]
    before = _tree(host.control)
    assert forward(host.config, host.store, host.operation) is True
    assert _current(host).stage is OperationStage.INSTALLER
    assert _last_checkpoint(host) == Checkpoint(
        OperationStage.INSTALLER, CheckpointOutcome.BLOCKED, FailureReason.INVALID_PACKAGE,
    )
    assert host.events == []
    _unchanged(host, before)


def test_offline_update_to_an_installer_without_the_offline_step_blocks_before_a_snapshot(
    tmp_path, monkeypatch,
):
    host = _offline_host(tmp_path, monkeypatch)
    host.docker.info[TARGET] = INFO
    before = _tree(host.control)
    assert forward(host.config, host.store, host.operation) is True
    assert _last_checkpoint(host) == Checkpoint(
        OperationStage.INSTALLER, CheckpointOutcome.BLOCKED, FailureReason.INCOMPATIBLE_RELEASE,
    )
    assert host.events == [("info", TARGET)]
    _unchanged(host, before)


def test_offline_update_with_the_same_installer_continues_in_process(tmp_path, monkeypatch):
    host = _offline_host(tmp_path, monkeypatch, SOURCE)
    assert forward(host.config, host.store, host.operation) is False
    assert _current(host).stage is OperationStage.INSTALLER
    assert host.events == []


def test_offline_installation_is_not_touched(tmp_path, monkeypatch):
    host = _offline_host(tmp_path, monkeypatch, kind=OperationKind.INSTALL)
    assert forward(host.config, host.store, host.operation) is False
    assert _current(host).stage is OperationStage.ADMITTED
    assert host.events == []


def test_health_failure_returns_to_the_source_and_blocks(host):
    before = _tree(host.control)
    host.docker.unhealthy.add(TARGET)

    def target_starts():
        host.store.log_message(host.operation.id, "written by the target installer")
        _write(host.control / "written-by-target", b"target")

    host.docker.on_start[TARGET] = target_starts
    assert forward(host.config, host.store, host.operation) is True

    assert host.events[2:] == [
        ("record", "switching"),
        ("up", TARGET, ("ai-mcp",)),
        ("wait", NEW),
        ("record", "returning"),
        ("up", SOURCE, ("ai-mcp",)),
        ("wait", OLD),
        ("record", "returned"),
    ]
    assert read_record(host.data) is None
    assert not (host.control / "installer-switch").exists()
    archived = json.loads(_history(host, "switch.json").read_bytes())
    assert (archived["state"], archived["outcome"]) == (
        "returned", {"result": "blocked", "reason": "manager_unavailable"},
    )
    assert _has_target_trace(_history(host, "journal.sqlite3"))
    assert not _has_target_trace(host.data / ".installation-state" / "journal.sqlite3")
    assert _tree(host.control) == before
    assert _pointers(host) == (SOURCE, SOURCE)
    assert host.docker.manager["ref"] == SOURCE
    assert _current(host).stage is OperationStage.INSTALLER
    assert _last_checkpoint(host) == Checkpoint(
        OperationStage.INSTALLER, CheckpointOutcome.BLOCKED, FailureReason.MANAGER_UNAVAILABLE,
    )


# Settle


def test_switched_target_continues_and_the_source_finishes_an_interrupted_hand_over(host):
    _switched(host)
    host.me["version"] = NEW
    assert settle_files(host.config) is Settle.CONTINUE
    assert settle_journal(host.config, host.store) is Settle.CONTINUE
    # N prepares the operation it was handed instead of starting another switch.
    assert forward(host.config, host.store, _current(host)) is False
    assert host.events == []
    assert read_record(host.data).state is SwitchState.SWITCHED
    assert _current(host).stage is OperationStage.INSTALLER

    # O crashed after the commit point, before the pointers and the hand-over.
    _write(host.control / "current-manager", SOURCE.encode())
    _write(host.control / "host.json", json.dumps(host.config).encode())
    host.docker.manager = None
    host.me["version"] = OLD
    assert settle_files(host.config) is Settle.STOP
    assert host.events == [
        ("pointers", TARGET),
        ("up", TARGET, ("ai-mcp",)),
        ("wait", NEW),
        ("exec", TARGET, _handoff(host)),
    ]
    assert _pointers(host) == (TARGET, TARGET)
    assert read_record(host.data).state is SwitchState.SWITCHED


def _retry_checkpoint() -> Checkpoint:
    return Checkpoint(
        OperationStage.INSTALLER, CheckpointOutcome.RETRYABLE_ERROR,
        FailureReason.MANAGER_UNAVAILABLE,
    )


def _cancelled(host) -> None:
    assert _current(host).stage is OperationStage.CANCELLED
    assert _last_checkpoint(host) == Checkpoint(
        OperationStage.CANCELLED, CheckpointOutcome.VERIFIED,
    )


def _crash_while_switching(host, monkeypatch) -> None:
    # The wrapper crashes on its first call only and is transparent afterwards.
    _crash_once(monkeypatch, "_compose_up", after=False)
    with pytest.raises(Crash):
        forward(host.config, host.store, host.operation)
    assert read_record(host.data).state is SwitchState.SWITCHING
    host.events.clear()


def _returned(host, outcome: dict) -> None:
    assert read_record(host.data) is None
    assert not (host.control / "installer-switch").exists()
    archived = json.loads(_history(host, "switch.json").read_bytes())
    assert (archived["state"], archived["outcome"]) == ("returned", outcome)
    assert _pointers(host) == (SOURCE, SOURCE)
    assert host.docker.manager["ref"] == SOURCE


_RETURN = [
    ("up", SOURCE, ("ai-mcp",)),
    ("wait", OLD),
    ("record", "returned"),
]


def test_interrupted_switch_is_returned_by_the_source_with_a_retry(host, monkeypatch):
    before = _tree(host.control)
    _crash_while_switching(host, monkeypatch)

    assert settle_files(host.config) is Settle.CONTINUE
    assert host.events == [("record", "returning"), *_RETURN]
    assert settle_journal(host.config, host.store) is Settle.STOP
    assert _last_checkpoint(host) == _retry_checkpoint()
    _returned(host, {"result": "retry", "reason": "manager_unavailable"})
    assert _tree(host.control) == before

    # The installer step is not started again by the settle; the next action does it.
    assert settle_journal(host.config, host.store) is Settle.CONTINUE


def test_interrupted_switch_seen_by_the_target_is_returned_and_handed_back(host, monkeypatch):
    _crash_while_switching(host, monkeypatch)
    host.me["version"] = NEW
    assert settle_files(host.config) is Settle.STOP
    assert host.events == [
        ("record", "returning"), *_RETURN, ("exec", SOURCE, _handoff(host)),
    ]
    host.events.clear()
    host.me["version"] = OLD
    assert settle_files(host.config) is Settle.CONTINUE
    assert settle_journal(host.config, host.store) is Settle.STOP
    assert host.events == []
    assert _last_checkpoint(host) == _retry_checkpoint()
    _returned(host, {"result": "retry", "reason": "manager_unavailable"})


def _cancel_as_target(host) -> dict:
    """Switch, let N work until PREPARED and cancel there through end_before_migration."""
    before = _tree(host.control)
    _switched(host)
    _target_works(host)
    with host.store.claim(host.operation.id) as owner:
        owner.checkpoint(Checkpoint(OperationStage.PREPARING))
        owner.checkpoint(Checkpoint(OperationStage.PREPARED, CheckpointOutcome.VERIFIED))
        assert end_before_migration(host.config, host.store, owner, _current(host)) is True
    assert _current(host).stage is OperationStage.PREPARED
    assert host.events == [("record", "returning")]
    record = read_record(host.data)
    assert (record.state, record.outcome) == (
        SwitchState.RETURNING, SwitchOutcome("cancelled", None),
    )
    host.events.clear()
    return before


def _finish_cancel(host, before: dict) -> None:
    _cancelled(host)
    _returned(host, {"result": "cancelled", "reason": None})
    assert _tree(host.control) == before
    assert _has_target_trace(_history(host, "journal.sqlite3"))
    assert not _has_target_trace(host.data / ".installation-state" / "journal.sqlite3")


def test_cancel_after_the_switch_returns_and_the_source_records_it(host):
    before = _cancel_as_target(host)
    assert settle_journal(host.config, host.store) is Settle.STOP
    assert host.events == [*_RETURN, ("exec", SOURCE, _handoff(host))]
    # O's journal is back: the operation waits at the installer stage until O records it.
    assert _current(host).stage is OperationStage.INSTALLER

    host.me["version"] = OLD
    assert settle_files(host.config) is Settle.CONTINUE
    assert settle_journal(host.config, host.store) is Settle.STOP
    _finish_cancel(host, before)


def test_return_started_by_the_target_is_finished_by_the_source(host):
    before = _cancel_as_target(host)
    host.me["version"] = OLD
    assert settle_files(host.config) is Settle.CONTINUE
    assert host.events == _RETURN
    assert settle_journal(host.config, host.store) is Settle.STOP
    _finish_cancel(host, before)


@pytest.mark.parametrize("step", [
    "_remove_managers", "support_copy", "restore_snapshot", "_compose_up", "_wait",
    "write_record",
])
def test_return_interrupted_after_any_step_ends_like_an_uninterrupted_one(
    host, monkeypatch, step,
):
    before = _cancel_as_target(host)
    _crash_once(monkeypatch, step)
    with pytest.raises(Crash):
        settle_journal(host.config, host.store)
    assert read_record(host.data).state in {SwitchState.RETURNING, SwitchState.RETURNED}

    assert settle_files(host.config) is Settle.STOP
    assert host.events[-1] == ("exec", SOURCE, _handoff(host))
    host.me["version"] = OLD
    assert settle_files(host.config) is Settle.CONTINUE
    assert settle_journal(host.config, host.store) is Settle.STOP
    _finish_cancel(host, before)


def test_crash_after_writing_returning_is_finished_by_the_next_settle(host, monkeypatch):
    _crash_while_switching(host, monkeypatch)
    _crash_once(monkeypatch, "write_record")
    with pytest.raises(Crash):
        settle_files(host.config)
    assert read_record(host.data).state is SwitchState.RETURNING
    assert settle_files(host.config) is Settle.CONTINUE
    assert settle_journal(host.config, host.store) is Settle.STOP
    assert _last_checkpoint(host) == _retry_checkpoint()
    _returned(host, {"result": "retry", "reason": "manager_unavailable"})


def test_crash_after_recording_the_outcome_records_it_once(host, monkeypatch):
    _crash_while_switching(host, monkeypatch)
    assert settle_files(host.config) is Settle.CONTINUE
    _crash_once(monkeypatch, "archive", after=False)
    with pytest.raises(Crash):
        settle_journal(host.config, host.store)
    assert read_record(host.data).state is SwitchState.RETURNED
    assert settle_journal(host.config, host.store) is Settle.STOP
    failures = [
        event for event in host.store.events(host.operation.id)
        if event.checkpoint is not None and event.checkpoint.reason is not None
    ]
    assert [event.checkpoint for event in failures] == [_retry_checkpoint()]
    _returned(host, {"result": "retry", "reason": "manager_unavailable"})


def test_returned_record_is_handed_back_by_the_target_and_recorded_by_the_source(
    host, monkeypatch,
):
    before = _cancel_as_target(host)
    original = candidate_executor.hand_over
    calls = []

    def hand_over(*args):
        calls.append(1)
        if len(calls) == 1:
            raise Crash("hand-over")
        original(*args)

    monkeypatch.setattr(candidate_executor, "hand_over", hand_over)
    with pytest.raises(Crash):
        settle_journal(host.config, host.store)
    assert read_record(host.data).state is SwitchState.RETURNED
    host.events.clear()

    assert settle_files(host.config) is Settle.STOP
    assert host.events == [("exec", SOURCE, _handoff(host))]
    host.me["version"] = OLD
    assert settle_journal(host.config, host.store) is Settle.STOP
    _finish_cancel(host, before)


def test_installer_that_is_neither_side_refuses_and_changes_nothing(host):
    _switched(host)
    host.me["version"] = "1.27.0"
    record = read_record(host.data)
    with pytest.raises(InstallerSwitchError):
        settle_files(host.config)
    with pytest.raises(InstallerSwitchError):
        settle_journal(host.config, host.store)
    with pytest.raises(InstallerSwitchError):
        force_return(host.config)
    assert read_record(host.data) == record
    assert host.events == []


_TO_SUCCESS = (
    OperationStage.PREPARING, OperationStage.PREPARED, OperationStage.MAINTENANCE,
    OperationStage.BACKUP, OperationStage.MIGRATING, OperationStage.APPLYING,
    OperationStage.VERIFYING, OperationStage.RESUMING, OperationStage.SUCCEEDED,
)


def _commit(host, installer: str) -> None:
    current = json.loads((host.control / "current-release.json").read_bytes())
    current["images"]["installation_manager"] = installer
    _write(host.control / "current-release.json", canonical_json(current))


def test_succeeded_update_commits_the_switch(host):
    _switched(host)
    host.me["version"] = NEW
    _advance(host, *_TO_SUCCESS)
    _commit(host, TARGET)
    assert settle_journal(host.config, host.store) is Settle.CONTINUE
    assert read_record(host.data) is None
    assert not (host.control / "installer-switch").exists()
    assert json.loads(_history(host, "switch.json").read_bytes())["state"] == "switched"
    assert _pointers(host) == (TARGET, TARGET)
    assert host.events == []


def test_success_without_the_target_committed_keeps_the_switch_untouched(host):
    _switched(host)
    host.me["version"] = NEW
    _advance(host, *_TO_SUCCESS)
    assert settle_journal(host.config, host.store) is Settle.CONTINUE
    assert read_record(host.data).state is SwitchState.SWITCHED
    assert host.events == []
    assert _pointers(host) == (TARGET, TARGET)


def test_terminal_end_before_migration_without_the_helper_is_returned(host):
    before = _tree(host.control)
    _switched(host)
    _target_works(host)
    with host.store.claim(host.operation.id) as owner:
        owner.checkpoint(Checkpoint(OperationStage.PREPARING))
        owner.checkpoint(Checkpoint(
            OperationStage.FAILED, CheckpointOutcome.BLOCKED, FailureReason.INVALID_PACKAGE,
        ))
    assert settle_journal(host.config, host.store) is Settle.STOP
    assert host.events == [
        ("record", "returning"), *_RETURN, ("exec", SOURCE, _handoff(host)),
    ]
    host.me["version"] = OLD
    assert settle_journal(host.config, host.store) is Settle.STOP
    _finish_cancel(host, before)


def test_end_before_migration_without_a_switch_writes_the_cancellation(host):
    with host.store.claim(host.operation.id) as owner:
        assert end_before_migration(host.config, host.store, owner, _current(host)) is False
    _cancelled(host)


# Forced return


def test_force_return_from_switching(host, monkeypatch):
    before = _tree(host.control)
    _crash_while_switching(host, monkeypatch)
    force_return(host.config)
    assert host.events == [("record", "returning"), *_RETURN]
    assert _last_checkpoint(host) == Checkpoint(
        OperationStage.INSTALLER, CheckpointOutcome.BLOCKED, FailureReason.MANAGER_UNAVAILABLE,
    )
    _returned(host, {"result": "blocked", "reason": "manager_unavailable"})
    assert _tree(host.control) == before


def test_force_return_from_switched_before_the_application_was_touched(host):
    before = _tree(host.control)
    _switched(host)
    _target_works(host)
    _advance(host, OperationStage.PREPARING, OperationStage.PREPARED)
    host.me["version"] = OLD
    force_return(host.config)
    assert host.events == [("record", "returning"), *_RETURN]
    assert _current(host).stage is OperationStage.INSTALLER
    assert _last_checkpoint(host).outcome is CheckpointOutcome.BLOCKED
    _returned(host, {"result": "blocked", "reason": "manager_unavailable"})
    assert _tree(host.control) == before
    assert _has_target_trace(_history(host, "journal.sqlite3"))


def test_force_return_finishes_a_return_and_keeps_its_outcome(host):
    before = _cancel_as_target(host)
    host.me["version"] = OLD
    force_return(host.config)
    assert host.events == _RETURN
    _finish_cancel(host, before)


def test_force_return_finishes_a_return_decided_during_maintenance(host):
    before = _tree(host.control)
    _switched(host)
    _target_works(host)
    with host.store.claim(host.operation.id) as owner:
        for stage in _TO_SUCCESS[:2]:
            owner.checkpoint(Checkpoint(stage))
        owner.checkpoint(Checkpoint(OperationStage.MAINTENANCE))
        assert end_before_migration(host.config, host.store, owner, _current(host)) is True
    host.events.clear()
    host.me["version"] = OLD
    force_return(host.config)
    assert host.events == _RETURN
    _finish_cancel(host, before)


def test_force_return_is_refused_after_migration_started_or_by_the_target(host):
    _switched(host)
    host.me["version"] = NEW
    with pytest.raises(InstallerSwitchError):
        force_return(host.config)
    host.me["version"] = OLD
    host.docker.executor_running = True
    with pytest.raises(InstallerSwitchError, match="executor is running"):
        force_return(host.config)
    host.docker.executor_running = False
    host.me["version"] = NEW
    _advance(host, *_TO_SUCCESS[:5])
    host.me["version"] = OLD
    with pytest.raises(InstallerSwitchError, match="migrating"):
        force_return(host.config)
    assert read_record(host.data).state is SwitchState.SWITCHED
    assert _current(host).stage is OperationStage.MIGRATING
    assert host.events == []
    assert _pointers(host) == (TARGET, TARGET)


# Wiring into the executor actions


def _run(host, monkeypatch, action: str, operation_id=None) -> None:
    monkeypatch.setattr(candidate_main, "load_host", host_bootstrap.load_host)
    monkeypatch.setattr(candidate_main.os, "umask", lambda _mask: 0o022)
    arguments = () if operation_id is None else (str(operation_id),)
    candidate_main.run(action, host.data, *arguments)


def test_executor_action_hands_a_committed_switch_over_before_opening_the_journal(
    host, monkeypatch,
):
    _switched(host)

    def unopened(_config):
        raise AssertionError("The journal belongs to the target installer")

    monkeypatch.setattr(candidate_main, "_store", unopened)
    _run(host, monkeypatch, "candidate-cancel-preparation", host.operation.id)
    assert host.events == [("pointers", TARGET), ("exec", TARGET, _handoff(host))]
    assert _current(host).stage is OperationStage.INSTALLER
    assert read_record(host.data).state is SwitchState.SWITCHED


def test_cancel_action_after_the_switch_returns_through_the_end_settle(host, monkeypatch):
    before = _tree(host.control)
    _switched(host)
    _target_works(host)
    _advance(host, OperationStage.PREPARING, OperationStage.PREPARED)

    _run(host, monkeypatch, "candidate-cancel-preparation", host.operation.id)
    assert host.events == [("record", "returning"), *_RETURN, ("exec", SOURCE, _handoff(host))]
    # O's journal is back; the hand-over starts O's executor, which records the cancellation.
    assert _current(host).stage is OperationStage.INSTALLER
    host.events.clear()
    host.me["version"] = OLD
    monkeypatch.setattr(candidate_main, "execute", lambda *_: pytest.fail("Settled already"))
    _run(host, monkeypatch, "candidate-executor", host.operation.id)
    assert host.events == []
    _finish_cancel(host, before)


def test_cancel_sent_after_an_interrupted_switch_cancels_the_operation(host, monkeypatch):
    before = _tree(host.control)
    _crash_while_switching(host, monkeypatch)

    _run(host, monkeypatch, "candidate-cancel-preparation", host.operation.id)
    # The return is finished first, then the cancel the operator asked for is carried out.
    assert host.events == [("record", "returning"), *_RETURN]
    assert _current(host).stage is OperationStage.CANCELLED
    _returned(host, {"result": "retry", "reason": "manager_unavailable"})
    assert _tree(host.control) == before


def test_resume_after_an_interrupted_switch_only_finishes_the_return(host, monkeypatch):
    _crash_while_switching(host, monkeypatch)
    monkeypatch.setattr(candidate_main, "execute", lambda *_: pytest.fail("Not retried"))

    _run(host, monkeypatch, "candidate-executor", host.operation.id)
    assert _current(host).stage is OperationStage.INSTALLER
    assert _last_checkpoint(host) == _retry_checkpoint()


def test_maintenance_deferral_after_the_switch_returns_instead_of_applying(host, monkeypatch):
    before = _tree(host.control)
    _switched(host)
    _target_works(host)
    _advance(host, *_TO_SUCCESS[:2], OperationStage.MAINTENANCE)

    class Deferral:
        def __init__(self, store, config):
            self.store, self.config = store, config

        def execute(self, operation_id, *, confirm, extend, defer):
            assert (confirm, extend, defer) == (False, False, True)
            with self.store.claim(operation_id) as owner:
                operation = self.store.get(operation_id)
                assert end_before_migration(self.config, self.store, owner, operation) is True

    monkeypatch.setattr(candidate_main, "MaintenanceBackup", Deferral)
    monkeypatch.setattr(candidate_main, "execute", lambda *_: pytest.fail("No apply"))
    _run(host, monkeypatch, "candidate-maintenance-defer", host.operation.id)
    assert host.events == [("record", "returning"), *_RETURN, ("exec", SOURCE, _handoff(host))]
    host.events.clear()
    host.me["version"] = OLD
    _run(host, monkeypatch, "candidate-executor", host.operation.id)
    _finish_cancel(host, before)


def test_route_step_runs_its_own_installer_step_after_the_previous_switch_committed(
    host, monkeypatch,
):
    following = "registry.example.com/dvt/installation-manager@sha256:" + "d" * 64
    manifest = make_manifest(make_compose(following), reference=following)
    manifest.update(release_id="dvt-1.27.0", version="1.27.0")
    manifest["compatibility"]["minimum_preparer_version"] = "1.24.0"
    pin, signed = sign_manifest(manifest)
    write_selected_manifest(host.data, pin, signed)
    host.store.attach_route(host.operation.id, (pin,), host.operation.request.config_id)
    monkeypatch.setitem(VERSIONS, following, "1.27.0")
    host.docker.registry[following] = "id-following"
    host.docker.info[following] = INFO.replace(NEW, "1.27.0")
    _switched(host)
    host.me["version"] = NEW

    def apply(_config, _store, operation):
        # What a successful apply of the first step commits: its release and installer.
        assert operation.id == host.operation.id
        _write(host.data / "docker-compose.yaml", canonical_json({"services": {
            "installation_manager": {"image": TARGET}, "gateway": {"image": GATEWAY},
        }}))
        _commit(host, TARGET)
        _advance(host, *_TO_SUCCESS)

    monkeypatch.setattr(candidate_executor, "_execute_application", apply)
    _run(host, monkeypatch, "candidate-executor", host.operation.id)

    second = host.store.current_step(host.operation.id)
    assert second.id != host.operation.id and second.stage is OperationStage.INSTALLER
    assert json.loads(_history(host, "switch.json").read_bytes())["state"] == "switched"
    record = read_record(host.data)
    assert (record.operation, record.state) == (second.id, SwitchState.SWITCHED)
    assert (record.from_.image, record.to.image) == (TARGET, following)
    assert host.events == [
        ("pull", following),
        ("info", following),
        ("record", "switching"),
        ("up", following, ("ai-mcp",)),
        ("wait", "1.27.0"),
        ("record", "switched"),
        ("pointers", following),
        ("exec", following, (*_handoff(host)[:-1], str(second.id))),
    ]


def test_forced_return_is_refused_while_an_executor_holds_the_lock(host, monkeypatch, capsys):
    _crash_while_switching(host, monkeypatch)
    record = read_record(host.data)
    before = _tree(host.control)
    with (
        executor_lock(host.data / host_bootstrap.STATE / "executor.lock"),
        pytest.raises(SystemExit) as stopped,
    ):
        _run(host, monkeypatch, "installer-force-return")
    assert stopped.value.code == 1
    error = capsys.readouterr().err
    assert error.count("\n") == 1 and "executor lock is held" in error
    assert read_record(host.data) == record
    assert _tree(host.control) == before
    assert host.events == []


def test_forced_return_without_a_switch_is_refused(host, monkeypatch, capsys):
    with pytest.raises(SystemExit) as stopped:
        _run(host, monkeypatch, "installer-force-return")
    assert stopped.value.code == 1
    assert capsys.readouterr().err == (
        "The forced installer return was refused: No installer switch is recorded\n"
    )
