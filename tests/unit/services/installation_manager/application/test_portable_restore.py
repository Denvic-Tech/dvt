import io
import os
import tarfile
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from services.installation_manager.application import portable_restore
from services.installation_manager.domain.operation_state import (
    ArtifactKind,
    Checkpoint,
    InstanceIdentity,
    Observation,
    OperationKind,
    OperationRequest,
    OperationStage,
    ReleasePin,
)
from services.installation_manager.domain.release_manifest import canonical_json, digest_of
from services.installation_manager.host_bootstrap import atomic_write
from services.installation_manager.infrastructure import maintenance_archive
from services.installation_manager.infrastructure.maintenance_host import PG_TARGET
from services.installation_manager.infrastructure.operation_store import OperationStore
from services.installation_manager.infrastructure.staging_artifacts import artifact_directory


def _archive(path, members):
    with tarfile.open(path, "w:gz") as tar:
        for name, kind, value in members:
            member = tarfile.TarInfo(name)
            member.type = kind
            if member.isdir():
                # A directory without the search bit is readable by root only.
                member.mode = 0o755
            if member.isfile():
                member.size = len(value)
                tar.addfile(member, io.BytesIO(value))
            else:
                member.linkname = value
                tar.addfile(member)


@pytest.mark.parametrize(
    "members",
    [
        [("../escape", tarfile.REGTYPE, b"payload")],
        [
            ("parent", tarfile.SYMTYPE, "target"),
            ("target", tarfile.DIRTYPE, ""),
            ("parent/escape", tarfile.REGTYPE, b"payload"),
        ],
        [
            ("first", tarfile.SYMTYPE, "second"),
            ("second", tarfile.SYMTYPE, "first"),
        ],
        [
            ("a", tarfile.LNKTYPE, "../foreign"),
        ],
    ],
)
def test_extraction_rejects_unsafe_archive_before_writing(tmp_path, members):
    output = tmp_path / "output"
    output.mkdir()
    archive = tmp_path / "data.tar.gz"
    _archive(archive, members)

    with pytest.raises(ValueError):
        portable_restore.extract_data(archive, output)

    assert not list(output.iterdir())
    assert not (tmp_path / "escape").exists()


