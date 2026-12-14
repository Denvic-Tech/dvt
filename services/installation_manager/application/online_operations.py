"""Admit browser-selected pins and prepare them, and offline updates, in the detached executor."""

from __future__ import annotations

from pathlib import Path
from subprocess import SubprocessError

from ..domain.operation_state import (
    ArtifactKind,
    Checkpoint,
    CheckpointOutcome,
    FailureReason,
    OperationKind,
    OperationStage,
)
from ..domain.release_manifest import StagingError
from ..domain.services import generate_fernet_key, generate_password, resolve_auth_secrets
from ..host_bootstrap import CONTROL
from ..infrastructure.offline_host import local_trust
from ..infrastructure.staging_artifacts import read_artifact
from ..infrastructure.staging_commands import Deadline, RetryPolicy
from ..infrastructure.staging_docker import StagingDocker
from ..infrastructure.staging_downloads import ReleaseDownloader, https_origin
from ..infrastructure.staging_host import HostPaths, incompatible
from .offline_bundles import LocalOnly, _configuration, _preparer_version
from .verified_staging import VerifiedStaging


def initial_settings() -> dict[str, str]:
    return {
        "DVT_FERNET_KEY": generate_fernet_key(),
        **resolve_auth_secrets({}),
        **{name: generate_password()
        for name in (
            "DVT_POSTGRES_PASSWORD", "DVT_VALKEY_PASSWORD",
            "DVT_AI_MCP_INTERNAL_SECRET", "DVT_GRPC_FORWARD_SERVICE_TOKEN",
        )},
    }


def prepare_online(config, store, operation):
    """Prepare an online operation, or an offline update from its published bundle.

    An offline update gets here after the installer step: it is prepared with local images
    only and the same observation and arguments that the command-line tool uses in-process.
    """
    data = Path(config["data"])
    offline = operation.request.bundle_id is not None
    os_release = Path("/run/dvt-host-os")
    if offline and not os_release.is_file():
        os_release = Path("/etc/os-release")  # As offline_host.offline_ready reads it.
    paths = HostPaths(
        Path(config["temporary"]), Path(config["backup"]),
        containerd_root=Path(config["containerd_root"]) if config["containerd_root"] else None,
        os_release=os_release,
    )
    settings = (config.get("release_catalog") or {}) if offline else config["release_catalog"]
    ca = data / CONTROL / "release-catalog-ca.pem"
    try:
        trust = local_trust(data, settings.get("trust"))
        if offline:
            docker = StagingDocker(data, data / CONTROL / "docker", registry_hosts=frozenset())
            downloader = LocalOnly()
        else:
            docker = StagingDocker(
                data, data / CONTROL / "docker",
                registry_hosts=frozenset({
                    "docker.io", "cr.distribution.denvic.tech",
                    *settings.get("registry_hosts", ()),
                }),
            )
            downloader = ReleaseDownloader(
                frozenset({
                    https_origin(settings["origin"]), "https://raw.distribution.denvic.tech",
                    *settings.get("asset_origins", ()),
                }),
                ca_file=ca if read_artifact(ca, 128 * 1024) is not None else None,
            )
        source = None
        if operation.request.kind is OperationKind.UPDATE:
            source, _ = _configuration(config, store, Deadline(RetryPolicy(), paths.temporary), docker)
        manager = read_artifact(data / CONTROL / "current-manager", 4096)
        if manager is None and not offline:
            raise incompatible("The bootstrap manager digest is unavailable")
    except (OSError, ValueError, KeyError, RuntimeError, SubprocessError) as error:
        reason = error.reason if isinstance(error, StagingError) else FailureReason.INVALID_PACKAGE
        with store.claim(operation.id) as owner:
            current = store.get(operation.id)
            if current.stage in {OperationStage.ADMITTED, OperationStage.INSTALLER}:
                current = owner.checkpoint(Checkpoint(OperationStage.PREPARING))
            if current.stage is OperationStage.PREPARING:
                owner.checkpoint(Checkpoint(current.stage, CheckpointOutcome.BLOCKED, reason))
        return False

    try:
        VerifiedStaging(
            store, trust, downloader, docker, paths, _preparer_version(),
            http_manager=config.get("manager_http") is True,
            local_ui_image=config.get("local_ui_image"),
            local_manager_image=config.get("local_manager_image"),
        ).prepare(
            operation.id, "", observed=source, applied=source.pin if source else None,
            bootstrap_image=manager.decode("ascii").strip() if manager is not None else None,
        )
    except StagingError:
        return False
    return True


def is_online(store, operation) -> bool:
    if operation.request.bundle_id is not None or operation.request.config_id is None:
        return False
    marker = store.artifact_path(ArtifactKind.CONFIG, operation.request.config_id) / "operator.json"
    return read_artifact(marker, 32 * 1024) is not None
