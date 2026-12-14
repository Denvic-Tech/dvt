"""Image entrypoints for the candidate web manager, bootstrap and executor."""

from __future__ import annotations

import os
import secrets
import ssl
import sys
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import uvicorn

from .application.application_apply import ApplicationApply
from .application.host_takeover import after_executor
from .application.installer_step import (
    InstallerSwitchError,
    Settle,
    force_return,
    settle_files,
    settle_journal,
)
from .application.legacy_import import PLAN as LEGACY_IMPORT, return_to_legacy
from .application.maintenance_backup import MaintenanceBackup
from .application.recovery import cancel_preparation
from .application.restore_runtime import RestoreRuntime
from .candidate_api import create_app
from .candidate_auth import CandidateAuth
from .candidate_executor import _probe, execute
from .domain.operation_state import ArtifactKind, InstanceIdentity, OwnershipConflict
from .host_bootstrap import (
    CONTROL,
    atomic_write,
    launch_after_executor,
    load_host,
    resume_host,
)
from .infrastructure.installer_snapshot import UnreadableSwitchRecord, read_record
from .infrastructure.operation_files import _require_regular_file
from .infrastructure.operation_store import FORMAT_VERSION, OperationStore

# Actions that run as the operation's executor. Each settles the installer switch before it
# opens the journal, which may be the other installer's, and again when it ends.
EXECUTOR_ACTIONS = frozenset({
    "candidate-executor",
    "candidate-cancel-preparation",
    "candidate-recover-manager",
    "candidate-return-to-source",
    "candidate-restore-start",
    "candidate-maintenance",
    "candidate-maintenance-extend",
    "candidate-maintenance-defer",
})


def _store(config: dict) -> OperationStore:
    store = OperationStore.for_host(Path(config["data"]))
    expected = _identity(config)
    if store.identity() != expected:
        # A confirmed URL is written to host.json before the final journal transaction.
        # Only resume that precise interrupted commit, never another host or project.
        from .application.deployment_settings import DeploymentSettings
        from .application.restore_network import interrupted_remap

        if interrupted_remap(store, expected):
            return store
        active = DeploymentSettings(config, store).pending()
        if (
            not active or active.phase not in {"commit", "reopen"}
            or active.operation.group != "network"
            or active.operation.after.network.public_urls[0] != expected.public_url
            or store.identity() != replace(
                expected, public_url=active.operation.before.network.public_urls[0]
            )
        ):
            raise ValueError("The journal does not belong to the configured instance")
    return store


def _identity(config: dict) -> InstanceIdentity:
    return InstanceIdentity(
        UUID(config["instance"]),
        config["data"],
        config["project"],
        config["address"],
        config["port"],
        config["public_url"],
    )


def _tls(directory: Path) -> dict[str, str]:
    for name in ("cert.pem", "key.pem", "ca.pem"):
        _require_regular_file((directory / name).lstat())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(directory / "cert.pem", directory / "key.pem")
    # Test that the supplied CA and localhost identity can complete a TLS handshake.
    client = ssl.create_default_context(cafile=directory / "ca.pem")
    server_in, server_out, client_in, client_out = (ssl.MemoryBIO() for _ in range(4))
    connection = (
        (context.wrap_bio(server_in, server_out, server_side=True), server_out, client_in),
        (
            client.wrap_bio(client_in, client_out, server_hostname="localhost"),
            client_out,
            server_in,
        ),
    )
    for _ in range(8):
        ready = 0
        for endpoint, outgoing, incoming in connection:
            try:
                endpoint.do_handshake()
                ready += 1
            except ssl.SSLWantReadError:
                pass
            if data := outgoing.read():
                incoming.write(data)
        if ready == 2:
            return {
                "ssl_certfile": str(directory / "cert.pem"),
                "ssl_keyfile": str(directory / "key.pem"),
            }
    raise ValueError("The localhost certificate could not complete a TLS handshake")


