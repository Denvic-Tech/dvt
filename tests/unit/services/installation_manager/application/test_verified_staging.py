from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from tests.data.installation_manager.verified_staging.fixtures import (
    BOOTSTRAP,
    CORE,
    NOW,
    ORIGIN,
    ROOT,
    SOURCE_IMAGE,
    TARGET_IMAGE,
    TEST_SECRET,
    make_compose,
    make_manifest,
    sign_manifest,
)

from services.installation_manager.application import application_apply, verified_staging
from services.installation_manager.application.verified_staging import VerifiedStaging
from services.installation_manager.domain.operation_state import (
    ArtifactKind,
    Checkpoint,
    CheckpointOutcome,
    FailureReason,
    InstanceIdentity,
    OperationConflict,
    OperationKind,
    OperationRequest,
    OperationStage,
    OwnershipConflict,
    ReleasePin,
)
from services.installation_manager.domain.release_manifest import (
    StagingError,
    canonical_json,
    digest_of,
)
from services.installation_manager.infrastructure import (
    application_host,
    staging_compose,
    staging_host,
)
from services.installation_manager.infrastructure.operation_store import OperationStore
from services.installation_manager.infrastructure.operator_wiring import operator_binds
from services.installation_manager.infrastructure.release_verification import TrustPolicy
from services.installation_manager.infrastructure.staging_artifacts import load_config, save_config
from services.installation_manager.infrastructure.staging_compose import ObservedRelease
from services.installation_manager.infrastructure.staging_docker import StagingDocker
from services.installation_manager.infrastructure.staging_host import (
    FilesystemBudget,
    HostPaths,
    check_filesystems,
)

TRUST = TrustPolicy({"beta-root": ROOT.public_key().public_bytes_raw()})
MANIFEST_URL = ORIGIN + "/manifest.json"
APP_PORT = 14080
MANAGER_PORT = 14888


def test_published_fixture_and_rotated_key() -> None:
    directory = Path(__file__).parents[4] / "data" / "installation_manager" / "verified_staging"
    trust_data = json.loads((directory / "trust.json").read_bytes())
    content = (directory / "manifest.json").read_bytes()
    pin = ReleasePin(trust_data["release_id"], trust_data["manifest_digest"])
    trust = TrustPolicy({key: bytes.fromhex(value) for key, value in trust_data["roots"].items()})
    verified = trust.verify(content, pin, now=NOW)
    assert verified.platforms["linux/amd64"].compose.digest == digest_of(
        (directory / "compose.yaml").read_bytes()
    )
    assert verified.platforms["linux/amd64"].bootstrap.digest == digest_of(
        (directory / "bootstrap.sh").read_bytes()
    )
    rotation = Ed25519PrivateKey.from_private_bytes(b"\x80" * 32)
    new_pin, new_content = sign_manifest(verified.model_dump(mode="json", by_alias=True), rotation)
    assert trust.verify(new_content, new_pin, now=NOW) == verified
    blocked = replace(
        trust, revoked_signers=frozenset({digest_of(rotation.public_key().public_bytes_raw())})
    )
    with pytest.raises(StagingError, match="trust chain"):
        blocked.verify(new_content, new_pin, now=NOW)
    assert blocked.verify(content, pin, now=NOW) == verified
    with pytest.raises(StagingError, match="validity interval"):
        trust.verify(content, pin, now=datetime(2030, 1, 1, tzinfo=UTC))


@pytest.mark.parametrize("mutation", ["sig", "key", "bytes", "duplicate", "release"])
def test_pin_and_trust_fail_closed(mutation: str) -> None:
    pin, content = sign_manifest(
        make_manifest(make_compose(TARGET_IMAGE, infrastructure=SOURCE_IMAGE))
    )
    obj = json.loads(content)
    if mutation in {"sig", "key"}:
        obj[{"sig": "manifest_signature", "key": "key_signature"}[mutation]] = "0" * 128
        content = canonical_json(obj)
        pin = replace(pin, manifest_digest=digest_of(content))
    elif mutation == "bytes":
        content += b"\n"
    elif mutation == "duplicate":
        content = b'{"payload":{},' + content[1:]
        pin = replace(pin, manifest_digest=digest_of(content))
    else:
        pin = replace(pin, release_id="another-release")
    with pytest.raises(StagingError) as error:
        TRUST.verify(content, pin, now=NOW)
    assert error.value.reason is FailureReason.INVALID_PACKAGE


class Artifacts:
    def __init__(self) -> None:
        self.content = {}
        self.requests = []

    def get(self, url, _limit, *, cwd, deadline):
        self.requests.append(url)
        value = self.content[url]
        if isinstance(value, Exception):
            raise value
        return value


