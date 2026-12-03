from types import SimpleNamespace

import pytest

from src.enums import ExtensionDepsStatus
from src.modules.extension_management.infra import dependency_manager as dependency_module
from src.modules.extension_management.infra.dependency_manager import (
    ExtensionDependencyManager,
)

import config


def test_gateway_extension_client_uses_configured_visibility_timeout() -> None:
    manager = ExtensionDependencyManager.create_with_celery()
    celery_client = manager._celery_client
    timeout = config.CELERY.CELERY_VISIBILITY_TIMEOUT_SEC

    assert celery_client is not None
    assert celery_client.conf.broker_transport_options["visibility_timeout"] == timeout
    assert celery_client.conf.result_backend_transport_options["visibility_timeout"] == timeout
    assert celery_client.conf.visibility_timeout == timeout


class _Result:
    def __init__(self, records):
        self._records = records

    def scalars(self):
        return SimpleNamespace(all=lambda: self._records)


class _Session:
    def __init__(self, records):
        self._records = records

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def execute(self, _stmt):
        return _Result(self._records)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("record", "expected_fragment"),
    [
        (SimpleNamespace(name="ext", manifest_json={}, is_installed=True, is_enabled=True, deps_status=ExtensionDepsStatus.READY), None),
        (SimpleNamespace(name="ext", manifest_json={}, is_installed=True, is_enabled=True, deps_status=ExtensionDepsStatus.INSTALLING), "deps_installing"),
        (SimpleNamespace(name="ext", manifest_json={}, is_installed=True, is_enabled=True, deps_status=ExtensionDepsStatus.ERROR), "deps_error"),
        (SimpleNamespace(name="ext", manifest_json={}, is_installed=True, is_enabled=False, deps_status=ExtensionDepsStatus.READY), "disabled"),
        (SimpleNamespace(name="ext", manifest_json={}, is_installed=False, is_enabled=True, deps_status=ExtensionDepsStatus.NOT_INSTALLED), "not_installed"),
    ],
)
async def test_extension_availability_requires_executable_readiness(
    monkeypatch,
    record,
    expected_fragment,
):
    monkeypatch.setattr(
        dependency_module,
        "AsyncSessionLocal",
        lambda: _Session([record]),
    )

    missing, not_ready = await ExtensionDependencyManager().check_extensions_availability({"ext"})

    assert missing == []
    if expected_fragment is None:
        assert not_ready == []
    else:
        assert len(not_ready) == 1
        assert expected_fragment in not_ready[0]


@pytest.mark.asyncio
async def test_extension_availability_reports_missing(monkeypatch):
    monkeypatch.setattr(dependency_module, "AsyncSessionLocal", lambda: _Session([]))

    missing, not_ready = await ExtensionDependencyManager().check_extensions_availability({"missing"})

    assert missing == ["missing"]
    assert not_ready == []


@pytest.mark.asyncio
@pytest.mark.parametrize("publish_status", [False, True])
@pytest.mark.parametrize("returncode", [0, 1])
async def test_local_dependency_install_does_not_change_shared_readiness(
    async_test_db_engine, monkeypatch, tmp_path, publish_status, returncode,
):
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from sqlmodel import select

    from src.modules.extension_management.infra.db_models import ExtensionRecord

    factory = async_sessionmaker(async_test_db_engine, expire_on_commit=False)
    record = ExtensionRecord(
        name="deps-test", display_name="Deps", is_installed=True,
        deps_status=ExtensionDepsStatus.READY, install_path=str(tmp_path),
        manifest_json={"requirements": ["example-package==1.0"]},
    )
    async with factory() as session:
        session.add(record)
        await session.commit()
        await session.refresh(record)
        original_timestamp = record.updated_at

    monkeypatch.setattr(dependency_module, "AsyncSessionLocal", factory)
    transitions = []

    def run_pip(*_args, **_kwargs):
        return SimpleNamespace(returncode=returncode, stderr="install failed", stdout="")

    monkeypatch.setattr(dependency_module.subprocess, "run", run_pip)
    manager = ExtensionDependencyManager()
    update_status = manager.update_deps_status

    async def track_status(name, status):
        transitions.append(status)
        return await update_status(name, status)

    monkeypatch.setattr(manager, "update_deps_status", track_status)
    result = await manager.install_dependencies("deps-test", publish_status=publish_status)
    assert result.success is (returncode == 0)

    async with factory() as session:
        stored = (await session.execute(select(ExtensionRecord))).scalars().one()
        if publish_status:
            expected = ExtensionDepsStatus.READY if returncode == 0 else ExtensionDepsStatus.ERROR
            assert transitions == [ExtensionDepsStatus.INSTALLING, expected]
            assert stored.deps_status == expected
        else:
            assert transitions == []
            assert stored.deps_status == ExtensionDepsStatus.READY
            assert stored.updated_at == original_timestamp


