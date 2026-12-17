from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from tests.data.installation_manager.verified_staging.fixtures import (
    make_compose,
    make_manifest,
    sign_manifest,
)

from services.installation_manager.domain.release_manifest import canonical_json, digest_of
from services.installation_manager.host_bootstrap import CONTROL, atomic_write
from services.installation_manager.infrastructure import host_files
from services.installation_manager.infrastructure.host_files import (
    HOST_FILES,
    HostFilesRefused,
    refresh,
    status,
)

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux file modes and links"
)

OLD = "registry.example.com/dvt/installation-manager@sha256:" + "a" * 64
NEW = "registry.example.com/dvt/installation-manager@sha256:" + "b" * 64
OLD_SCRIPT = b"# The launcher of the first installation.\n"
PIN_LINE = b"1.24.0 sha256:" + b"c" * 64
SCRIPT = host_files.own_bootstrap()
DIGEST = hashlib.sha256(SCRIPT).hexdigest().encode()


class Crash(BaseException):
    """A process death at an exact point; no handler of the code under test catches it."""


def _conf(image: str, lines: int) -> bytes:
    rows = [b"dvt", image.encode(), b"/var/lib/docker", b"", b"8888", PIN_LINE][:lines]
    return b"".join(row + b"\n" for row in rows)


def _host(tmp_path: Path, layout: str = "public", lines: int = 6) -> SimpleNamespace:
    """A host as each install path leaves it: the public launcher, a Python unit or a bridge."""
    data = tmp_path / "dvt"
    control = data / CONTROL
    control.mkdir(parents=True, mode=0o700)
    instance = str(uuid4())
    config = {
        "data": str(data), "instance": instance, "release_catalog": {"platform": "linux/amd64"},
    }
    saved = {
        "version": 1, "instance": instance, "data": str(data), "project": "dvt",
        "manager": OLD, "candidate": OLD, "port": 8888, "executor": OLD,
        "release_catalog": {"origin": "https://releases.example.com"},
    }
    if layout == "bridge":
        del saved["candidate"]
    atomic_write(control / "host.json", json.dumps(saved).encode())
    atomic_write(control / "current-manager", NEW.encode())
    atomic_write(control / "host_bootstrap.py", OLD_SCRIPT)
    if layout == "public":
        atomic_write(control / "launch-host.conf", _conf(OLD, lines))
        atomic_write(control / "launch-bootstrap.sha256", hashlib.sha256(OLD_SCRIPT).hexdigest().encode())
        atomic_write(control / "host-launch.sh", b"#!/bin/sh\n", 0o700)
    host = SimpleNamespace(
        data=data, control=control, config=config, saved=saved, operation=str(uuid4()),
        current={
            "format_version": 1, "instance": instance, "version": "1.25.0",
            "images": {"installation_manager": NEW},
        },
    )
    host.current["operation"] = host.operation
    _commit(host)
    return host


def _commit(host) -> None:
    atomic_write(host.control / "current-release.json", canonical_json(host.current))


def _tree(control: Path) -> dict[str, tuple[bytes, int]]:
    return {
        path.relative_to(control).as_posix(): (
            path.read_bytes(), stat.S_IMODE(path.lstat().st_mode),
        )
        for path in sorted(control.rglob("*"))
        if path.is_file() or path.is_symlink()
    }


def _launcher_runs(control: Path) -> tuple[str, bytes] | None:  # noqa: PLR0911 - one per check
    """What the saved host-launch.sh runs for an action: (image, script), or None if it stops.

    A model of ``protected``, the digest check and the conf reads of ``install.sh``.
    """
    for name in ("host_bootstrap.py", "launch-bootstrap.sha256", "launch-host.conf"):
        path = control / name
        if path.is_symlink() or not path.is_file():
            return None
        info = path.stat()
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            return None
    script = (control / "host_bootstrap.py").read_bytes()
    expected = (control / "launch-bootstrap.sha256").read_bytes().rstrip(b"\n")
    if not re.fullmatch(rb"[0-9a-f]{64}", expected) or hashlib.sha256(script).hexdigest().encode() != expected:
        return None
    *complete, _ = (control / "launch-host.conf").read_bytes().split(b"\n")
    if not 5 <= len(complete) <= 6:
        return None
    if len(complete) == 6 and not re.fullmatch(
        rb"[0-9]+\.[0-9]+\.[0-9]+(-rc[0-9]+)? sha256:[0-9a-f]{64}", complete[5],
    ):
        return None
    if not re.fullmatch(rb"[a-z0-9][a-z0-9_-]{0,63}", complete[0]) or not re.fullmatch(
        rb"[a-z0-9][a-z0-9.:-]*/[a-z0-9._/-]+@sha256:[0-9a-f]{64}", complete[1],
    ):
        return None
    return complete[1].decode(), script


