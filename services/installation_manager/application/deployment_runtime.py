"""Host effects for a settings operation against the installed release."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from uuid import UUID

from core.settings_contract import DeploymentConfig, SettingsOperation, SettingsPreview

from ..domain.operation_state import ArtifactKind
from ..domain.release_manifest import canonical_json, digest_of, strict_json
from ..host_bootstrap import CONTROL, atomic_write, docker, load_host, manager_origin
from ..infrastructure.application_host import DATABASE_ID, _env, _healthy
from ..infrastructure.deployment_host import (
    WORKER,
    DeploymentError,
    equivalent,
    observed,
    project,
    resolved,
)
from ..infrastructure.maintenance_database import pause_workers_sql, resume_workers_sql
from ..infrastructure.maintenance_host import ComposeMaintenanceHost
from ..infrastructure.staging_artifacts import (
    MAX_CONFIG_BYTES,
    artifact_directory,
    read_artifact,
    write_artifact,
)
from ..infrastructure.staging_compose import COMPOSE_LIMIT
from ..infrastructure.staging_docker import _compose_value
from .application_apply import _compose_literal, _dotenv
from .host_takeover import _launch_lock
from .legacy_adopt import _containers

RELEASE = Path(CONTROL) / "current-release.json"
COMPOSE = "docker-compose.yaml"
LIMIT = 8 * COMPOSE_LIMIT
# Probe the proxy from the installation network. Browser access is confirmed separately.
PROBE = """
import json, urllib.request
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
    'http://proxy/api/health', timeout=3
) as response:
    if response.status != 200 or json.load(response) != {'status':'ok'}:
        raise SystemExit(1)