def _execute_action(
    action: str, config: dict, store: OperationStore, operation_id: UUID,
) -> Settle | None:
    """Run one executor action; return Settle.STOP when it must not be settled again."""
    if action == "candidate-executor":
        return execute(config, store, operation_id)
    if action == "candidate-cancel-preparation":
        cancel_preparation(config, store, operation_id)
    elif action == "candidate-recover-manager":
        ApplicationApply(store, config, _probe).recover_manager(operation_id)
    elif action == "candidate-return-to-source":
        directory = store.artifact_path(ArtifactKind.STAGING, operation_id)
        if (directory / LEGACY_IMPORT).is_file():
            return_to_legacy(config, store, operation_id)
        else:
            ApplicationApply(store, config, _probe).return_to_source(operation_id)
    elif action == "candidate-restore-start":
        RestoreRuntime(store, config, _probe).execute(operation_id, authorize=True)
    else:
        MaintenanceBackup(store, config).execute(
            operation_id,
            confirm=action == "candidate-maintenance",
            extend=action == "candidate-maintenance-extend",
            defer=action == "candidate-maintenance-defer",
        )
        # A deferral ended before migration: the settle returns to the previous installer.
        if settle_journal(config, store) is Settle.STOP:
            return Settle.STOP
        operation = store.get(operation_id)
        if operation is not None and operation.observation.backup_id == operation.id:
            return execute(config, store, operation.id)
    return None


def _run_executor(action: str, config: dict, operation_id: UUID) -> None:
    # The journal may belong to the other installer until the files are settled, so the
    # store is opened only after settle_files.
    if settle_files(config) is Settle.STOP:
        return
    store = _store(config)
    if settle_journal(config, store) is Settle.STOP and not (
        # This installer just finished the return of an interrupted switch and recorded its
        # outcome, so the operation is its own again and still before preparation. A cancel
        # the operator sent is carried out; any other action waits for the next request.
        action == "candidate-cancel-preparation"
        and read_record(Path(config["data"])) is None
    ):
        return
    if (
        _execute_action(action, config, store, operation_id) is not Settle.STOP
        # Performs a return decided during the action and the commit after success.
        and settle_journal(config, store) is Settle.CONTINUE
    ):
        # No switch is open now; the committed installer takes over the host files.
        after_executor(config, store)


def _resume(config: dict) -> None:
    """Start the executor that the host needs at boot; the executor settles any switch.

    The same decision as the host launcher's ``resume``: the journal is read with plain SQL
    only, because it may be another installer's.
    """
    if resume_host(config, contained=True):
        raise SystemExit(1)


def _force_return(config: dict) -> None:
    try:
        force_return(config)
    except (InstallerSwitchError, UnreadableSwitchRecord, OwnershipConflict) as error:
        message = " ".join(str(error).split()) or type(error).__name__
        sys.stderr.write(f"The forced installer return was refused: {message}\n")
        raise SystemExit(1) from None


def run(action: str, data: Path, operation_id: str | None = None) -> None:
    os.umask(0o077)
    config = load_host(data)
    if action == "installer-resume":
        _resume(config)
        return
    if action == "installer-force-return":
        _force_return(config)
        return
    directory = data / CONTROL
    tls = {}
    if (
        action in {"candidate-init", "candidate-inspect", "candidate-web"}
        and config.get("manager_http") is not True
    ):
        tls = _tls(directory)
    if action == "candidate-init":
        OperationStore.for_host(data).establish_identity(_identity(config))
        for name, contents in (
            ("machine-token", secrets.token_urlsafe(32).encode()),
            ("session-key", secrets.token_bytes(32)),
        ):
            if not (directory / name).exists():
                atomic_write(directory / name, contents)
        return
    if action in EXECUTOR_ACTIONS and operation_id is not None:
        _run_executor(action, config, UUID(operation_id))
        return
    store = _store(config)
    if action in {"candidate-inspect", "candidate-inspect-wizard"}:
        CandidateAuth(config)
        sys.stdout.write(f"{FORMAT_VERSION}\n")
        return
    if action == "candidate-pair":
        sys.stdout.write(CandidateAuth(config).issue_pairing() + "\n")
    elif action == "candidate-executor-handoff" and operation_id is not None:
        launch_after_executor(config, str(UUID(operation_id)))
    elif action == "candidate-web":
        path = Path(os.environ.get("UPDATE_SERVICE_STATIC_DIR", "/static"))
        app = create_app(config, store, path)
        uvicorn.run(
            app, host="0.0.0.0", port=8000, access_log=False, proxy_headers=False, **tls
        )
    else:
        raise ValueError("Unknown installation manager mode")