def _writes(monkeypatch) -> list[str]:
    names: list[str] = []
    original = host_files.atomic_write

    def spy(path, content, mode=0o600):
        names.append(path.name)
        original(path, content, mode)

    monkeypatch.setattr(host_files, "atomic_write", spy)
    return names


def _expected_host_json(host) -> bytes:
    keys = [key for key in ("executor", "manager", "candidate") if key in host.saved]
    return json.dumps({**host.saved, **dict.fromkeys(keys, NEW)}).encode()


@pytest.mark.parametrize(("layout", "lines"), [
    ("public", 6), ("public", 5), ("python_unit", 0), ("bridge", 0),
])
def test_refresh_points_the_existing_files_at_the_committed_installer(
    tmp_path, monkeypatch, layout, lines,
):
    host = _host(tmp_path, layout, lines)
    before = _tree(host.control)
    if layout == "public":
        assert _launcher_runs(host.control) == (OLD, OLD_SCRIPT)
    assert status(host.config, host.current) == [
        name for name in HOST_FILES if name in before
    ]

    written = refresh(host.config, host.current)

    after = _tree(host.control)
    changed = {
        "host.json": (_expected_host_json(host), 0o600),
        "host_bootstrap.py": (SCRIPT, 0o600),
    }
    if layout == "public":
        changed["launch-host.conf"] = (_conf(NEW, lines), 0o600)
        changed["launch-bootstrap.sha256"] = (DIGEST, 0o600)
    assert after == {**before, **changed}
    assert written == [name for name in HOST_FILES if name in changed]
    # The key order and every other value of host.json stay as they were.
    assert list(json.loads(after["host.json"][0])) == list(host.saved)
    if layout == "public":
        assert _launcher_runs(host.control) == (NEW, SCRIPT)

    # A second refresh writes nothing.
    names = _writes(monkeypatch)
    assert refresh(host.config, host.current) == []
    assert status(host.config, host.current) == []
    assert names == []
    assert _tree(host.control) == after


@pytest.mark.parametrize("index", range(len(HOST_FILES)))
@pytest.mark.parametrize("after", [False, True])
def test_crash_at_any_write_keeps_the_launcher_usable_or_stopped_and_converges(
    tmp_path, monkeypatch, index, after,
):
    host = _host(tmp_path)
    original = host_files.atomic_write
    calls = []

    def crashing(path, content, mode=0o600):
        calls.append(path.name)
        if len(calls) - 1 == index and not after:
            raise Crash(path.name)
        original(path, content, mode)
        if len(calls) - 1 == index:
            raise Crash(path.name)

    monkeypatch.setattr(host_files, "atomic_write", crashing)
    with pytest.raises(Crash):
        refresh(host.config, host.current)
    assert calls == list(HOST_FILES[: index + 1])

    # Only a new script without its digest stops the launcher; the manager repairs it.
    runs = _launcher_runs(host.control)
    complete = index + after
    if complete == 3:
        assert runs is None
    else:
        image = NEW if complete >= 2 else OLD
        assert runs == (image, SCRIPT if complete == 4 else OLD_SCRIPT)

    monkeypatch.setattr(host_files, "atomic_write", original)
    assert refresh(host.config, host.current) == list(HOST_FILES[complete:])
    assert _launcher_runs(host.control) == (NEW, SCRIPT)


def _conf_lines(lines: int):
    def change(host):
        rows = [b"dvt", OLD.encode(), b"/var/lib/docker", b"", b"8888", PIN_LINE, b"extra"]
        atomic_write(host.control / "launch-host.conf", b"\n".join(rows[:lines]) + b"\n")

    return change


def _unterminated(host):
    atomic_write(host.control / "launch-host.conf", _conf(OLD, 6).rstrip(b"\n"))


def _conf_mode(host):
    (host.control / "launch-host.conf").chmod(0o644)


def _script_link(host):
    target = host.data / "elsewhere.py"
    atomic_write(target, OLD_SCRIPT)
    (host.control / "host_bootstrap.py").unlink()
    (host.control / "host_bootstrap.py").symlink_to(target)


def _no_script(host):
    (host.control / "host_bootstrap.py").unlink()


def _image_rejected_by_the_shell(host):
    host.current["images"]["installation_manager"] = (
        "registry.example.com/dvt/Installation-Manager@sha256:" + "b" * 64
    )
    _commit(host)


def _other_instance(host):
    atomic_write(
        host.control / "host.json",
        json.dumps({**host.saved, "instance": str(uuid4())}).encode(),
    )


