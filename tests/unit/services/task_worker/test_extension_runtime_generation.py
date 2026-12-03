from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import select

from services.task_worker import celery_app as runtime

from src.enums import ExtensionDepsStatus
from src.modules.extension_management.domain.value_objects import ExtensionManifest
from src.modules.extension_management.infra import (
    dependency_bootstrap,
    dependency_manager,
    management_service,
)
from src.modules.extension_management.infra.db_models import ExtensionRecord

BROKEN = "broken-extension"


@pytest.fixture
async def extension_runtime(async_test_db_engine, monkeypatch, tmp_path):
    """One healthy installed extension; ``deps`` records every pip run by extension."""
    factory = async_sessionmaker(async_test_db_engine, expire_on_commit=False)
    manifests = {
        tmp_path / name: ExtensionManifest(
            name=name, version="1.0", requirements=[f"{name}-package==1.0"],
        )
        for name in ("test-extension", BROKEN)
    }
    for root in manifests:
        root.mkdir()
    installed_roots = [tmp_path / "test-extension"]

    async def add_extension(name: str, **fields) -> None:
        root = tmp_path / name
        async with factory() as session:
            session.add(ExtensionRecord(**{
                "name": name, "display_name": name, "is_installed": True, "is_enabled": True,
                "deps_status": ExtensionDepsStatus.READY, "current_version": "1.0",
                "install_path": str(root), "installed_at": datetime(2026, 1, 1, tzinfo=UTC),
                "manifest_json": manifests[root].model_dump(mode="json"), **fields,
            }))
            await session.commit()
        if root not in installed_roots:
            installed_roots.append(root)

    await add_extension("test-extension")

    reloads = AsyncMock()
    deps = SimpleNamespace(runs=[], failing=set(), add_extension=add_extension)

    def run_pip(command, **_kwargs):
        name = command[-1].removesuffix("-package==1.0")
        deps.runs.append(name)
        failed = name in deps.failing
        return SimpleNamespace(
            returncode=int(failed), stdout="",
            stderr=f"No matching distribution found for {name}" if failed else "",
        )

    monkeypatch.setattr(runtime, "AsyncSessionLocal", factory)
    monkeypatch.setattr(dependency_manager, "AsyncSessionLocal", factory)
    monkeypatch.setattr(dependency_manager.subprocess, "run", run_pip)
    monkeypatch.setattr(dependency_bootstrap, "_lock_path", lambda: str(tmp_path / "deps.lock"))
    monkeypatch.setattr(dependency_bootstrap, "_local_dependency_failures", {})
    monkeypatch.setattr(runtime, "_extension_child_report", None)
    monkeypatch.setattr(runtime, "_extension_runtime_initialized", False)
    monkeypatch.setattr(runtime, "_extension_runtime_generation", None)
    monkeypatch.setattr(management_service, "iter_extension_roots", lambda: list(installed_roots))
    monkeypatch.setattr(management_service, "load_manifest_payload", manifests.__getitem__)
    monkeypatch.setattr(management_service, "process_pending_deletions", lambda _remove: None)

    async def manager(*, session):
        impl = management_service.ExtensionManager(session, SimpleNamespace())
        monkeypatch.setattr(impl, "_refresh_runtime", reloads)
        return SimpleNamespace(sync_installed_extensions=impl.sync_installed_extensions,
                               close=AsyncMock())

    monkeypatch.setattr(runtime, "get_extension_manager", manager)
    return factory, deps, reloads


@pytest.mark.asyncio
async def test_two_workers_settle_after_sync_and_catalog_updates(extension_runtime):
    factory, deps, reloads = extension_runtime
    generations = {}
    for _ in range(3):
        for worker in ("worker-a", "worker-b"):
            runtime._extension_runtime_initialized = worker in generations
            runtime._extension_runtime_generation = generations.get(worker)
            await runtime._ensure_extension_runtime_for_task_process_async(
                required_extension_names={"test-extension"},
            )
            generations[worker] = runtime._extension_runtime_generation

    assert reloads.await_count == 2
    assert len(deps.runs) == 2
    assert generations["worker-a"] == generations["worker-b"]

    async with factory() as session:
        record = (await session.execute(select(ExtensionRecord))).scalars().one()
        record.description = "New catalog text"
        record.last_version = "2.0"
        record.available_versions = ["2.0", "1.0"]
        record.updated_at = datetime.now(UTC)
        session.add(record)
        await session.commit()

    assert await runtime._ensure_extension_runtime_for_task_process_async(
        required_extension_names={"test-extension"},
    ) is False
    assert reloads.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["version", "reinstall", "disabled", "removed", "manifest"])