class Docker:
    def __init__(self) -> None:
        self.config_calls = []
        self.running = []
        self.named = []
        self.pulls = []
        self.images = {SOURCE_IMAGE}
        self.pull_error = None
        self.bad_mcp = False
        self.binding_collision = False
        # False renders a Gateway-layout release: no MCP service, the Gateway gets only the flag.
        self.mcp_service = True

    def info(self, _deadline):
        return {
            "DockerRootDir": "/var/lib/docker",
            "OSType": "linux",
            "Architecture": "x86_64",
            "ServerVersion": "29.0.0",
            "NCPU": 4,
            "MemTotal": 8 * 1024**3,
        }

    def compose_version(self, _deadline):
        return "5.7.1"

    def config(self, _path, project, profiles, env, _deadline):
        self.config_calls.append((profiles, env.copy()))
        names = (*CORE, "dvt-ai-mcp") if profiles and self.mcp_service else CORE
        services = {
            name: {
                "image": SOURCE_IMAGE if name in {"postgres", "valkey"} else TARGET_IMAGE,
                "networks": {"default": None},
            }
            for name in names
        }
        for name, src, dest in (
            ("postgres", "/data/pgdata", "/var/lib/postgresql/data"),
            ("valkey", "/data/valkeydata", "/data"),
            ("installation_manager", "", "/dvt-lib"),
        ):
            services[name]["volumes"] = [
                {"type": "bind", "source": env["DVT_LIB_DIR"] + src, "target": dest}
            ]
        services["installation_manager"]["ports"] = [
            {
                "host_ip": "127.0.0.1",
                "published": str(MANAGER_PORT),
                "target": 8000,
            }
        ]
        services["proxy"]["ports"] = [
            {"host_ip": "127.0.0.1", "published": str(APP_PORT), "target": 80}
        ]
        if self.binding_collision:
            services["ui"]["ports"] = services["proxy"]["ports"]
        services["task-worker"]["deploy"] = {"replicas": int(env.get("DVT_TASK_WORKERS_COUNT", "1"))}
        services["gateway"]["environment"] = {
            "DVT_AI_MCP_ENABLED": env["DVT_AI_MCP_ENABLED"],
            "DVT_AI_MCP_INTERNAL_SECRET": env["DVT_AI_MCP_INTERNAL_SECRET"],
        } if self.mcp_service else {"DVT_AI_MCP_ENABLED": env["DVT_AI_MCP_ENABLED"]}
        if "dvt-ai-mcp" in services:
            services["dvt-ai-mcp"]["environment"] = {
                "DVT_AI_MCP_INTERNAL_SECRET": ""
                if self.bad_mcp
                else env["DVT_AI_MCP_INTERNAL_SECRET"]
            }
        return {
            "name": project,
            "services": services,
            "networks": {"default": {"name": project + "_default"}},
        }

    def containers(self, _project, _deadline):
        return self.running

    def containers_named(self, names, _deadline):
        return [container for container in self.named if container["Name"].removeprefix("/") in names]

    def inspect_image(self, image_id, _deadline):
        assert image_id == "image ID"
        return {"RepoDigests": [SOURCE_IMAGE]}

    def network(self, _name, _deadline):
        return None

    def check_registries(self, _refs, _info):
        pass

    def local_image(self, ref, _platform, _deadline, *, allow_index=False):
        return ref in self.images

    def pull(self, ref, _platform, _deadline):
        self.pulls.append(ref)
        if self.pull_error:
            raise self.pull_error
        self.images.add(ref)