"""


def _read(path: Path, limit: int = MAX_CONFIG_BYTES) -> bytes:
    data = read_artifact(path, limit)
    if data is None:
        raise DeploymentError(
            "The installed release is incomplete. Check the Installation Manager."
        )
    return data


def _working_files(data: Path) -> tuple[dict, bytes, bytes]:
    current = strict_json(_read(data / RELEASE))
    compose = _read(data / COMPOSE, LIMIT)
    env = _read(data / ".env")
    if (
        digest_of(env) != current["config_digest"]
        or digest_of(compose) != current["compose_digest"]
    ):
        raise DeploymentError(
            "Local edits to .env or docker-compose.yaml conflict with the confirmed release. "
            "Restore the verified files before applying settings."
        )
    return current, compose, env


def _environment(env: bytes, config: DeploymentConfig, gateway: dict, recycle: str | None) -> bytes:
    # Preserve all unrelated keys, quoting and literal secrets byte for byte.
    patch = {
        "DVT_TASK_WORKERS_COUNT": str(config.workers.count),
        "DVT_EXTERNAL_PORT": str(config.network.bindings[0].port),
        "DVT_PUBLIC_URL": ";".join(config.network.public_urls),
        "DVT_COOKIE_SECURE": gateway.get("GATEWAY_COOKIE_SECURE", "false"),
    }
    if recycle is not None:
        if not recycle.isdecimal():
            raise DeploymentError("The worker environment contains an invalid process limit")
        patch["CELERY_WORKER_MAX_TASKS_PER_CHILD"] = recycle
    lines = [
        line for line in env.splitlines() if line.partition(b"=")[0].decode().strip() not in patch
    ]
    return b"".join(line + b"\n" for line in lines) + _dotenv(patch)


class DeploymentRuntime:
    def __init__(self, config, store):
        self.config = config
        self.data = Path(config["data"])
        self.store = store

    def inspect(self) -> tuple[str, DeploymentConfig, DeploymentConfig]:
        current, compose, _ = _working_files(self.data)
        if current["instance"] != self.config["instance"] or current["format_version"] != 1:
            raise DeploymentError("The installed release does not match this manager")
        model = _compose_value(strict_json(compose))
        roles = _containers(self.config["project"])
        for name in ("gateway", WORKER, "postgres", "proxy"):
            if not roles.get(name) or any(
                row["Config"]["Image"] != current["images"][name] for row in roles[name]
            ):
                raise DeploymentError(f"Check the installed image and health of {name}")
        actual = observed(roles)
        saved = current.get("deployment_settings")
        if saved:
            if saved["version"] != 1:
                raise DeploymentError("Upgrade the Installation Manager to read these settings")
            confirmed = DeploymentConfig.model_validate(saved["config"])
            if not equivalent(confirmed, resolved(model)):
                raise DeploymentError("The saved settings and installed Compose file disagree")
        else:
            confirmed = resolved(model)
            # Docker publishes one unqualified legacy port on one or both IP families.
            ports = model["services"]["proxy"]["ports"]
            if (
                len(ports) == 1
                and not ports[0].get("host_ip")
                and all(
                    row.address in {"::", "0.0.0.0"} and row.port == int(ports[0]["published"])
                    for row in actual.network.bindings
                )
            ):
                confirmed.network.bindings = actual.network.bindings
        if confirmed.network.public_urls[0] != self.store.identity().public_url:
            raise DeploymentError("The confirmed URL disagrees with the installation identity")
        # Bind review to both the current release and any observed local change.
        revision = digest_of(canonical_json([current, actual.model_dump()]))
        return revision, confirmed, actual

    def verify_capacity(self, workers) -> None:
        info = json.loads(docker("info", "--format", "{{json .}}", timeout=10).stdout)
        if workers.count > info["MemTotal"] // (6 * 1024**2):
            raise DeploymentError("The host cannot allocate the Docker minimum memory per worker")
        if workers.cpu_limit and workers.cpu_limit > info["NCPU"]:
            raise DeploymentError("CPU limit exceeds the available host CPUs")
        if workers.memory_mib and workers.memory_mib * 1024**2 > info["MemTotal"]:
            raise DeploymentError("The memory limit exceeds total host RAM")

    def _compose(self, path: Path, *args, timeout=15):
        return docker(
            "compose",
            "--project-name",
            self.config["project"],
            "--project-directory",
            str(self.data),
            "--env-file",
            "/dev/null",
            "--file",
            str(path),
            *args,
            timeout=timeout,
        )

    def stage(self, operation: SettingsOperation, preview: SettingsPreview) -> dict[str, str]:
        current, compose, env = _working_files(self.data)
        directory = artifact_directory(self.store, ArtifactKind.STAGING, operation.id)
        old = _compose_value(strict_json(compose))
        roles = _containers(self.config["project"])
        # Keep an explicit recycling override even if the old image got it from an env file.
        key = "CELERY_WORKER_MAX_TASKS_PER_CHILD"
        overrides = (
            {_env(row).get(key) for row in roles[WORKER]}
            if operation.group == "workers"
            else {None}
        )
        if len(overrides) != 1:
            raise DeploymentError("Worker environments disagree. Reconcile them before applying.")
        if (override := overrides.pop()) is not None:
            old["services"][WORKER]["environment"][key] = override

        original_workers = canonical_json([row["Id"] for row in roles[WORKER]])
        write_artifact(directory / "worker-ids", original_workers)
        files = {"worker-ids": digest_of(original_workers)}
        for name, target in (("before", preview.before), ("after", preview.after)):
            model = deepcopy(old)
            project(model, target)
            content = canonical_json(_compose_literal(model))
            path = directory / name
            write_artifact(path, content)
            effective = _compose_value(
                json.loads(self._compose(path, "config", "--format", "json").stdout)
            )
            if not equivalent(resolved(effective), target):
                raise DeploymentError(
                    "Compose did not resolve the requested bindings or worker limits"
                )
            if name == "after":
                updated = _environment(
                    env, target, model["services"]["gateway"]["environment"], override
                )
                write_artifact(directory / "environment", updated)
                files["environment"] = digest_of(updated)
            files[name] = digest_of(content)
        # Pin all remaining release inputs, including the database identity, until commit.
        files["current"] = digest_of(canonical_json(current))
        return files

    def _artifact(self, change, name):
        path = self.store.artifact_path(ArtifactKind.STAGING, change.operation.id) / name
        content = _read(path, LIMIT)
        if digest_of(content) != change.files[name]:
            raise DeploymentError("The staged settings changed")
        return path, content

    def switch(self, change, *, rollback=False):
        current, _, _ = _working_files(self.data)
        if digest_of(canonical_json(current)) != change.files["current"]:
            raise DeploymentError("The installed release changed")
        path, _ = self._artifact(change, "before" if rollback else "after")
        op = change.operation
        target = op.before if rollback else op.after
        args = ["up", "--detach", "--pull", "never", "--no-build", "--no-deps"]
        if op.group == "workers":
            if not change.drain and not rollback:
                args.append("--no-recreate")
            args.extend(("--scale", f"{WORKER}={target.workers.count}"))
        elif "gateway" in change.services:
            # A replacement Gateway can receive a new address. Restart the proxy's DNS view.
            args.append("--force-recreate")
        self._compose(path, *args, *change.services, timeout=90)

    def _database(self, roles: dict) -> str:
        (postgres,) = roles["postgres"]
        current = strict_json(_read(self.data / RELEASE))
        if (
            postgres["Config"]["Image"] != current["images"]["postgres"]
            or ComposeMaintenanceHost.sql(postgres["Id"], DATABASE_ID) != current["database"]
        ):
            raise DeploymentError("The installation database changed")
        return postgres["Id"]

    @staticmethod
    def _registered(roles: dict, *, idle: bool = False) -> bool:
        workers = [row for row in roles.get(WORKER, []) if row["State"]["Running"]]
        hosts = {row["Config"]["Hostname"] for row in workers}
        if not hosts or len(hosts) != len(workers):
            return False
        return (
            docker(
                "exec",
                roles["gateway"][0]["Id"],
                "python3",
                "-m",
                "services.gateway.deployment_probe",
                *(["--idle"] if idle else ["--exact"]),
                *sorted(hosts),
                check=False,
                timeout=15,
            ).returncode
            == 0
        )

    def drained(self, change, *, rollback: bool) -> bool:
        roles = _containers(self.config["project"])
        result = ComposeMaintenanceHost.sql(
            self._database(roles), pause_workers_sql(change.operation.id)
        )
        if result == "waiting":
            return False
        if result != "frozen":
            raise DeploymentError("Another operation owns worker admission")
        # During rollback new workers may never have registered. The durable gate already
        # verified final writes and excluded new task and extension work.
        if rollback:
            _, saved = self._artifact(change, "worker-ids")
            original = set(strict_json(saved))
            roles[WORKER] = [
                row for row in roles.get(WORKER, []) if row["Id"] in original and _healthy(row)
            ]
            if not roles[WORKER]:
                return True
        return self._registered(roles, idle=True)

    def reopen(self, operation_id: UUID) -> None:
        pg = self._database(_containers(self.config["project"]))
        if ComposeMaintenanceHost.sql(pg, resume_workers_sql(operation_id)) != "open":
            raise DeploymentError("Could not resume worker admission")

    def ready(self, group: str, target: DeploymentConfig) -> bool:
        roles = _containers(self.config["project"])
        current = strict_json(_read(self.data / RELEASE))
        if any(
            row["Config"]["Image"] != current["images"][role] or not _healthy(row)
            for role in ("gateway", "proxy", WORKER)
            for row in roles.get(role, [])
        ):
            return False
        if not equivalent(observed(roles), target):
            return False
        if group == "workers":
            return self._registered(roles)
        return (
            docker(
                "exec",
                roles["gateway"][0]["Id"],
                "python3",
                "-c",
                PROBE,
                check=False,
                timeout=8,
            ).returncode
            == 0
        )

    def commit(self, change) -> None:
        """Idempotent after a durable commit decision, even across individual file replaces."""
        op = change.operation
        _, compose = self._artifact(change, "after")
        _, env = self._artifact(change, "environment")
        current = strict_json(_read(self.data / RELEASE))
        if digest_of(canonical_json(current)) != change.files["current"] and current.get(
            "deployment_settings", {}
        ).get("revision") != str(op.id):
            raise DeploymentError("The release changed before the settings commit")
        for name, content, digest in (
            (COMPOSE, compose, "compose_digest"),
            (".env", env, "config_digest"),
        ):
            if digest_of(_read(self.data / name, LIMIT)) not in {
                current[digest],
                digest_of(content),
            }:
                raise DeploymentError("The working Compose inputs changed before commit")
            atomic_write(self.data / name, content)
            current[digest] = digest_of(content)
        current["deployment_settings"] = {
            "version": 1,
            "revision": str(op.id),
            "config": op.after.model_dump(),
        }
        atomic_write(self.data / RELEASE, canonical_json(current))
        if op.group == "network":
            with _launch_lock(self.config):
                host = load_host(self.data)
                if host["instance"] != self.config["instance"]:
                    raise DeploymentError("Host settings belong to another installation")
                if not host.get("manager_origins"):
                    host["manager_origins"] = [manager_origin(host)]
                urls = op.after.network.public_urls
                host.update(public_url=urls[0], public_urls=urls)
                atomic_write(self.data / CONTROL / "host.json", canonical_json(host))
                self.config.update(
                    public_url=urls[0], public_urls=urls, manager_origins=host["manager_origins"]
                )