async def test_runtime_generation_detects_real_changes(extension_runtime, change):
    factory, _, _ = extension_runtime
    before = await runtime._read_extension_runtime_generation()
    async with factory() as session:
        record = (await session.execute(select(ExtensionRecord))).scalars().one()
        if change == "version":
            record.current_version = "2.0"
        elif change == "reinstall":
            record.installed_at += timedelta(seconds=1)
        elif change == "disabled":
            record.is_enabled = False
        elif change == "removed":
            record.is_installed = False
            record.install_path = None
        else:
            record.manifest_json = {**record.manifest_json, "requirements": ["example-package==2.0"]}
        session.add(record)
        await session.commit()
    assert await runtime._read_extension_runtime_generation() != before


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["deps_error", "disabled", "error", "removed"])
async def test_unchanged_process_still_checks_required_extension_readiness(extension_runtime, change):
    factory, deps, reloads = extension_runtime
    await runtime._ensure_extension_runtime_for_task_process_async(
        required_extension_names={"test-extension"},
    )
    async with factory() as session:
        record = (await session.execute(select(ExtensionRecord))).scalars().one()
        if change == "deps_error":
            record.deps_status = ExtensionDepsStatus.ERROR
        elif change == "disabled":
            record.is_enabled = False
        elif change == "error":
            record.error_message = "Broken extension"
        else:
            record.is_installed = False
        session.add(record)
        await session.commit()

    with pytest.raises(RuntimeError, match="Required extension"):
        await runtime._ensure_extension_runtime_for_task_process_async(
            required_extension_names={"test-extension"},
        )
    assert len(deps.runs) == 1
    assert reloads.await_count == 1


async def _stored(factory, name: str) -> ExtensionRecord:
    async with factory() as session:
        return (
            await session.execute(select(ExtensionRecord).where(ExtensionRecord.name == name))
        ).scalars().one()


@pytest.mark.asyncio
async def test_extension_that_cannot_be_installed_fails_only_the_task_that_requires_it(
    extension_runtime,
):
    factory, deps, reloads = extension_runtime
    await deps.add_extension(BROKEN)
    deps.failing.add(BROKEN)
    ensure = runtime._ensure_extension_runtime_for_task_process_async

    # A task that needs no extension, or only the healthy one, runs.
    assert await ensure(required_extension_names=set()) is True
    assert sorted(deps.runs) == [BROKEN, "test-extension"]
    assert list(dependency_bootstrap.local_dependency_failures()) == [BROKEN]
    assert await ensure(required_extension_names=set()) is False
    assert await ensure(required_extension_names={"test-extension"}) is False
    # pip is not run again for tasks that do not need the broken extension.
    assert len(deps.runs) == 2
    assert reloads.await_count == 1

    # A task that needs it fails with the pip message; only that extension is retried.
    with pytest.raises(RuntimeError, match=r"could not be installed on this worker: .*No matching"):
        await ensure(required_extension_names={BROKEN})
    assert deps.runs[2:] == [BROKEN]
    assert reloads.await_count == 1

    # The shared record is untouched: the failure belongs to this container.
    stored = await _stored(factory, BROKEN)
    assert stored.deps_status == ExtensionDepsStatus.READY
    assert stored.error_message is None

    # Once the installation works, the next task that needs it loads it.
    deps.failing.clear()
    assert await ensure(required_extension_names={BROKEN}) is True
    assert dependency_bootstrap.local_dependency_failures() == {}
    assert reloads.await_count == 2


@pytest.mark.asyncio
async def test_disabled_extension_is_not_installed(extension_runtime):
    _, deps, _ = extension_runtime
    await deps.add_extension(BROKEN, is_enabled=False)
    deps.failing.add(BROKEN)

    await runtime._ensure_extension_runtime_for_task_process_async()

    assert deps.runs == ["test-extension"]
    assert dependency_bootstrap.local_dependency_failures() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("pip_fails", [False, True])
async def test_worker_settles_extension_left_installing(extension_runtime, pip_fails):
    factory, deps, _ = extension_runtime
    await deps.add_extension(BROKEN, deps_status=ExtensionDepsStatus.INSTALLING)
    if pip_fails:
        deps.failing.add(BROKEN)

    # Any task settles it, also one that does not need the extension.
    await runtime._ensure_extension_runtime_for_task_process_async(
        required_extension_names={"test-extension"},
    )

    stored = await _stored(factory, BROKEN)
    if pip_fails:
        assert stored.deps_status == ExtensionDepsStatus.ERROR
        assert stored.error_message.startswith("Dependency installation failed: No matching")
    else:
        assert stored.deps_status == ExtensionDepsStatus.READY
        assert stored.error_message is None
    # The healthy extension's READY status was not rewritten.
    assert (await _stored(factory, "test-extension")).deps_status == ExtensionDepsStatus.READY