@pytest.fixture
def setup(tmp_path, monkeypatch):
    store = OperationStore(tmp_path / "state")
    identity = InstanceIdentity(
        uuid4(), "/var/lib/dvt", "dvt_beta_stage", "127.0.0.1", MANAGER_PORT, "http://example.test"
    )
    store.establish_identity(identity)
    configure = save_config(
        store,
        {
            "DVT_PUBLIC_URL": "http://example.test/;https://extra.example.test",
            "DVT_AI_MCP_ENABLED": "true",
            "COMPOSE_PROFILES": "ai-mcp",
            "DVT_EXTERNAL_PORT": str(APP_PORT),
            "DVT_AI_MCP_INTERNAL_SECRET": TEST_SECRET,
        },
    )
    downloader, docker = Artifacts(), Docker()
    service = VerifiedStaging(
        store,
        TRUST,
        downloader,
        docker,
        HostPaths(tmp_path, tmp_path, os_release=tmp_path / "os-release"),
        "1.23.0",
    )
    monkeypatch.setattr(staging_host.os, "sched_getaffinity", lambda _: {0, 1, 2, 3}, raising=False)
    sysconf = {"SC_PHYS_PAGES": 8 * 1024**3 // 4096, "SC_PAGE_SIZE": 4096}
    monkeypatch.setattr(staging_host.os, "sysconf", sysconf.__getitem__, raising=False)
    monkeypatch.setattr(verified_staging, "require_writable", lambda *_: None)
    monkeypatch.setattr(verified_staging, "storage_budgets", lambda *_: [])
    monkeypatch.setattr(verified_staging, "check_filesystems", lambda *_: None)
    monkeypatch.setattr(staging_compose, "check_free_port", lambda *_: None)
    compose = make_compose(TARGET_IMAGE, infrastructure=SOURCE_IMAGE)
    manifest = make_manifest(compose)
    downloader.content.update(
        {ORIGIN + "/compose.yaml": compose, ORIGIN + "/bootstrap.sh": BOOTSTRAP}
    )
    pin, downloader.content[MANIFEST_URL] = sign_manifest(manifest)
    return service, configure, manifest, pin


def _admit(service, config_id, pin, kind=OperationKind.INSTALL):
    request = OperationRequest(kind, pin, config_id=config_id)
    return service.store.admit(request, idempotency_key=str(uuid4()))


def test_offline_intent_uses_shared_reservation_and_never_falls_back_to_network(setup):
    service, config_id, _, pin = setup
    store = service.store
    pending = store.admit(
        OperationRequest(OperationKind.INSTALL, pin, bundle_id=uuid4(), config_id=config_id),
        idempotency_key="offline-test",
    )
    with pytest.raises(OperationConflict) as blocked:
        _admit(service, config_id, pin)
    assert blocked.value.operation_id == pending.id
    with store.claim(pending.id), pytest.raises(OwnershipConflict):
        service.prepare(pending.id, MANIFEST_URL)
    with pytest.raises(StagingError, match="protected offline bundle is unavailable"):
        service.prepare(pending.id, MANIFEST_URL)
    assert service.downloader.requests == []
    assert service.docker.pulls == []
    assert store.get(pending.id).stage is OperationStage.PREPARING


def test_primary_origin_cannot_change_through_saved_config(setup):
    service, _, _, pin = setup
    config_id = save_config(
        service.store, {"DVT_PUBLIC_URL": "https://wrong.example.test;http://example.test"}
    )
    operation = _admit(service, config_id, pin)
    with pytest.raises(StagingError, match="primary public origin conflicts"):
        service.prepare(operation.id, MANIFEST_URL)
    assert service.docker.pulls == []


def _container(name, *, manager_host="127.0.0.1"):
    mounts = []
    if name in {"postgres", "valkey", "installation_manager"}:
        source, target = {
            "postgres": ("/var/lib/dvt/data/pgdata", "/var/lib/postgresql/data"),
            "valkey": ("/var/lib/dvt/data/valkeydata", "/data"),
            "installation_manager": ("/var/lib/dvt", "/dvt-lib"),
        }[name]
        mounts = [{"Type": "bind", "Source": source, "Destination": target, "RW": True}]
    port = {"installation_manager": (MANAGER_PORT, 8000), "proxy": (APP_PORT, 80)}.get(name)
    return {
        "Image": "image ID",
        "Config": {
            "Labels": {
                "com.docker.compose.service": name,
                "com.docker.compose.project": "dvt_beta_stage",
                "com.docker.compose.oneoff": "False",
            },
            "Env": [],
        },
        "State": {"Running": True},
        "HostConfig": {
            "PortBindings": {
                f"{port[1]}/tcp": [{"HostIp": manager_host, "HostPort": str(port[0])}],
            }
            if port
            else {}
        },
        "NetworkSettings": {"Networks": {"dvt_beta_stage_default": {}}},
        "Mounts": mounts,
    }


def test_prepare_and_continue_same_update_without_touching_working_config(
    setup, monkeypatch, tmp_path
):
    service, config_id, _, pin = setup
    monkeypatch.setenv("DVT_AI_MCP_INTERNAL_SECRET", "")
    monkeypatch.setenv("COMPOSE_FILE", "unexpected.yaml")
    runtime = set(CORE) - {"migrate"}
    service.docker.running = [_container(name) for name in sorted(runtime)]
    applied = ReleasePin("old", digest_of(b"older manifest"))
    observed = ObservedRelease(
        version="1.23.0", revision="0068", pin=applied, images=dict.fromkeys(runtime, SOURCE_IMAGE)
    )
    operation = _admit(service, config_id, pin, OperationKind.UPDATE)
    working = tmp_path / ".env"
    working.write_text("DVT_VERSION=1.23.0\n")
    service.docker.pull_error = StagingError(
        FailureReason.REGISTRY_UNAVAILABLE,
        "Temporary failure",
        "Retry later",
        retryable=True,
    )

    with pytest.raises(StagingError, match="Temporary"):
        service.prepare(operation.id, MANIFEST_URL, observed=observed, applied=applied)
    assert service.store.get(operation.id).stage is OperationStage.PREPARING
    assert (
        service.store.events(operation.id)[-1].checkpoint.outcome
        is CheckpointOutcome.RETRYABLE_ERROR
    )
    assert working.read_text() == "DVT_VERSION=1.23.0\n"
    service.docker.pull_error = None
    service.downloader.content[MANIFEST_URL] = b"new bytes after the operation was pinned"

    prepared = service.prepare(operation.id, MANIFEST_URL, observed=observed, applied=applied)
    assert service.downloader.requests.count(MANIFEST_URL) == 1
    assert prepared.pin == pin
    assert prepared.profiles == ("ai-mcp",)
    assert prepared.environment["DVT_AI_MCP_INTERNAL_SECRET"] == TEST_SECRET
    assert (
        prepared.environment["DVT_PUBLIC_URL"] == "http://example.test;https://extra.example.test"
    )
    assert "COMPOSE_FILE" not in prepared.environment
    assert TEST_SECRET not in repr(prepared)
    assert TEST_SECRET.encode() not in (prepared.compose_path.parent / "plan.json").read_bytes()
    state = service.store.get(operation.id)
    assert state.stage is OperationStage.PREPARED
    assert state.observation.source_digest == applied.manifest_digest
    assert state.observation.observed_digest == SOURCE_IMAGE.partition("@")[2]
    assert state.observation.target_digest == pin.manifest_digest
    assert state.observation.staging_id == operation.id
    assert working.read_text() == "DVT_VERSION=1.23.0\n"


def test_update_at_installer_step_is_prepared_like_an_admitted_one(setup):
    service, config_id, _, pin = setup
    runtime = set(CORE) - {"migrate"}
    service.docker.running = [_container(name) for name in sorted(runtime)]
    applied = ReleasePin("old", digest_of(b"older manifest"))
    observed = ObservedRelease(
        version="1.23.0", revision="0068", pin=applied, images=dict.fromkeys(runtime, SOURCE_IMAGE)
    )
    operation = _admit(service, config_id, pin, OperationKind.UPDATE)
    with service.store.claim(operation.id) as owner:
        owner.checkpoint(Checkpoint(OperationStage.INSTALLER))

    prepared = service.prepare(operation.id, MANIFEST_URL, observed=observed, applied=applied)

    assert prepared.pin == pin
    assert service.store.get(operation.id).stage is OperationStage.PREPARED
    assert [
        (event.previous_stage, event.stage)
        for event in service.store.events(operation.id) if event.previous_stage
    ] == [
        (OperationStage.ADMITTED, OperationStage.INSTALLER),
        (OperationStage.INSTALLER, OperationStage.PREPARING),
        (OperationStage.PREPARING, OperationStage.PREPARED),
    ]


@pytest.mark.parametrize(
    "failure",
    [
        "manifest",
        "compose",
        "bootstrap",
        "schema",
        "platform",
        "version",
        "mcp",
        "builder",
        "binding_collision",
    ],
)
def test_validation_failures_block_before_image_pulls(setup, monkeypatch, failure):
    service, config_id, manifest, pin = setup
    if failure == "manifest":
        service.downloader.content[MANIFEST_URL] += b"\n"
    elif failure in {"compose", "bootstrap"}:
        artifact = "compose.yaml" if failure == "compose" else "bootstrap.sh"
        service.downloader.content[f"{ORIGIN}/{artifact}"] += b"bad"
    elif failure == "platform":
        info = service.docker.info(None)
        monkeypatch.setattr(service.docker, "info", lambda _: {**info, "Architecture": "aarch64"})
    elif failure == "version":
        service = replace(service, preparer_version="1.0.0")
    elif failure == "mcp":
        service.docker.bad_mcp = True
    elif failure == "binding_collision":
        service.docker.binding_collision = True
    elif failure == "builder":
        compose = (
            service.downloader.content[ORIGIN + "/compose.yaml"] + b"include: [outside.yaml]\n"
        )
        manifest = make_manifest(compose)
        pin, service.downloader.content[MANIFEST_URL] = sign_manifest(manifest)
        service.downloader.content[ORIGIN + "/compose.yaml"] = compose
    else:
        manifest["schema"]["initial_install"] = False
        pin, service.downloader.content[MANIFEST_URL] = sign_manifest(manifest)
    operation = _admit(service, config_id, pin)
    with pytest.raises(StagingError) as error:
        service.prepare(operation.id, MANIFEST_URL)
    assert TEST_SECRET not in str(error.value)
    assert not service.docker.pulls
    assert service.store.events(operation.id)[-1].checkpoint.outcome is CheckpointOutcome.BLOCKED


@pytest.mark.parametrize("case", ["matching", "short", "binding", "unrelated", "digest"])
def test_first_install_only_accepts_matching_bootstrap(setup, case):
    service, config_id, _, pin = setup
    host = "127.0.0.2" if case == "binding" else "127.0.0.1"
    service.docker.running = [_container("installation_manager", manager_host=host)]
    if case == "unrelated":
        service.docker.running.append(_container("proxy"))
    operation = _admit(service, config_id, pin)
    bootstrap = {
        "digest": TARGET_IMAGE,
        "short": SOURCE_IMAGE.removeprefix("docker.io/"),
    }.get(case, SOURCE_IMAGE)
    if case in {"matching", "short"}:
        result = service.prepare(operation.id, MANIFEST_URL, bootstrap_image=bootstrap)
        assert result.recreate == ("installation_manager",)
        plan = service.store.artifact_path(ArtifactKind.STAGING, operation.id) / "plan.json"
        assert json.loads(plan.read_bytes())["observed_images"] == {"installation_manager": bootstrap}
    else:
        with pytest.raises(StagingError, match=r"running service|established source"):
            service.prepare(operation.id, MANIFEST_URL, bootstrap_image=bootstrap)
        assert service.docker.pulls == []


@pytest.mark.parametrize("case", ["available", "missing", "compose_mismatch"])
def test_local_ui_overrides_only_the_verified_ui_service(setup, monkeypatch, case):
    service, config_id, _, _ = setup
    signed_ui = "registry.example.test/dvt/ui@sha256:" + "3" * 64
    local_ui = "dvt/ui@sha256:" + "4" * 64
    compose = service.downloader.content[ORIGIN + "/compose.yaml"].replace(
        f"  ui:\n    image: {TARGET_IMAGE}".encode(), f"  ui:\n    image: {signed_ui}".encode()
    )
    manifest = make_manifest(compose)
    manifest["platforms"]["linux/amd64"]["images"]["ui"]["reference"] = signed_ui
    pin, service.downloader.content[MANIFEST_URL] = sign_manifest(manifest)
    service.downloader.content[ORIGIN + "/compose.yaml"] = compose
    service = replace(service, local_ui_image=local_ui)
    if case != "missing":
        service.docker.images.add(local_ui)

    render = service.docker.config

    def config(*args):
        model = render(*args)
        if case != "compose_mismatch":
            model["services"]["ui"]["image"] = signed_ui
        return model

    monkeypatch.setattr(service.docker, "config", config)
    operation = _admit(service, config_id, pin)
    if case == "available":
        result = service.prepare(operation.id, MANIFEST_URL)
        assert result.images["ui"] == local_ui
        assert result.images["gateway"] == TARGET_IMAGE
        assert service.docker.pulls == [TARGET_IMAGE]
    else:
        with pytest.raises(StagingError, match=r"(local UI image|Compose images)"):
            service.prepare(operation.id, MANIFEST_URL)
        assert not service.docker.pulls


@pytest.mark.parametrize(
    "image_case", ["matching", "wrong_digest", "wrong_platform", "registry_index", "shared_index"],
)
def test_local_manager_oci_index_from_preparation_to_database_start(
    setup, tmp_path, monkeypatch, image_case,
):
    service, config_id, _, pin = setup
    manager = "dvt/installation_manager@sha256:" + "3" * 64
    repo_digest = "docker.io/" + manager
    if image_case == "shared_index":
        # The signed PostgreSQL and Valkey services also use this pin.
        manager = repo_digest = SOURCE_IMAGE
    index = {
        "Id": "local-manager-id",
        "RepoDigests": [repo_digest],
        "Descriptor": {"mediaType": "application/vnd.oci.image.index.v1+json"},
        "Os": "linux", "Architecture": "amd64",
    }
    service = replace(service, local_manager_image=manager)
    service.docker.running = [_container("installation_manager")]
    monkeypatch.setattr(service.docker, "inspect_image", lambda *_: index)
    operation = _admit(service, config_id, pin)
    prepared = service.prepare(operation.id, MANIFEST_URL, bootstrap_image=manager)
    assert service.store.get(operation.id).stage is OperationStage.PREPARED
    assert prepared.images["installation_manager"] == manager
    assert prepared.images["gateway"] == TARGET_IMAGE

    def inspect_image(_docker, reference, _deadline):
        if reference == manager:
            if image_case == "wrong_digest":
                wrong_digest = "docker.io/dvt/installation_manager@sha256:" + "4" * 64
                return {**index, "RepoDigests": [wrong_digest]}
            if image_case == "wrong_platform":
                return {**index, "Architecture": "arm64"}
            return index
        media_type = "application/vnd.oci.image.manifest.v1+json"
        if image_case == "registry_index" and reference == TARGET_IMAGE:
            media_type = "application/vnd.oci.image.index.v1+json"
        return {
            "Id": reference, "RepoDigests": [reference], "Os": "linux", "Architecture": "amd64",
            "Descriptor": {"mediaType": media_type},
        }

    identity = service.store.identity()
    config = {
        "local_manager_image": manager,
        "instance": str(identity.instance_id),
        "data": identity.data_dir,
        "project": identity.compose_project,
        "temporary": str(tmp_path),
    }
    docker = StagingDocker(tmp_path, tmp_path)
    monkeypatch.setattr(StagingDocker, "inspect_image", inspect_image)
    monkeypatch.setattr(application_host, "StagingDocker", lambda *_: docker)
    monkeypatch.setattr(application_apply, "StagingDocker", lambda *_: service.docker)
    # The staging fixture has a minimal Compose model and no running services beyond the manager.
    monkeypatch.setattr(application_apply, "_validate_runtime", lambda _: None)
    monkeypatch.setattr(application_apply, "CONTROL", tmp_path)
    application_apply.atomic_write(tmp_path / "current-manager", manager.encode())
    monkeypatch.setattr(
        application_apply, "init_container", lambda *_: str(application_apply.FORMAT_VERSION),
    )
    host = application_host.ComposeApplicationHost
    monkeypatch.setattr(host, "containers", lambda _: {})
    start = Mock(return_value=True)
    monkeypatch.setattr(host, "up", start)
    monkeypatch.setattr(host, "wait_for_database", Mock(side_effect=ConnectionError("DB starting")))

    application_apply.ApplicationApply(service.store, config, lambda *_: None).execute(operation.id)
    if image_case == "matching":
        assert service.store.get(operation.id).stage is OperationStage.MIGRATING
        start.assert_called_once_with(
            "postgres", path=prepared.compose_path.parent / "database.compose.yaml",
        )
    else:
        start.assert_not_called()
        failure = service.store.first_failure(operation.id)
        assert failure.stage is OperationStage.PREPARED
        assert failure.checkpoint.reason is FailureReason.INVALID_PACKAGE


def test_signed_update_preserves_confirmed_proxy_and_worker_settings(setup, monkeypatch):
    service, _, _, pin = setup
    saved = {
        "version": 1,
        "revision": str(uuid4()),
        "config": {
            "network": {
                "bindings": [
                    {"address": "127.0.0.1", "port": APP_PORT},
                    {"address": "::1", "port": APP_PORT},
                ],
                "public_urls": ["http://example.test"],
            },
            "workers": {"count": 2, "memory_mib": 128, "cpu_limit": 0.5},
        },
    }
    monkeypatch.setattr(verified_staging, "committed_settings", lambda _: saved)
    config_id = save_config(service.store, {
        "DVT_PUBLIC_URL": "http://example.test", "DVT_EXTERNAL_PORT": str(APP_PORT),
        "DVT_TASK_WORKERS_COUNT": "2", "DVT_AI_MCP_ENABLED": "true",
        "DVT_AI_MCP_INTERNAL_SECRET": TEST_SECRET, "COMPOSE_PROFILES": "ai-mcp",
        "CELERY_WORKER_MAX_TASKS_PER_CHILD": "7",
    })
    runtime = set(CORE) - {"migrate"}
    proxy = _container("proxy")
    proxy["HostConfig"]["PortBindings"]["80/tcp"].append({
        "HostIp": "::1", "HostPort": str(APP_PORT),
    })
    service.docker.running = [proxy, _container("task-worker")] + [
        _container(name) for name in sorted(runtime - {"proxy"})
    ]
    applied = ReleasePin("old", digest_of(b"older manifest"))
    observed = ObservedRelease(
        version="1.23.0", revision="0068", pin=applied, images=dict.fromkeys(runtime, SOURCE_IMAGE)
    )
    operation = _admit(service, config_id, pin, OperationKind.UPDATE)
    prepared = service.prepare(operation.id, MANIFEST_URL, observed=observed, applied=applied)
    plan = json.loads((prepared.compose_path.parent / "plan.json").read_bytes())
    assert plan["deployment_settings"] == saved
    assert prepared.environment["DVT_TASK_WORKERS_COUNT"] == "2"
    assert prepared.environment["CELERY_WORKER_MAX_TASKS_PER_CHILD"] == "7"


@pytest.mark.parametrize(("requested", "effective"), [(None, 4), (1, 1), (2, 2), (65, 65)])
def test_signed_staging_worker_count(setup, requested, effective):
    service, config_id, _, pin = setup
    request = OperationRequest(OperationKind.INSTALL, pin, config_id=config_id, task_workers_count=requested)
    operation = service.store.admit(request, idempotency_key=str(uuid4()))
    service.docker.running = [_container("installation_manager")]

    result = service.prepare(operation.id, MANIFEST_URL, bootstrap_image=SOURCE_IMAGE)

    assert result.environment["DVT_TASK_WORKERS_COUNT"] == str(effective)
    assert service.store.get(operation.id).stage is OperationStage.PREPARED


@pytest.mark.parametrize("change", ["port", "volume", "credentials", "image", "network"])
def test_infrastructure_changes_block_before_pull(setup, change):
    service, config_id, _, pin = setup
    runtime = set(CORE) - {"migrate"}
    service.docker.running = [_container(name) for name in sorted(runtime)]
    postgres = next(
        c
        for c in service.docker.running
        if c["Config"]["Labels"]["com.docker.compose.service"] == "postgres"
    )
    if change == "port":
        postgres["HostConfig"]["PortBindings"] = {
            "5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5432"}]
        }
    elif change == "volume":
        postgres["Mounts"][0]["Source"] += "_changed"
    elif change == "credentials":
        postgres["Config"]["Env"].append("POSTGRES_PASSWORD=source-private-password")
    elif change == "network":
        postgres["NetworkSettings"]["Networks"] = {"unexpected": {}}
    else:
        postgres["Image"] = TARGET_IMAGE
        service.docker.inspect_image = lambda ref, deadline: {
            "RepoDigests": [ref if ref == TARGET_IMAGE else SOURCE_IMAGE]
        }
    observed = ObservedRelease(
        version="1.23.0", revision="0068", pin=None, images=dict.fromkeys(runtime, SOURCE_IMAGE)
    )
    operation = _admit(service, config_id, pin, OperationKind.UPDATE)
    with pytest.raises(StagingError) as error:
        service.prepare(operation.id, MANIFEST_URL, observed=observed)
    assert error.value.reason is FailureReason.INCOMPATIBLE_RELEASE
    assert "source-private-password" not in str(error.value)
    assert service.docker.pulls == []


