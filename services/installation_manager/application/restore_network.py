"""Explicitly remap unavailable local IPs before authorizing a portable restore."""

from __future__ import annotations

from contextlib import nullcontext
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel

from core.settings_contract import DeploymentConfig, HostInterface, NetworkSettings, ProxyBinding

from ..domain.operation_state import ArtifactKind, OperationStage
from ..domain.release_manifest import canonical_json, digest_of, strict_json
from ..host_bootstrap import CONTROL, atomic_write, load_host, manager_origin
from ..infrastructure.deployment_host import (
    DeploymentError,
    equivalent,
    interfaces,
    project,
    resolved,
    validate_network,
)
from ..infrastructure.staging_artifacts import MAX_CONFIG_BYTES, read_artifact

REMAP = "restore-addresses.json"
MARKER = "restored-data.json"
AUTHORIZED = "restore-authorization.json"


class RestoreAddresses(BaseModel):
    network: NetworkSettings
    interfaces: list[HostInterface]
    missing: list[str]
    replacements: dict[str, str]


def _read(path: Path) -> dict:
    content = read_artifact(path, MAX_CONFIG_BYTES)
    if content is None:
        raise DeploymentError("The recovery point is unavailable")
    return strict_json(content)


def _missing(network: NetworkSettings, detected: list[HostInterface]) -> list[str]:
    available = {row.address for row in detected}
    return sorted(
        {
            row.address
            for row in network.bindings
            if not ip_address(row.address).is_unspecified and row.address not in available
        }
    )


def _network(source: NetworkSettings, mapping: dict[str, str]) -> NetworkSettings:
    def redirect(origin: str) -> str:
        url = urlsplit(origin)
        if url.hostname not in mapping:
            return origin  # Keep DNS, NAT and reverse-proxy addresses unchanged.
        address = mapping[url.hostname]
        host = f"[{address}]" if ":" in address else address
        return f"{url.scheme}://{host}" + (f":{url.port}" if url.port else "")

    return NetworkSettings(
        bindings=[
            ProxyBinding(address=mapping.get(row.address, row.address), port=row.port)
            for row in source.bindings
        ],
        public_urls=[redirect(origin) for origin in source.public_urls],
    )


def _selection(directory: Path, marker: dict, saved: dict) -> dict[str, str]:
    if read_artifact(directory / REMAP, MAX_CONFIG_BYTES) is None:
        return {}
    selected = _read(directory / REMAP)
    if (
        selected["backup_digest"] != marker["manifest_digest"]
        or selected["revision"] != saved["revision"]
    ):
        raise DeploymentError("The network selection belongs to a different recovery point")
    return selected["replacements"]


def restore_addresses(
    config, store, operation_id: UUID, replacements=None
) -> RestoreAddresses | None:
    """A paired operator may edit only the unstarted restore's local address mapping."""
    # Reading interfaces must not claim the executor. Polling clients hide
    # recovery actions whenever the executor is busy.
    with store.deployment_lock() if replacements is not None else nullcontext():
        op = store.current_step(operation_id)
        if not op or op.stage is not OperationStage.BACKUP or op != store.active():
            raise DeploymentError("Select an unstarted restoration")
        directory = store.artifact_path(ArtifactKind.STAGING, op.id)
        marker = _read(directory / MARKER)
        if (directory / AUTHORIZED).exists() or not marker.get("database_and_files_verified"):
            raise DeploymentError("The restoration is already authorized or unverified")
        current = _read(Path(config["data"]) / CONTROL / "current-release.json")
        saved = current.get("deployment_settings")
        if saved is None:
            return None
        network = DeploymentConfig.model_validate(saved["config"]).network
        detected = interfaces(config)
        missing = _missing(network, detected)
        mapping = _selection(directory, marker, saved)
        if replacements is not None:
            if set(replacements) != set(missing) or not missing:
                raise DeploymentError("Select replacements for all unavailable addresses")
            available = {
                row.address for row in detected if not ip_address(row.address).is_unspecified
            }
            if not set(replacements.values()) <= available:
                raise DeploymentError("Select a detected host address")
            validate_network(config, _network(network, replacements), [])
            atomic_write(
                directory / REMAP,
                canonical_json(
                    {
                        "backup_digest": marker["manifest_digest"],
                        "revision": saved["revision"],
                        "replacements": replacements,
                    }
                ),
            )
            mapping = replacements
        return RestoreAddresses(
            network=network,
            interfaces=detected,
            missing=missing,
            replacements=mapping,
        )