@pytest.mark.asyncio
async def test_required_extension_left_installing_is_installed_and_then_runs(extension_runtime):
    factory, deps, reloads = extension_runtime
    ensure = runtime._ensure_extension_runtime_for_task_process_async
    await ensure(required_extension_names={"test-extension"})
    async with factory() as session:
        record = (await session.execute(select(ExtensionRecord))).scalars().one()
        record.deps_status = ExtensionDepsStatus.INSTALLING
        session.add(record)
        await session.commit()

    assert await ensure(required_extension_names={"test-extension"}) is False

    assert (await _stored(factory, "test-extension")).deps_status == ExtensionDepsStatus.READY
    assert len(deps.runs) == 2
    assert reloads.await_count == 1


@pytest.mark.asyncio
async def test_warm_parent_takes_reported_local_failures_without_running_pip(extension_runtime):
    _, deps, reloads = extension_runtime
    await deps.add_extension(BROKEN)
    ensure = runtime._ensure_extension_runtime_for_task_process_async
    await ensure()
    assert len(deps.runs) == 2

    runtime._extension_child_report = (
        runtime._extension_runtime_generation, {BROKEN: "No matching wheel", "removed": "x"},
    )
    assert await ensure(install_dependencies=False) is True
    assert dependency_bootstrap.local_dependency_failures() == {BROKEN: "No matching wheel"}

    # A refresh without a report keeps what the parent knows.
    assert await ensure(install_dependencies=False) is False
    assert dependency_bootstrap.local_dependency_failures() == {BROKEN: "No matching wheel"}
    assert len(deps.runs) == 2
    assert reloads.await_count == 2


@pytest.mark.asyncio
async def test_reinstall_same_version_reloads_once_per_worker(extension_runtime):
    factory, deps, reloads = extension_runtime
    generations = {}
    for worker in ("a", "b"):
        runtime._extension_runtime_initialized = False
        await runtime._ensure_extension_runtime_for_task_process_async()
        generations[worker] = runtime._extension_runtime_generation

    async with factory() as session:
        record = (await session.execute(select(ExtensionRecord))).scalars().one()
        record.installed_at += timedelta(seconds=1)
        session.add(record)
        await session.commit()

    for _ in range(2):
        for worker in ("a", "b"):
            runtime._extension_runtime_generation = generations[worker]
            await runtime._ensure_extension_runtime_for_task_process_async()
            generations[worker] = runtime._extension_runtime_generation

    assert len(deps.runs) == 4
    assert reloads.await_count == 4


@pytest.mark.asyncio
async def test_repeated_full_sync_does_not_write_extension_state(extension_runtime):
    factory, _, _ = extension_runtime
    async with factory() as session:
        manager = await runtime.get_extension_manager(session=session)
        await manager.sync_installed_extensions()
        record = (await session.execute(select(ExtensionRecord))).scalars().one()
        timestamp = record.updated_at
        for _ in range(3):
            await manager.sync_installed_extensions()
            await session.refresh(record)
            assert record.updated_at == timestamp


@pytest.mark.asyncio
async def test_installation_the_gateway_may_still_be_working_on_is_not_settled(extension_runtime):
    factory, deps, _ = extension_runtime
    ensure = runtime._ensure_extension_runtime_for_task_process_async
    await deps.add_extension(
        BROKEN, deps_status=ExtensionDepsStatus.INSTALLING, installed_at=datetime.now(UTC),
    )

    # A task that does not need it runs; READY is not published before the Gateway is done.
    await ensure(required_extension_names={"test-extension"})
    assert (await _stored(factory, BROKEN)).deps_status == ExtensionDepsStatus.INSTALLING

    # A task that needs it is refused, as before.
    with pytest.raises(RuntimeError, match="dependencies are not READY: installing"):
        await ensure(required_extension_names={BROKEN})
    assert (await _stored(factory, BROKEN)).deps_status == ExtensionDepsStatus.INSTALLING


@pytest.mark.asyncio
async def test_warm_parent_does_not_acknowledge_an_installation_the_child_did_not_prepare(
    extension_runtime,
):
    factory, deps, _ = extension_runtime
    ensure = runtime._ensure_extension_runtime_for_task_process_async
    await ensure()
    prepared = runtime._extension_runtime_generation

    # The child asked for the refresh; a new installation arrives while its task still runs.
    async with factory() as session:
        record = (await session.execute(select(ExtensionRecord))).scalars().one()
        record.installed_at += timedelta(seconds=1)
        session.add(record)
        await session.commit()
    runtime._extension_child_report = (prepared, {})
    await ensure(install_dependencies=False)
    assert runtime._extension_runtime_generation == prepared

    # So the next task still installs the new installation in this container.
    assert await ensure(required_extension_names={"test-extension"}) is True
    assert deps.runs == ["test-extension", "test-extension"]