@pytest.mark.asyncio
async def test_repeating_dependency_status_does_not_change_timestamp(
    async_test_db_engine, monkeypatch,
):
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from sqlmodel import select

    from src.modules.extension_management.infra.db_models import ExtensionRecord

    factory = async_sessionmaker(async_test_db_engine, expire_on_commit=False)
    async with factory() as session:
        record = ExtensionRecord(
            name="ready", display_name="Ready", deps_status=ExtensionDepsStatus.READY,
        )
        session.add(record)
        await session.commit()
        await session.refresh(record)
        timestamp = record.updated_at
    monkeypatch.setattr(dependency_module, "AsyncSessionLocal", factory)
    await ExtensionDependencyManager().update_deps_status("ready", ExtensionDepsStatus.READY)
    async with factory() as session:
        record = (await session.execute(select(ExtensionRecord))).scalars().one()
        assert record.updated_at == timestamp


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "same_installation", "settled"),
    [
        (ExtensionDepsStatus.INSTALLING, True, True),
        # A newer installation and a status somebody already published are left alone.
        (ExtensionDepsStatus.INSTALLING, False, False),
        (ExtensionDepsStatus.READY, True, False),
        (ExtensionDepsStatus.ERROR, True, False),
    ],
)
@pytest.mark.parametrize("error", [None, "No matching distribution"])
async def test_settle_installing_status_is_compare_and_set(
    async_test_db_engine, monkeypatch, status, same_installation, settled, error,
):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker
    from sqlmodel import select

    from src.modules.extension_management.infra.db_models import ExtensionRecord

    factory = async_sessionmaker(async_test_db_engine, expire_on_commit=False)
    installed_at = datetime(2026, 1, 1, tzinfo=UTC)
    async with factory() as session:
        session.add(ExtensionRecord(
            name="settle", display_name="Settle", is_installed=True, deps_status=status,
            installed_at=installed_at,
            error_message="Dependency installation failed: earlier attempt",
        ))
        await session.commit()
    monkeypatch.setattr(dependency_module, "AsyncSessionLocal", factory)

    assert await ExtensionDependencyManager().settle_installing_status(
        "settle",
        installed_at=installed_at if same_installation else installed_at + timedelta(seconds=1),
        error_message=error,
    ) is settled

    async with factory() as session:
        stored = (await session.execute(select(ExtensionRecord))).scalars().one()
    if not settled:
        assert stored.deps_status == status
        assert stored.error_message == "Dependency installation failed: earlier attempt"
    elif error is None:
        assert stored.deps_status == ExtensionDepsStatus.READY
        assert stored.error_message is None
    else:
        assert stored.deps_status == ExtensionDepsStatus.ERROR
        assert stored.error_message == "Dependency installation failed: No matching distribution"


@pytest.mark.asyncio
async def test_ready_status_clears_the_error_of_an_earlier_installation(
    async_test_db_engine, monkeypatch,
):
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from sqlmodel import select

    from src.modules.extension_management.infra.db_models import ExtensionRecord

    factory = async_sessionmaker(async_test_db_engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all([
            ExtensionRecord(
                name="deps", display_name="Deps", deps_status=ExtensionDepsStatus.ERROR,
                error_message="Dependency installation failed: No matching distribution",
            ),
            ExtensionRecord(
                name="other", display_name="Other", deps_status=ExtensionDepsStatus.INSTALLING,
                error_message="Extension node import failed: boom",
            ),
        ])
        await session.commit()
    monkeypatch.setattr(dependency_module, "AsyncSessionLocal", factory)

    manager = ExtensionDependencyManager()
    await manager.update_deps_status("deps", ExtensionDepsStatus.READY)
    await manager.update_deps_status("other", ExtensionDepsStatus.READY)

    async with factory() as session:
        stored = {
            item.name: item
            for item in (await session.execute(select(ExtensionRecord))).scalars().all()
        }
    assert stored["deps"].deps_status == ExtensionDepsStatus.READY
    assert stored["deps"].error_message is None
    # An error of another kind is not a dependency error and stays.
    assert stored["other"].error_message == "Extension node import failed: boom"


def test_install_task_is_sent_once_without_asking_for_active_workers():
    from unittest.mock import MagicMock

    celery_client = MagicMock()

    assert ExtensionDependencyManager(celery_client).send_install_task("ext") is True

    celery_client.control.inspect.assert_not_called()
    celery_client.send_task.assert_called_once_with(
        "task_worker.install_extension_deps",
        args=[{"extension_name": "ext"}],
        queue=config.CELERY.CELERY_DEPS_QUEUE,
        exchange=config.CELERY.CELERY_DEPS_EXCHANGE,
        routing_key=config.CELERY.CELERY_DEPS_QUEUE,
    )


def test_install_task_send_failure_is_reported_not_raised():
    from unittest.mock import MagicMock

    celery_client = MagicMock()
    celery_client.send_task.side_effect = ConnectionError("broker is down")

    assert ExtensionDependencyManager(celery_client).send_install_task("ext") is False
    assert ExtensionDependencyManager().send_install_task("ext") is False


@pytest.mark.asyncio
async def test_recent_installation_is_not_settled(async_test_db_engine, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.ext.asyncio import async_sessionmaker
    from sqlmodel import select

    from src.modules.extension_management.infra.db_models import ExtensionRecord

    factory = async_sessionmaker(async_test_db_engine, expire_on_commit=False)
    grace = config.EXTENSIONS.INSTALLING_SETTLE_GRACE_SEC
    installed_at = datetime.now(UTC) - timedelta(seconds=grace - 30)
    async with factory() as session:
        session.add(ExtensionRecord(
            name="recent", display_name="Recent", is_installed=True,
            deps_status=ExtensionDepsStatus.INSTALLING, installed_at=installed_at,
        ))
        await session.commit()
        stored_installed_at = (
            await session.execute(select(ExtensionRecord.installed_at))
        ).scalar_one()
    monkeypatch.setattr(dependency_module, "AsyncSessionLocal", factory)
    manager = ExtensionDependencyManager()

    # The Gateway may still be installing it: neither result is published yet.
    for error in (None, "No matching distribution"):
        assert await manager.settle_installing_status(
            "recent", installed_at=stored_installed_at, error_message=error,
        ) is False

    monkeypatch.setattr(config.EXTENSIONS, "INSTALLING_SETTLE_GRACE_SEC", 10)
    assert await manager.settle_installing_status(
        "recent", installed_at=stored_installed_at, error_message=None,
    ) is True