def test_an_older_signed_release_requires_recovery_before_pulling(setup):
    service, configure, manifest, _ = setup
    manifest["version"] = "1.22.0"
    manifest["release_id"] = "older-signed-release"
    manifest["schema"]["from_releases"][0]["version"] = "1.21.0"
    newer = ReleasePin("newer", digest_of(b"newer source"))
    pin, service.downloader.content[MANIFEST_URL] = sign_manifest(manifest)
    observed = ObservedRelease(
        version="1.23.0", revision="0068", pin=newer,
        images=dict.fromkeys(set(CORE) - {"migrate"}, SOURCE_IMAGE),
    )
    operation = _admit(service, configure, pin, OperationKind.UPDATE)

    with pytest.raises(StagingError, match="earlier release requires a verified recovery plan"):
        service.prepare(operation.id, MANIFEST_URL, observed=observed, applied=newer)

    assert service.docker.pulls == []
    assert service.store.get(operation.id).stage is OperationStage.PREPARING
    assert service.store.first_failure(operation.id).checkpoint.reason is (
        FailureReason.INCOMPATIBLE_RELEASE
    )


@pytest.mark.parametrize("foreign_readonly_bind", [False, True])
@pytest.mark.parametrize("http_manager", [False, True])
def test_bridge_files_do_not_become_persistent_storage_budgets(
    setup, tmp_path, monkeypatch, foreign_readonly_bind, http_manager,
):
    service, _, _, _ = setup
    identity = service.store.identity()
    bridge_binds = operator_binds(str(tmp_path), http=http_manager)
    for source in bridge_binds.values():
        credential = Path(source)
        credential.parent.mkdir(exist_ok=True)
        credential.write_text("test-only fixture")
    monkeypatch.setattr(staging_compose, "operator_binds", lambda _data, *, http: operator_binds(str(tmp_path), http=http))

    env = {
        "DVT_LIB_DIR": identity.data_dir,
        "DVT_EXTERNAL_PORT": str(APP_PORT),
        "DVT_AI_MCP_ENABLED": "false",
        "DVT_AI_MCP_INTERNAL_SECRET": TEST_SECRET,
    }
    roles = set(CORE) - {"migrate"}
    model = service.docker.config(None, identity.compose_project, (), env, None)
    service.docker.running = [_container(name) for name in sorted(roles)]
    gateway = next(
        container for container in service.docker.running
        if container["Config"]["Labels"]["com.docker.compose.service"] == "gateway"
    )
    gateway["Mounts"] = [
        {"Type": "bind", "Source": source, "Destination": target, "RW": False}
        for target, source in bridge_binds.items()
    ]
    if foreign_readonly_bind:
        gateway["Mounts"].append({
            "Type": "bind", "Source": str(tmp_path / "foreign"),
            "Destination": "/run/foreign", "RW": False,
        })
    observed = ObservedRelease(
        version="1.23.0", revision="0068", pin=None, images=dict.fromkeys(roles, SOURCE_IMAGE),
    )
    if foreign_readonly_bind:
        with pytest.raises(StagingError, match="Candidate changes data mounts"):
            staging_compose.compare_project(model, identity, env, service.docker, observed, None, http_manager=http_manager)
        return

    plan = staging_compose.compare_project(model, identity, env, service.docker, observed, None, http_manager=http_manager)
    # Map the mock runtime's database directories to genuine directories. The injected mounts
    # already point to real files, so an erroneous inclusion must fail the directory check.
    working_paths = {}
    for name in ("pgdata", "valkeydata"):
        directory = tmp_path / name
        directory.mkdir()
        working_paths[name] = directory
    if not hasattr(staging_host.os, "statvfs"):
        monkeypatch.setattr(staging_host.os, "statvfs", lambda _: SimpleNamespace(
            f_bavail=1024, f_frsize=4096, f_favail=1024,
        ), raising=False)
    check_filesystems([
        FilesystemBudget("persistent data", working_paths.get(path.name, path), 1, 1)
        for path in plan.persistent_paths
    ])
    assert {path.name for path in plan.persistent_paths} == {"pgdata", "valkeydata"}