def test_extraction_preserves_regular_data_and_safe_hardlinks(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    archive = tmp_path / "data.tar.gz"
    _archive(archive, [
        ("extensions", tarfile.DIRTYPE, ""),
        ("extensions/input.txt", tarfile.REGTYPE, b"restored data"),
        ("extensions/link.txt", tarfile.LNKTYPE, "extensions/input.txt"),
    ])

    portable_restore.extract_data(archive, output)

    assert (output / "extensions" / "link.txt").read_bytes() == b"restored data"
    if os.name == "posix":
        assert (output / "extensions" / "input.txt").samefile(output / "extensions" / "link.txt")


def test_confirmed_manifest_is_bound_to_copy_time_and_artifacts(tmp_path, monkeypatch):
    monkeypatch.setattr(portable_restore, "safe_path", lambda value: value)
    tmp_path.chmod(0o700)
    backup_id = uuid4()
    now = datetime.now(UTC).isoformat()
    files = {
        "database.dump": b"fixture-synthetic-db",
        "globals.sql": b"-- PostgreSQL database cluster dump\n"
                       b"-- PostgreSQL database cluster dump complete\n",
    }
    for name, value in files.items():
        (tmp_path / name).write_bytes(value)
        (tmp_path / name).chmod(0o600)
    archive = tmp_path / "data.tar.gz"
    for name in (".bootstrap", ".installation-state"):
        (tmp_path / name).mkdir()
    _archive(archive, [
        (name, tarfile.REGTYPE, b"protected-data")
        for name in sorted(maintenance_archive.REQUIRED_FILES)
    ])
    archive.chmod(0o600)
    manifest = {
        "format_version": 1, "operation_id": str(backup_id), "backup_id": str(backup_id),
        "instance_id": str(uuid4()), "compose_project": "a-project",
        "created_at": now, "source_revision": "0070", "source_digest": "sha256:" + "a" * 64,
        "artifacts": {
            name: maintenance_archive._fingerprint(tmp_path / name)
            for name in maintenance_archive.FILES
        },
    }
    content = canonical_json(manifest)
    (tmp_path / "manifest.json").write_bytes(content)
    (tmp_path / "manifest.json").chmod(0o600)

    metadata, public = portable_restore.inspect_copy(tmp_path)
    assert public["manifest_digest"] == digest_of(content)
    assert public["created_at"] == now
    assert "artifacts" not in public
    maintenance_archive.verify_copy_files(tmp_path, metadata)
    (tmp_path / "database.dump").write_bytes(b"fixture-synthetic-dB")
    with pytest.raises(ValueError, match="committed digests"):
        maintenance_archive.verify_copy_files(tmp_path, metadata)
    assert (tmp_path / "manifest.json").read_bytes() == content


_COMMITTED = "docker.io/library/installer@sha256:" + "c" * 64
_SWITCHED = "docker.io/library/installer@sha256:" + "e" * 64


@pytest.mark.parametrize(("observed", "copy", "accepted"), [
    (_COMMITTED, _COMMITTED, True),
    # A copy taken after an installer switch: the observation names the running target installer.
    (_SWITCHED, _COMMITTED, True),
    # The copy must name the installer of the saved source release.
    (_COMMITTED, _SWITCHED, False),
])
def test_source_binds_the_copy_installer_to_the_saved_release(
    tmp_path, observed, copy, accepted,
):
    tmp_path.chmod(0o700)
    scratch, destination = tmp_path / "scratch", tmp_path / "dvt"
    control = scratch / ".bootstrap"
    control.mkdir(parents=True, mode=0o700)
    identity = InstanceIdentity(
        uuid4(), str(destination), "restore", "127.0.0.1", 18888, "http://localhost",
    )
    store = OperationStore.for_host(scratch)
    store.establish_identity(identity)
    source_pin = ReleasePin("dvt-1.25.0", "sha256:" + "a" * 64)
    operation = store.admit(
        OperationRequest(OperationKind.UPDATE, ReleasePin("dvt-1.26.0", "sha256:" + "b" * 64)),
        idempotency_key="update",
    )
    with store.claim(operation.id) as owner:
        for stage in (
            OperationStage.PREPARING, OperationStage.PREPARED, OperationStage.MAINTENANCE,
        ):
            owner.checkpoint(Checkpoint(stage))
        owner.checkpoint(Checkpoint(OperationStage.BACKUP, observation=Observation(
            source_revision="0070", source_digest=source_pin.manifest_digest,
        )))
    postgres = "docker.io/library/postgres@sha256:" + "d" * 64
    images = {"installation_manager": _COMMITTED, "postgres": postgres}
    compose = canonical_json({"name": "restore", "services": {
        "installation_manager": {"image": _COMMITTED},
        "postgres": {"image": postgres, "environment": {}, "volumes": [{
            "type": "bind", "source": str(destination / "pgdata"), "target": PG_TARGET,
        }]},
    }})
    env = b"FIXTURE=1\n"
    atomic_write(scratch / "docker-compose.yaml", compose)
    atomic_write(scratch / ".env", env)
    atomic_write(control / "host.json", canonical_json({
        "instance": str(identity.instance_id), "data": str(destination), "project": "restore",
        "address": "127.0.0.1", "port": 18888, "public_url": "http://localhost",
    }))
    atomic_write(control / "current-release.json", canonical_json({
        "instance": str(identity.instance_id), "release_id": source_pin.release_id,
        "manifest_digest": source_pin.manifest_digest, "revision": "0070",
        "compose_digest": digest_of(compose), "config_digest": digest_of(env),
        "images": {**images, "migrate": _COMMITTED},
    }))
    observation = {
        "operation_id": str(operation.id), "instance_id": str(identity.instance_id),
        "source_revision": "0070", "source_digest": source_pin.manifest_digest,
        "source_images": {**images, "installation_manager": observed},
        "compose_project": "restore", "profiles": [], "containers": {},
        "layout": {"postgres_data": "pgdata", "separate_filesystem": False},
        "backup_id": str(operation.id),
    }
    staging = artifact_directory(store, ArtifactKind.STAGING, operation.id)
    atomic_write(staging / "maintenance.json", canonical_json(observation))
    metadata = {
        "format_version": 1, "created_at": datetime.now(UTC).isoformat(), "artifacts": {},
        **observation, "source_images": {**images, "installation_manager": copy},
    }
    if accepted:
        pgdata, image, *_ = portable_restore._source(scratch, destination, metadata)
        assert (pgdata, image) == (scratch / "pgdata", postgres)
    else:
        with pytest.raises(ValueError, match="saved source instance do not match"):
            portable_restore._source(scratch, destination, metadata)