def prepare_network(config, directory, marker, prior, model, *, starting: bool):
    saved = prior.get("deployment_settings")
    if saved is None:
        return None
    original = DeploymentConfig.model_validate(saved["config"])
    if saved["version"] != 1 or not equivalent(original, resolved(model)):
        raise DeploymentError("The backup network does not match its verified settings")
    mapping = _selection(directory, marker, saved)
    if starting:
        detected = interfaces(config)
        if set(_missing(original.network, detected)) != set(mapping):
            raise DeploymentError("Remap missing addresses in the independent Installation Manager")
        if not set(mapping.values()) <= {
            row.address for row in detected if not ip_address(row.address).is_unspecified
        }:
            raise DeploymentError("The replacement address is unavailable")
    if not mapping:
        return None
    target = DeploymentConfig(network=_network(original.network, mapping), workers=original.workers)
    if starting:
        validate_network(config, target.network, [])
    project(model, target)
    prior["deployment_settings"] = {
        "version": 1,
        "revision": marker["backup_id"],
        "config": target.model_dump(),
    }
    return target


def restore_intent(marker: dict, target: DeploymentConfig | None) -> dict[str, str]:
    intent = {"backup_digest": marker["manifest_digest"]}
    if target is not None:
        intent["network_digest"] = digest_of(canonical_json(target.network.model_dump()))
    return intent


def commit_network(config, store, operation_id, directory, prior, model, target):
    from .deployment_runtime import _environment

    data = Path(config["data"])
    source = read_artifact(directory / "restore-source.env", MAX_CONFIG_BYTES)
    if source is None or digest_of(source) != prior["config_digest"]:
        raise DeploymentError("The original restore environment is unavailable")
    updated = _environment(source, target, model["services"]["gateway"]["environment"], None)
    if read_artifact(data / ".env", MAX_CONFIG_BYTES) not in (source, updated):
        raise DeploymentError("The environment changed during restoration")
    atomic_write(data / ".env", updated)
    prior["config_digest"] = digest_of(updated)
    host = load_host(data)
    if not host.get("manager_origins"):
        host["manager_origins"] = [manager_origin(host)]
    urls = target.network.public_urls
    host.update(public_url=urls[0], public_urls=urls)
    atomic_write(data / CONTROL / "host.json", canonical_json(host))
    store.update_restore_origin(operation_id, urls[0])


def interrupted_remap(store, expected) -> bool:
    """Allow only the exact authorized URL while finalizing a verified remap."""
    from dataclasses import replace

    op = store.active()
    if not op or op.stage is not OperationStage.RESUMING:
        return False
    directory = store.artifact_path(ArtifactKind.STAGING, op.id)
    if not (directory / REMAP).exists() or not (directory / AUTHORIZED).exists():
        return False
    prior = _read(directory / "restore-source.json")
    saved = prior["deployment_settings"]
    marker = _read(directory / MARKER)
    mapping = _selection(directory, marker, saved)
    original = DeploymentConfig.model_validate(saved["config"])
    target = DeploymentConfig(network=_network(original.network, mapping), workers=original.workers)
    return (
        _read(directory / AUTHORIZED) == restore_intent(marker, target)
        and store.identity() == replace(expected, public_url=original.network.public_urls[0])
        and target.network.public_urls[0] == expected.public_url
    )