@pytest.mark.parametrize("disappears_during_pull", [False, True])
def test_install_requires_observed_bootstrap_manager_for_prepared(
    setup, monkeypatch, disappears_during_pull,
):
    service, config_id, _, pin = setup
    operation = _admit(service, config_id, pin)
    manager = _container("installation_manager")
    if disappears_during_pull:
        service.docker.running = [manager]
        pull = service.docker.pull

        def pull_and_lose_manager(*args):
            pull(*args)
            service.docker.running = []

        monkeypatch.setattr(service.docker, "pull", pull_and_lose_manager)
    plan = service.store.artifact_path(ArtifactKind.STAGING, operation.id) / "plan.json"
    with pytest.raises(StagingError) as missing:
        service.prepare(operation.id, MANIFEST_URL, bootstrap_image=SOURCE_IMAGE)
    assert missing.value.reason is FailureReason.MANAGER_UNAVAILABLE
    assert missing.value.retryable
    assert service.store.get(operation.id).stage is OperationStage.PREPARING
    assert not plan.exists()

    attempts = len(service.docker.pulls)
    assert bool(attempts) is disappears_during_pull
    service.docker.running = [manager]
    prepared = service.prepare(operation.id, MANIFEST_URL, bootstrap_image=SOURCE_IMAGE)
    assert prepared.operation_id == operation.id
    assert json.loads(plan.read_bytes())["observed_images"] == {"installation_manager": SOURCE_IMAGE}
    assert service.store.get(operation.id).stage is OperationStage.PREPARED
    if disappears_during_pull:
        assert len(service.docker.pulls) == attempts