def _manifest(installer: str = NEW, launcher: bytes = SCRIPT, platform: str = "linux/amd64"):
    manifest = make_manifest(make_compose(installer), reference=installer)
    manifest["platforms"]["linux/amd64"]["bootstrap"] = {
        "url": "https://releases.example.com/host_bootstrap.py",
        "size": len(launcher), "digest": digest_of(launcher),
    }
    manifest["platforms"] = {platform: manifest["platforms"]["linux/amd64"]}
    return sign_manifest(manifest)[1]


def _staging(host, operation: str) -> Path:
    directory = host.data / ".installation-state" / "artifacts" / "staging" / operation
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    return directory


def _save(host, signed: bytes, where: str, *, commit: bool = True) -> None:
    if commit:
        host.current["manifest_digest"] = digest_of(signed)
        _commit(host)
    if where == "cache":
        directory = host.control / "release-catalog"
        directory.mkdir(mode=0o700, exist_ok=True)
        atomic_write(directory / f"{digest_of(signed)[7:]}.json", signed)
    elif where == "operation":
        atomic_write(_staging(host, host.operation) / "manifest.json", signed)
    else:
        authorized = str(uuid4())
        host.current["authorized_operation"] = authorized
        _commit(host)
        atomic_write(_staging(host, authorized) / "manifest.json", signed)


def _published_launcher_differs(host):
    _save(host, _manifest(launcher=OLD_SCRIPT), "cache")


def _staged_launcher_differs(host):
    _save(host, _manifest(), "operation")
    atomic_write(_staging(host, host.operation) / "bootstrap.sh", OLD_SCRIPT)


def _manifest_without_the_platform(host):
    _save(host, _manifest(platform="linux/arm64"), "cache")


@pytest.mark.parametrize(("change", "reason"), [
    (_conf_lines(4), "launch_config_invalid"),
    (_conf_lines(7), "launch_config_invalid"),
    (_unterminated, "launch_config_invalid"),
    (_conf_mode, "launch_config_invalid"),
    (_script_link, "launch_config_invalid"),
    (_no_script, "launch_config_invalid"),
    (_image_rejected_by_the_shell, "launch_config_invalid"),
    (_other_instance, "launch_config_invalid"),
    (_published_launcher_differs, "launcher_mismatch"),
    (_staged_launcher_differs, "launcher_mismatch"),
    (_manifest_without_the_platform, "manifest_unavailable"),
])
def test_refusal_changes_nothing(tmp_path, monkeypatch, change, reason):
    host = _host(tmp_path)
    change(host)
    before = _tree(host.control)
    names = _writes(monkeypatch)
    for check in (status, refresh):
        with pytest.raises(HostFilesRefused) as refused:
            check(host.config, host.current)
        assert refused.value.reason == reason
    assert names == []
    assert _tree(host.control) == before


@pytest.mark.parametrize("where", ["cache", "operation", "authorized"])
def test_published_launcher_is_accepted_wherever_the_committed_manifest_is_saved(
    tmp_path, where,
):
    host = _host(tmp_path)
    _save(host, _manifest(), where)
    if where == "operation":
        atomic_write(_staging(host, host.operation) / "bootstrap.sh", SCRIPT)
    refresh(host.config, host.current)
    assert _launcher_runs(host.control) == (NEW, SCRIPT)


def test_manifest_with_another_digest_is_ignored(tmp_path):
    host = _host(tmp_path)
    good = _manifest()
    _save(host, good, "operation")
    # A file under the committed digest's name whose bytes are another manifest's.
    wrong = _manifest(launcher=OLD_SCRIPT)
    directory = host.control / "release-catalog"
    directory.mkdir(mode=0o700)
    atomic_write(directory / f"{digest_of(good)[7:]}.json", wrong)
    refresh(host.config, host.current)
    assert _launcher_runs(host.control) == (NEW, SCRIPT)


@pytest.mark.parametrize("case", ["other_installer", "wrong_digest_only", "no_digest"])
def test_own_launcher_is_saved_when_no_manifest_publishes_this_installer(tmp_path, case):
    host = _host(tmp_path)
    if case == "other_installer":
        # A baseline or local-image install runs another image than its manifest names.
        _save(host, _manifest(installer=OLD, launcher=OLD_SCRIPT), "cache")
    elif case == "wrong_digest_only":
        _save(host, _manifest(launcher=OLD_SCRIPT), "cache", commit=False)
        host.current["manifest_digest"] = "sha256:" + "d" * 64
        _commit(host)
    refresh(host.config, host.current)
    assert _launcher_runs(host.control) == (NEW, SCRIPT)
