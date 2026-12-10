"""The signed launcher asset must be the host bootstrap packaged in the installer image."""

import io
import re
import tarfile
from pathlib import Path, PurePosixPath

import pytest
from scripts.release import build_manifest
from scripts.release.launcher_gate import IMAGE_LAUNCHER, check_launcher, image_file

ROOT = Path(__file__).resolve().parents[4]
CONTAINER = "f" * 64
REFERENCE = "registry.example.test/dvt/installation_manager@sha256:" + "a" * 64


def archive(*members: tuple[tarfile.TarInfo, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as stream:
        for member, content in members:
            member.size = len(content) if member.isreg() else 0
            stream.addfile(member, io.BytesIO(content) if member.isreg() else None)
    return buffer.getvalue()


def regular(content: bytes, name: str = "host_bootstrap.py") -> tuple[tarfile.TarInfo, bytes]:
    return tarfile.TarInfo(name), content


class FakeDocker:
    def __init__(self, copied: bytes | Exception):
        self.copied = copied
        self.calls = []

    def __call__(self, *args: str) -> bytes:
        self.calls.append(args)
        if args[0] == "create":
            return CONTAINER.encode() + b"\n"
        if args[0] == "cp":
            if isinstance(self.copied, Exception):
                raise self.copied
            return self.copied
        return b""

    @property
    def removed(self) -> bool:
        return any(call[0] == "rm" and CONTAINER in call for call in self.calls)


def test_image_file_reads_one_regular_file_without_running_the_image():
    docker = FakeDocker(archive(regular(b"launcher")))
    assert image_file(docker, REFERENCE, IMAGE_LAUNCHER) == b"launcher"
    assert docker.calls[0] == ("create", "--platform", "linux/amd64", REFERENCE)
    assert docker.calls[1] == ("cp", f"{CONTAINER}:{IMAGE_LAUNCHER}", "-")
    assert docker.removed
    assert not any(call[0] in {"run", "start", "exec"} for call in docker.calls)


def symlink() -> tuple[tarfile.TarInfo, bytes]:
    member = tarfile.TarInfo("host_bootstrap.py")
    member.type = tarfile.SYMTYPE
    member.linkname = "/etc/passwd"
    return member, b""


@pytest.mark.parametrize("members", [
    pytest.param([regular(b"one"), regular(b"two", "other.py")], id="several"),
    pytest.param([symlink()], id="symlink"),
    pytest.param([regular(b"x" * 17)], id="over_limit"),
    pytest.param([], id="empty"),
])
def test_image_file_rejects_anything_but_one_small_regular_file(members):
    docker = FakeDocker(archive(*members))
    with pytest.raises(ValueError):
        image_file(docker, REFERENCE, IMAGE_LAUNCHER, limit=16)
    assert docker.removed


def test_image_file_removes_the_container_when_copy_fails():
    docker = FakeDocker(RuntimeError("cp failed"))
    with pytest.raises(RuntimeError):
        image_file(docker, REFERENCE, IMAGE_LAUNCHER)
    assert docker.removed


def test_check_launcher_accepts_only_identical_bytes():
    check_launcher(b"launcher\n", b"launcher\n")
    with pytest.raises(ValueError):
        check_launcher(b"launcher\n", b"launcher\r\n")


def test_image_launcher_is_the_signed_bootstrap_source():
    dockerfile = (ROOT / "services/installation_manager/Dockerfile").read_text(encoding="utf-8")
    workdir = re.findall(r"^WORKDIR\s+(\S+)$", dockerfile, re.MULTILINE)
    copies = re.findall(r"^COPY\s+(\S+)\s+(\S+)$", dockerfile, re.MULTILINE)
    assert workdir[-1] == "/app"
    assert ("services/installation_manager", "/app/services/installation_manager") in copies
    source = PurePosixPath(build_manifest.BOOTSTRAP)
    assert source.is_relative_to("services/installation_manager")
    assert PurePosixPath("/app") / source == PurePosixPath(IMAGE_LAUNCHER)
    assert (ROOT / build_manifest.BOOTSTRAP).is_file()