def _with_postgres_name(service, monkeypatch):
    name = "dvt-postgres"
    url = ORIGIN + "/compose.yaml"
    compose = service.downloader.content[url].replace(
        b"  postgres:\n", f"  postgres:\n    container_name: {name}\n".encode(), 1,
    )
    pin, service.downloader.content[MANIFEST_URL] = sign_manifest(make_manifest(compose))
    service.downloader.content[url] = compose
    resolve = service.docker.config

    def with_name(*args):
        model = resolve(*args)
        model["services"]["postgres"]["container_name"] = name
        return model

    monkeypatch.setattr(service.docker, "config", with_name)
    return pin, name


@pytest.mark.parametrize("labels", [
    {"com.docker.compose.project": "other-project"},
    {"com.docker.compose.service": "other-role"},
    {"com.docker.compose.oneoff": "True"},
])
def test_foreign_stopped_global_name_blocks_signed_staging_before_pulling(
    setup, monkeypatch, labels,
):
    service, config_id, _, _ = setup
    pin, name = _with_postgres_name(service, monkeypatch)
    foreign = _container("postgres")
    foreign["Name"] = f"/{name}"
    foreign["Id"] = "foreign-container-id"
    foreign["State"]["Running"] = False
    foreign["Config"]["Env"] = ["SYNTHETIC_FOREIGN_VALUE=private-fixture-data"]
    foreign["Config"]["Labels"].update(labels)
    service.docker.named = [foreign]

    operation = _admit(service, config_id, pin)
    with pytest.raises(
        StagingError, match="Container name dvt-postgres for service postgres",
    ) as error:
        service.prepare(operation.id, MANIFEST_URL)
    assert error.value.reason is FailureReason.COMPOSE
    assert all(
        value not in str(error.value)
        for value in ("foreign-container-id", "other-project", "other-role", "private-fixture-data")
    )
    assert service.store.get(operation.id).stage is OperationStage.PREPARING
    checkpoint = service.store.events(operation.id)[-1].checkpoint
    assert checkpoint.outcome is CheckpointOutcome.BLOCKED
    assert checkpoint.reason is FailureReason.COMPOSE
    assert not service.docker.pulls
    plan = service.store.artifact_path(ArtifactKind.STAGING, operation.id) / "plan.json"
    assert not plan.exists()

    service.docker.named.clear()
    prepared = service.prepare(operation.id, MANIFEST_URL)
    assert prepared.operation_id == operation.id and prepared.pin == pin
    assert plan.is_file()


