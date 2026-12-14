"""Carry the confirmed host configuration across a signed release transition."""

from pathlib import Path
from uuid import UUID

from core.settings_contract import DeploymentConfig

from ..domain.operation_state import InstanceIdentity
from ..domain.release_manifest import strict_json
from ..host_bootstrap import CONTROL
from .deployment_host import equivalent, observed, project, resolved
from .staging_artifacts import read_artifact
from .staging_compose import compose_error


def committed_settings(identity: InstanceIdentity) -> dict | None:
    raw = read_artifact(Path(identity.data_dir) / CONTROL / "current-release.json", 256 * 1024)
    if raw is None:
        return None
    source = strict_json(raw)
    saved = source.get("deployment_settings")
    if saved is not None and source.get("instance") != str(identity.instance_id):
        raise compose_error("The saved settings belong to another installation")
    return saved


def project_settings(saved: dict | None, env: dict[str, str], *models: dict) -> None:
    """Only typed settings can override the verified template, before hashing its model."""
    if saved is None:
        return
    try:
        if saved["version"] != 1 or not UUID(saved["revision"]).int:
            raise ValueError
        config = DeploymentConfig.model_validate(saved["config"])
        if (
            config.workers.count != int(env["DVT_TASK_WORKERS_COUNT"])
            or config.network.public_urls != env["DVT_PUBLIC_URL"].split(";")
            or config.network.bindings[0].port != int(env["DVT_EXTERNAL_PORT"])
        ):
            raise ValueError
        for model in models:
            ports = model["services"]["proxy"]["ports"]
            if not ports or any(
                int(port["target"]) != 80 or port.get("protocol", "tcp") != "tcp" for port in ports
            ):
                raise ValueError
            project(model, config)
            if not equivalent(config, resolved(model)):
                raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError, IndexError, OverflowError):
        raise compose_error(
            "The target release or saved environment conflicts with the confirmed settings"
        ) from None


def verify_settings(saved: dict | None, host) -> None:
    if saved is not None and not equivalent(
        DeploymentConfig.model_validate(saved["config"]),
        observed(host.containers()),
    ):
        raise ValueError("The deployed proxy or worker limits differ from the confirmed settings")