def test_own_named_postgres_keeps_original_project_checks_on_update(setup, monkeypatch):
    service, config_id, _, _ = setup
    pin, name = _with_postgres_name(service, monkeypatch)
    current = set(CORE) - {"migrate"}
    service.docker.running = [_container(role) for role in sorted(current)]
    postgres = next(
        row for row in service.docker.running
        if row["Config"]["Labels"]["com.docker.compose.service"] == "postgres"
    )
    postgres["Name"] = f"/{name}"
    service.docker.named = [postgres]
    applied = ReleasePin("old", digest_of(b"previous release"))
    observed = ObservedRelease(
        version="1.23.0", revision="0068", pin=applied, images=dict.fromkeys(current, SOURCE_IMAGE),
    )
    operation = _admit(service, config_id, pin, OperationKind.UPDATE)

    inspect_image = service.docker.inspect_image

    def inspect(reference, deadline):
        if reference == "different image":
            return {"RepoDigests": [TARGET_IMAGE]}
        return inspect_image(reference, deadline)

    monkeypatch.setattr(service.docker, "inspect_image", inspect)
    postgres["Image"] = "different image"
    with pytest.raises(StagingError, match="differs from the independently established source"):
        service.prepare(operation.id, MANIFEST_URL, observed=observed, applied=applied)
    postgres["Image"] = "image ID"
    plan = service.prepare(operation.id, MANIFEST_URL, observed=observed, applied=applied)
    assert plan.pin == pin and "postgres" in plan.recreate


# A release whose Gateway serves /mcp itself: the signed image set has no AI MCP role.
SECRET_KEY = "DVT_AI_MCP_INTERNAL_SECRET"
EARLIER_CONFIG = {
    "on": {"DVT_AI_MCP_ENABLED": "true", "COMPOSE_PROFILES": "ai-mcp", SECRET_KEY: TEST_SECRET},
    "off": {"DVT_AI_MCP_ENABLED": "false", "COMPOSE_PROFILES": "", SECRET_KEY: TEST_SECRET},
}


def _gateway_release(service):
    compose = make_compose(TARGET_IMAGE, infrastructure=SOURCE_IMAGE)
    compose = compose.split(b"  dvt-ai-mcp:\n")[0].replace(
        f"      {SECRET_KEY}: ${{{SECRET_KEY}:-}}\n".encode(), b""
    )
    manifest = make_manifest(compose)
    del manifest["platforms"]["linux/amd64"]["images"]["dvt-ai-mcp"]
    manifest["environment"]["profiles"] = {}
    service.downloader.content[ORIGIN + "/compose.yaml"] = compose
    pin, service.downloader.content[MANIFEST_URL] = sign_manifest(manifest)
    service.docker.mcp_service = False
    return pin


def _saved(service, values):
    return save_config(
        service.store,
        {"DVT_PUBLIC_URL": "http://example.test", "DVT_EXTERNAL_PORT": str(APP_PORT), **values},
    )


@pytest.mark.parametrize("earlier", ["on", "off"])
def test_gateway_release_updates_an_earlier_mcp_config_and_retires_the_container(setup, earlier):
    service, _, _, _ = setup
    pin = _gateway_release(service)
    config_id = _saved(service, EARLIER_CONFIG[earlier])
    saved = load_config(service.store, config_id)
    runtime = set(CORE) - {"migrate"}
    if earlier == "on":
        runtime.add("dvt-ai-mcp")
    service.docker.running = [_container(name) for name in sorted(runtime)]
    applied = ReleasePin("old", digest_of(b"older manifest"))
    observed = ObservedRelease(
        version="1.23.0", revision="0068", pin=applied, images=dict.fromkeys(runtime, SOURCE_IMAGE)
    )
    operation = _admit(service, config_id, pin, OperationKind.UPDATE)

    prepared = service.prepare(operation.id, MANIFEST_URL, observed=observed, applied=applied)

    assert prepared.profiles == ()
    assert "dvt-ai-mcp" not in prepared.images
    # The running container of the earlier release is planned for removal, nothing else.
    assert prepared.retire == (("dvt-ai-mcp",) if earlier == "on" else ())
    assert prepared.environment["DVT_AI_MCP_ENABLED"] == ("true" if earlier == "on" else "false")
    assert prepared.environment["COMPOSE_PROFILES"] == ""
    assert prepared.environment[SECRET_KEY] == TEST_SECRET
    assert {profiles for profiles, _ in service.docker.config_calls} == {(), ("*",)}
    plan = json.loads((prepared.compose_path.parent / "plan.json").read_bytes())
    assert plan["profiles"] == [] and plan["retire"] == list(prepared.retire)
    assert service.store.get(operation.id).stage is OperationStage.PREPARED
    # The saved configuration stays as it was, so a release with the container reads it as before.
    assert load_config(service.store, config_id) == saved
    _, profiles = staging_compose.effective_config(
        saved, service.store.identity(), operation.request, "1.24.0", container_mcp=True
    )
    assert profiles == (("ai-mcp",) if earlier == "on" else ())


@pytest.mark.parametrize(
    ("values", "requested", "flag"),
    [
        ({}, None, "false"),
        ({}, True, "true"),
        (EARLIER_CONFIG["on"], False, "false"),
        (EARLIER_CONFIG["off"], True, "true"),
        # Rules of the container layout that no longer apply: profile without the flag,
        # and the flag without a secret.
        ({"DVT_AI_MCP_ENABLED": "false", "COMPOSE_PROFILES": "ai-mcp"}, None, "true"),
        ({"DVT_AI_MCP_ENABLED": "true"}, None, "true"),
    ],
)
def test_gateway_release_installs_with_the_flag_as_initial_setting(setup, values, requested, flag):
    service, _, _, _ = setup
    pin = _gateway_release(service)
    config_id = _saved(service, values)
    request = OperationRequest(
        OperationKind.INSTALL, pin, config_id=config_id, ai_mcp_enabled=requested
    )
    operation = service.store.admit(request, idempotency_key=str(uuid4()))
    service.docker.running = [_container("installation_manager")]

    prepared = service.prepare(operation.id, MANIFEST_URL, bootstrap_image=SOURCE_IMAGE)

    assert prepared.profiles == ()
    assert prepared.environment["DVT_AI_MCP_ENABLED"] == flag
    assert prepared.environment["COMPOSE_PROFILES"] == ""
    assert prepared.environment.get(SECRET_KEY) == values.get(SECRET_KEY)
    assert service.store.get(operation.id).stage is OperationStage.PREPARED


@pytest.mark.parametrize("failure", ["flag_value", "other_profile", "gateway_flag"])
def test_gateway_release_still_rejects_invalid_settings_before_pulling(
    setup, monkeypatch, failure
):
    service, _, _, _ = setup
    pin = _gateway_release(service)
    config_id = _saved(service, {
        "flag_value": {"DVT_AI_MCP_ENABLED": "sometimes"},
        "other_profile": {"COMPOSE_PROFILES": "ai-mcp,debug"},
        "gateway_flag": EARLIER_CONFIG["on"],
    }[failure])
    if failure == "gateway_flag":
        render = service.docker.config

        def config(*args):
            model = render(*args)
            model["services"]["gateway"]["environment"]["DVT_AI_MCP_ENABLED"] = "false"
            return model

        monkeypatch.setattr(service.docker, "config", config)
    operation = _admit(service, config_id, pin)
    service.docker.running = [_container("installation_manager")]

    with pytest.raises(StagingError) as error:
        service.prepare(operation.id, MANIFEST_URL, bootstrap_image=SOURCE_IMAGE)

    assert error.value.reason is FailureReason.COMPOSE
    assert not service.docker.pulls


@pytest.mark.parametrize("earlier", ["on", "off"])
def test_gateway_release_applies_what_staging_prepared(setup, tmp_path, monkeypatch, earlier):
    service, _, _, _ = setup
    pin = _gateway_release(service)
    config_id = _saved(service, EARLIER_CONFIG[earlier])
    operation = _admit(service, config_id, pin)
    service.docker.running = [_container("installation_manager")]
    prepared = service.prepare(operation.id, MANIFEST_URL, bootstrap_image=SOURCE_IMAGE)

    identity = service.store.identity()
    config = {
        "instance": str(identity.instance_id),
        "data": identity.data_dir,
        "project": identity.compose_project,
        "temporary": str(tmp_path),
    }
    monkeypatch.setattr(service.docker, "inspect_image", lambda ref, _deadline: {
        "Id": ref, "RepoDigests": [SOURCE_IMAGE if ref == "image ID" else ref],
    })
    monkeypatch.setattr(application_apply, "StagingDocker", lambda *_: service.docker)
    monkeypatch.setattr(application_host, "StagingDocker", lambda *_: service.docker)
    monkeypatch.setattr(application_apply, "_validate_runtime", lambda _: None)
    monkeypatch.setattr(application_apply, "CONTROL", tmp_path)
    application_apply.atomic_write(tmp_path / "current-manager", SOURCE_IMAGE.encode())
    monkeypatch.setattr(
        application_apply, "init_container", lambda *_: str(application_apply.FORMAT_VERSION),
    )
    host = application_host.ComposeApplicationHost
    monkeypatch.setattr(host, "containers", lambda _: {})
    start = Mock(return_value=True)
    monkeypatch.setattr(host, "up", start)
    monkeypatch.setattr(host, "wait_for_database", Mock(side_effect=ConnectionError("DB starting")))

    application_apply.ApplicationApply(service.store, config, lambda *_: None).execute(operation.id)

    # Apply recomputes the settings with the same layout and accepts the staged profiles; the
    # only pause is the database that the test keeps starting.
    assert service.store.first_failure(operation.id).stage is OperationStage.MIGRATING
    assert service.store.get(operation.id).stage is OperationStage.MIGRATING
    start.assert_called_once_with(
        "postgres", path=prepared.compose_path.parent / "database.compose.yaml",
    )


def test_zoned_contract_blocks_a_signed_revision_regression_before_image_pull(setup):
    service, config_id, manifest, _ = setup
    manifest["schema"]["from_releases"][0]["revision"] = "0079"
    manifest["schema"]["target_revision"] = "0078"
    pin, service.downloader.content[MANIFEST_URL] = sign_manifest(manifest)
    current = ReleasePin("current", digest_of(b"zoned schema"))
    observed = ObservedRelease(
        version="1.23.0", revision="0079", pin=current,
        images=dict.fromkeys(set(CORE) - {"migrate"}, SOURCE_IMAGE),
    )
    operation = _admit(service, config_id, pin, OperationKind.UPDATE)
    with pytest.raises(StagingError, match="0079"):
        service.prepare(operation.id, MANIFEST_URL, observed=observed, applied=current)
    assert service.docker.pulls == []


def test_install_zone_validated_before_staging(setup):
    service, _, _, _ = setup
    pin = _gateway_release(service)
    request = OperationRequest(OperationKind.INSTALL, pin)

    def stage(value):
        return staging_compose.effective_config(
            {"DVT_INITIAL_TIME_ZONE": value}, service.store.identity(), request,
            "1.24.0", container_mcp=False,
        )[0]

    assert stage("US/Eastern")["DVT_INITIAL_TIME_ZONE"] == "America/New_York"
    with pytest.raises(StagingError, match="IANA"):
        stage("MSK")
