from __future__ import annotations

import asyncio
import socket
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import Session
from usrak.core.security import hash_password

from services.installation_manager.infrastructure.maintenance_database import (
    blocking_tasks_sql,
    close_sql,
    drain_sql,
    pause_workers_sql,
    reopen_sql,
    resume_workers_sql,
)
from services.orchestrator import task_finalizer
from services.orchestrator.execution_registry import TaskExecutionRegistry
from services.orchestrator.execution_supervisor import TaskExecutionSupervisor
from services.orchestrator.listeners import HeartbeatListenerHealth

from src import enums
from src.models.organization import OrganizationRecord
from src.modules.project.infra.db_models import ProjectRecord
from src.modules.task_execution.domain.entities import (
    NestedTaskParent,
    NestedWaitReservation,
    TaskExecution,
)
from src.modules.task_execution.domain.exceptions import TaskAdmissionClosed, WorkerDrainInProgress
from src.modules.task_execution.domain.types import (
    TaskExecutionStatus,
    TaskSource,
    TaskTerminationReason,
    TerminationMechanism,
    TerminationScope,
)
from src.modules.task_execution.domain.value_objects import TerminationDetail
from src.modules.task_execution.flow.use_cases import (
    FailPendingExecutionUseCase,
    FinalizeReconciledExecutionUseCase,
    ListWorkerOwnedActiveExecutionsUseCase,
    PublishPendingDispatchesUseCase,
    RequestStopUseCase,
    ReserveNestedWaitUseCase,
)
from src.modules.task_execution.infra.db_models import TaskDispatchOutboxRecord, TaskRecord
from src.modules.task_execution.infra.gateways.broker_facts import ValkeyBrokerFacts
from src.modules.task_execution.infra.gateways.cancellation import ValkeyTaskCancellationGateway
from src.modules.task_execution.infra.gateways.nested_wait import RedisNestedWaitReservationGateway
from src.modules.task_execution.infra.repositories import SQLTaskExecutionRepository
from src.modules.user.infra.db_models import UserRecord
from src.pipeline.execution_mode import PipelineExecutionMode

pytestmark = pytest.mark.docker_required


class _Transport:
    def __init__(self) -> None:
        self.published: list[str] = []

    def publish(self, *, task_id: str, payload) -> None:
        self.published.append(task_id)

    def revoke(self, *, task_id: str, terminate: bool = False) -> None:
        return None


@pytest.fixture()
def execution_identity(test_db_engine):
    suffix = uuid4().hex
    org = OrganizationRecord(id=f"org-{suffix}", name=f"Task execution org {suffix}")
    user = UserRecord(
        id=f"user-{suffix}",
        email=f"task-{suffix}@example.com",
        hashed_password=hash_password("TestPassword123"),
        auth_provider="email",
        is_verified=True,
        is_active=True,
        role=enums.DVTDefaultRoles.ADMIN,
        organization_id=org.id,
    )
    project = ProjectRecord(
        id=f"project-{suffix}",
        name="Task execution integration",
        user_id=user.id,
        organization_id=org.id,
    )
    org_id = str(org.id)
    user_id = str(user.id)
    project_id = str(project.id)
    with Session(test_db_engine) as session:
        session.add(org)
        session.flush()
        session.add(user)
        session.flush()
        session.add(project)
        session.commit()
    try:
        yield org_id, user_id, project_id
    finally:
        with Session(test_db_engine) as session:
            session.execute(sa.delete(TaskRecord).where(TaskRecord.project_id == project_id))
            session.execute(sa.delete(ProjectRecord).where(ProjectRecord.id == project_id))
            session.execute(sa.delete(UserRecord).where(UserRecord.id == user_id))
            session.execute(sa.delete(OrganizationRecord).where(OrganizationRecord.id == org_id))
            session.commit()


def _redis_url(redis_container) -> str:
    return (
        f"redis://{redis_container.get_container_host_ip()}:"
        f"{redis_container.get_exposed_port(6379)}/0"
    )


def _unavailable_redis_url() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"redis://127.0.0.1:{port}/0"


def _execution(
    *,
    task_id: str,
    org_id: str,
    user_id: str,
    project_id: str,
) -> TaskExecution:
    return TaskExecution(
        task_id=task_id,
        user_id=user_id,
        organization_id=org_id,
        project_id=project_id,
        mode=PipelineExecutionMode.FULL,
        source=TaskSource.API,
        status=TaskExecutionStatus.PENDING,
    )


@pytest.fixture()
def repository(test_db_async_engine):
    factory = async_sessionmaker(test_db_async_engine, expire_on_commit=False)
    return SQLTaskExecutionRepository(factory), factory


@pytest.mark.asyncio(loop_scope="session")
async def test_nested_admission_rejection_atomically_fails_pending_execution(
    repository,
    execution_identity,
    test_db_engine,
):
    repo, _factory = repository
    org_id, user_id, project_id = execution_identity
    task_id = f"nested-rejected-{uuid4().hex}"
    with Session(test_db_engine) as session:
        session.add(
            TaskRecord(
                task_id=task_id,
                mode=PipelineExecutionMode.FULL,
                status=TaskExecutionStatus.PENDING,
                source=TaskSource.NODE,
                user_id=user_id,
                organization_id=org_id,
                project_id=project_id,
            )
        )
        session.commit()

    failed = await FailPendingExecutionUseCase(repo).execute(
        task_id=task_id,
        termination_reason=TaskTerminationReason.NESTED_WAIT_CAPACITY_LOST,
        message="nested wait capacity unavailable",
    )

    assert failed is not None
    assert failed.status == TaskExecutionStatus.ERROR
    assert failed.termination_reason == TaskTerminationReason.NESTED_WAIT_CAPACITY_LOST
    with Session(test_db_engine) as session:
        row = session.exec(sa.select(TaskRecord).where(TaskRecord.task_id == task_id)).scalar_one()
    assert row.status == TaskExecutionStatus.ERROR
    assert row.termination_reason == TaskTerminationReason.NESTED_WAIT_CAPACITY_LOST
    assert row.message == "nested wait capacity unavailable"
    assert await repo.pending_dispatches(limit=10) == []


@pytest.mark.asyncio(loop_scope="session")
async def test_durable_outbox_survives_publisher_recreation(repository, execution_identity):
    repo, factory = repository
    org_id, user_id, project_id = execution_identity
    task_id = f"task-{uuid4().hex}"
    await repo.enqueue_with_dispatch(
        _execution(task_id=task_id, org_id=org_id, user_id=user_id, project_id=project_id),
        {"task_id": task_id},
    )

    # Simulated Orchestrator restart: new repository/use-case objects, same DB.
    restarted_repo = SQLTaskExecutionRepository(factory)
    transport = _Transport()
    published = await PublishPendingDispatchesUseCase(restarted_repo, transport).execute()

    assert published == 1
    assert transport.published == [task_id]
    assert await restarted_repo.pending_dispatches(limit=10) == []


@pytest.mark.asyncio(loop_scope="session")
async def test_duplicate_delivery_has_single_atomic_claim(repository, execution_identity):
    repo, _factory = repository
    org_id, user_id, project_id = execution_identity
    task_id = f"task-{uuid4().hex}"
    await repo.enqueue_with_dispatch(
        _execution(task_id=task_id, org_id=org_id, user_id=user_id, project_id=project_id),
        {"task_id": task_id},
    )

    first, second = await asyncio.gather(
        repo.claim(task_id=task_id, worker_id="worker-a"),
        repo.claim(task_id=task_id, worker_id="worker-b"),
    )

    assert sorted([first, second]) == [False, True]


@pytest.mark.asyncio(loop_scope="session")
async def test_rearms_only_lost_dispatches_of_claimable_tasks(
    repository,
    execution_identity,
    test_db_engine,
):
    repo, _factory = repository
    org_id, user_id, project_id = execution_identity
    now = datetime.now(tz=UTC)
    cutoff = now - timedelta(minutes=30)
    old = now - timedelta(hours=1)
    rows = {
        "lost": (TaskExecutionStatus.QUEUED, old),
        "fresh": (TaskExecutionStatus.QUEUED, now - timedelta(minutes=1)),
        "started": (TaskExecutionStatus.STARTED, old),
        "finished": (TaskExecutionStatus.SUCCESS, old),
    }
    task_ids = {name: f"rearm-{name}-{uuid4().hex}" for name in rows}
    with Session(test_db_engine) as session:
        for name, (status, _published_at) in rows.items():
            session.add(
                TaskRecord(
                    task_id=task_ids[name],
                    mode=PipelineExecutionMode.FULL,
                    status=status,
                    source=TaskSource.API,
                    user_id=user_id,
                    organization_id=org_id,
                    project_id=project_id,
                )
            )
        session.flush()
        for name, (_status, published_at) in rows.items():
            session.add(
                TaskDispatchOutboxRecord(
                    task_id=task_ids[name],
                    payload={"task_id": task_ids[name]},
                    status="PUBLISHED",
                    published_at=published_at,
                    attempts=2,
                )
            )
        session.commit()

    assert await repo.rearm_dispatches_published_before(
        cutoff=cutoff, queued_since=now - timedelta(days=1), limit=100,
    ) == 1

    pending_ids = {item.task_id for item in await repo.pending_dispatches(limit=1000)}
    assert task_ids["lost"] in pending_ids
    assert pending_ids.isdisjoint({task_ids["fresh"], task_ids["started"], task_ids["finished"]})
    with Session(test_db_engine) as session:
        outbox = {
            row.task_id: row
            for row in session.exec(
                sa.select(TaskDispatchOutboxRecord).where(
                    TaskDispatchOutboxRecord.task_id.in_(tuple(task_ids.values()))
                )
            ).scalars()
        }
    lost = outbox[task_ids["lost"]]
    assert (lost.status, lost.published_at, lost.attempts) == ("PENDING", None, 2)
    assert lost.last_error
    assert {outbox[task_ids[name]].status for name in ("fresh", "started", "finished")} == {
        "PUBLISHED"
    }


@pytest.mark.asyncio(loop_scope="session")
async def test_broker_facts_sum_all_kombu_priority_lists(redis_container):
    from celery import Celery

    queue = f"tasks.facts-{uuid4().hex}"
    app = Celery("broker-facts-test", broker=_redis_url(redis_container))
    try:
        app.send_task("noop", queue=queue)
        app.send_task("noop", queue=queue, priority=5)
        app.send_task("noop", queue=queue, priority=9)
    finally:
        app.close()

    snapshot = await ValkeyBrokerFacts(
        redis_url=_redis_url(redis_container),
        task_queue=queue,
    ).snapshot()

    assert snapshot.task_queue_depth == 3
    now = datetime.now(tz=UTC)
    assert snapshot.started_at is not None
    assert now - timedelta(hours=1) < snapshot.started_at <= now
    empty = await ValkeyBrokerFacts(
        redis_url=_redis_url(redis_container),
        task_queue=f"tasks.empty-{uuid4().hex}",
    ).snapshot()
    assert empty.task_queue_depth == 0


@pytest.mark.asyncio(loop_scope="session")
async def test_broker_facts_are_unknown_when_valkey_is_unreachable():
    snapshot = await ValkeyBrokerFacts(
        redis_url=_unavailable_redis_url(),
        task_queue="tasks.worker",
        timeout_sec=0.5,
    ).snapshot()

    assert (snapshot.started_at, snapshot.task_queue_depth) == (None, None)


@pytest.mark.asyncio(loop_scope="session")
async def test_concurrent_enqueue_cannot_let_older_task_supersede_newer(
    repository,
    execution_identity,
    test_db_engine,
):
    repo, factory = repository
    org_id, user_id, project_id = execution_identity
    older_id = f"older-{uuid4().hex}"
    newer_id = f"newer-{uuid4().hex}"
    base = datetime.now(tz=UTC)

    with Session(test_db_engine) as session:
        session.add_all([
            TaskRecord(
                task_id=older_id,
                mode=PipelineExecutionMode.FULL,
                status=TaskExecutionStatus.PENDING,
                source=TaskSource.API,
                queued_at=base,
                user_id=user_id,
                organization_id=org_id,
                project_id=project_id,
            ),
            TaskRecord(
                task_id=newer_id,
                mode=PipelineExecutionMode.FULL,
                status=TaskExecutionStatus.PENDING,
                source=TaskSource.API,
                queued_at=base + timedelta(microseconds=1),
                user_id=user_id,
                organization_id=org_id,
                project_id=project_id,
            ),
        ])
        session.commit()

    older = _execution(task_id=older_id, org_id=org_id, user_id=user_id, project_id=project_id)
    newer = _execution(task_id=newer_id, org_id=org_id, user_id=user_id, project_id=project_id)
    await asyncio.gather(
        repo.enqueue_with_dispatch(newer, {"task_id": newer_id}),
        SQLTaskExecutionRepository(factory).enqueue_with_dispatch(older, {"task_id": older_id}),
    )

    async with factory() as session:
        rows = {
            row.task_id: row
            for row in (
                await session.scalars(
                    sa.select(TaskRecord).where(TaskRecord.task_id.in_((older_id, newer_id)))
                )
            ).all()
        }

    assert rows[older_id].status == TaskExecutionStatus.CANCELLED
    assert rows[older_id].termination_reason == TaskTerminationReason.SUPERSEDED_BY_NEWER_EXECUTION
    assert rows[newer_id].status == TaskExecutionStatus.QUEUED


@pytest.mark.asyncio(loop_scope="session")
async def test_reversed_enqueue_arrival_keeps_only_persisted_newest_root_runnable(
    repository,
    execution_identity,
    test_db_engine,
):
    repo, _factory = repository
    org_id, user_id, project_id = execution_identity
    older_id = f"older-reversed-{uuid4().hex}"
    newer_id = f"newer-reversed-{uuid4().hex}"
    base = datetime.now(tz=UTC)

    with Session(test_db_engine) as session:
        session.add_all([
            TaskRecord(
                task_id=older_id,
                mode=PipelineExecutionMode.FULL,
                status=TaskExecutionStatus.PENDING,
                source=TaskSource.API,
                queued_at=base,
                user_id=user_id,
                organization_id=org_id,
                project_id=project_id,
            ),
            TaskRecord(
                task_id=newer_id,
                mode=PipelineExecutionMode.FULL,
                status=TaskExecutionStatus.PENDING,
                source=TaskSource.API,
                queued_at=base + timedelta(seconds=1),
                user_id=user_id,
                organization_id=org_id,
                project_id=project_id,
            ),
        ])
        session.commit()

    newer_result = await repo.enqueue_with_dispatch(
        _execution(task_id=newer_id, org_id=org_id, user_id=user_id, project_id=project_id),
        {"task_id": newer_id},
    )
    older_result = await repo.enqueue_with_dispatch(
        _execution(task_id=older_id, org_id=org_id, user_id=user_id, project_id=project_id),
        {"task_id": older_id},
    )

    assert newer_result.execution.status == TaskExecutionStatus.QUEUED
    assert older_result.execution.status == TaskExecutionStatus.CANCELLED
    assert older_result.execution.termination_reason == (
        TaskTerminationReason.SUPERSEDED_BY_NEWER_EXECUTION
    )
    pending = await repo.pending_dispatches(limit=10)
    assert [item.task_id for item in pending] == [newer_id]


@pytest.mark.asyncio(loop_scope="session")
async def test_cancel_requested_cannot_race_into_success(repository, execution_identity):
    repo, _factory = repository
    org_id, user_id, project_id = execution_identity
    task_id = f"task-{uuid4().hex}"
    await repo.enqueue_with_dispatch(
        _execution(task_id=task_id, org_id=org_id, user_id=user_id, project_id=project_id),
        {"task_id": task_id},
    )
    assert await repo.claim(task_id=task_id, worker_id="worker-a")
    assert await repo.mark_running(task_id=task_id, worker_id="worker-a")
    task = await repo.request_stop(
        task_id=task_id,
        reason=TaskTerminationReason.USER_STOP,
        hard=False,
    )
    assert task is not None and task.status == TaskExecutionStatus.CANCEL_REQUESTED

    assert not await repo.finalize(task_id=task_id, worker_id="worker-a", status="SUCCESS")
    assert await repo.finalize(
        task_id=task_id,
        worker_id="worker-a",
        status="CANCELLED",
        termination_reason=TaskTerminationReason.USER_STOP,
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_postgres_termination_precedence_upgrades_stop_to_oom_error(
    repository,
    execution_identity,
    test_db_engine,
):
    repo, _factory = repository
    org_id, user_id, project_id = execution_identity
    task_id = f"precedence-{uuid4().hex}"
    await repo.enqueue_with_dispatch(
        _execution(task_id=task_id, org_id=org_id, user_id=user_id, project_id=project_id),
        {"task_id": task_id},
    )
    assert await repo.claim(task_id=task_id, worker_id="worker-a")
    assert await repo.mark_running(task_id=task_id, worker_id="worker-a")

    first = await repo.request_stop(
        task_id=task_id,
        reason=TaskTerminationReason.USER_STOP,
        hard=False,
    )
    second = await repo.request_stop(
        task_id=task_id,
        reason=TaskTerminationReason.OOM_GUARD,
        hard=True,
    )

    assert first is not None and first.termination_reason == TaskTerminationReason.USER_STOP
    assert second is not None and second.termination_reason == TaskTerminationReason.OOM_GUARD
    assert not await repo.finalize(
        task_id=task_id,
        worker_id="worker-a",
        status="CANCELLED",
        termination_reason=TaskTerminationReason.USER_STOP,
    )
    assert await repo.finalize(task_id=task_id, worker_id="worker-a", status="ERROR")

    with Session(test_db_engine) as session:
        row = session.exec(sa.select(TaskRecord).where(TaskRecord.task_id == task_id)).scalar_one()
    assert row.status == TaskExecutionStatus.ERROR
    assert row.termination_reason == TaskTerminationReason.OOM_GUARD


def _hearing_listener_health() -> HeartbeatListenerHealth:
    """A listener that has been hearing long enough for heartbeat absence to count."""
    now = time.time()
    return HeartbeatListenerHealth(hearing_since=now - 3600, last_traffic_at=now - 1)


class _SupervisorWorker:
    def __init__(self, *, alive: bool) -> None:
        self.alive = alive

    def is_alive(self, *_args) -> bool:
        return self.alive


class _SupervisorWorkerRegistry:
    def __init__(self, worker=None) -> None:
        self.worker = worker

    def reap_dead_workers(self, _now):
        return []

    def get(self, _worker_id):
        return self.worker

    def mark_busy(self, **_kwargs):
        return None

    def mark_idle(self, **_kwargs):
        return None


class _SupervisorScheduler:
    def __init__(self, worker=None) -> None:
        self.registry = _SupervisorWorkerRegistry(worker)


@pytest.mark.asyncio(loop_scope="session")
async def test_postgres_active_claim_without_telemetry_reconciles_worker_lost(
    repository,
    execution_identity,
    monkeypatch,
    test_db_engine,
):
    repo, _factory = repository
    org_id, user_id, project_id = execution_identity
    task_id = f"claim-lost-{uuid4().hex}"
    await repo.enqueue_with_dispatch(
        _execution(task_id=task_id, org_id=org_id, user_id=user_id, project_id=project_id),
        {"task_id": task_id},
    )
    assert await repo.claim(task_id=task_id, worker_id="worker-dead")

    facade = SimpleNamespace(
        list_worker_owned_active=ListWorkerOwnedActiveExecutionsUseCase(repo),
        finalize_reconciled=FinalizeReconciledExecutionUseCase(repo),
        release_nested_wait=SimpleNamespace(execute=AsyncMock()),
    )
    monkeypatch.setattr(
        "services.orchestrator.execution_supervisor.build_task_execution_facade",
        lambda **_kwargs: facade,
    )
    monkeypatch.setattr(
        "services.orchestrator.execution_supervisor.publish_task_terminal_event",
        AsyncMock(),
    )
    supervisor = TaskExecutionSupervisor(
        registry=TaskExecutionRegistry(),
        scheduler=_SupervisorScheduler(_SupervisorWorker(alive=False)),
        heartbeat_health=_hearing_listener_health,
    )

    await supervisor._reconcile_stale_executions()

    with Session(test_db_engine) as session:
        row = session.exec(sa.select(TaskRecord).where(TaskRecord.task_id == task_id)).scalar_one()
    assert row.status == TaskExecutionStatus.ERROR
    assert row.termination_reason == TaskTerminationReason.WORKER_LOST


@pytest.mark.asyncio(loop_scope="session")
async def test_postgres_running_recovers_after_orchestrator_restart_with_empty_registry(
    repository,
    execution_identity,
    monkeypatch,
    test_db_engine,
):
    repo, _factory = repository
    org_id, user_id, project_id = execution_identity
    task_id = f"restart-lost-{uuid4().hex}"
    await repo.enqueue_with_dispatch(
        _execution(task_id=task_id, org_id=org_id, user_id=user_id, project_id=project_id),
        {"task_id": task_id},
    )
    assert await repo.claim(task_id=task_id, worker_id="worker-gone")
    assert await repo.mark_running(task_id=task_id, worker_id="worker-gone")

    facade = SimpleNamespace(
        list_worker_owned_active=ListWorkerOwnedActiveExecutionsUseCase(repo),
        finalize_reconciled=FinalizeReconciledExecutionUseCase(repo),
        release_nested_wait=SimpleNamespace(execute=AsyncMock()),
    )
    monkeypatch.setattr(
        "services.orchestrator.execution_supervisor.build_task_execution_facade",
        lambda **_kwargs: facade,
    )
    monkeypatch.setattr(
        "services.orchestrator.execution_supervisor.publish_task_terminal_event",
        AsyncMock(),
    )
    supervisor = TaskExecutionSupervisor(
        registry=TaskExecutionRegistry(),
        scheduler=_SupervisorScheduler(None),
        heartbeat_health=_hearing_listener_health,
    )

    await supervisor._reconcile_stale_executions()

    with Session(test_db_engine) as session:
        row = session.exec(sa.select(TaskRecord).where(TaskRecord.task_id == task_id)).scalar_one()
    assert row.status == TaskExecutionStatus.ERROR
    assert row.termination_reason == TaskTerminationReason.WORKER_LOST


@pytest.mark.asyncio(loop_scope="session")
async def test_post_commit_nested_wait_cleanup_failure_preserves_terminal_db_and_ws(
    repository,
    execution_identity,
    monkeypatch,
    test_db_engine,
):
    repo, factory = repository
    org_id, user_id, project_id = execution_identity
    task_id = f"redis-cleanup-failure-{uuid4().hex}"
    await repo.enqueue_with_dispatch(
        _execution(task_id=task_id, org_id=org_id, user_id=user_id, project_id=project_id),
        {"task_id": task_id},
    )
    assert await repo.claim(task_id=task_id, worker_id="worker-a")
    assert await repo.mark_running(task_id=task_id, worker_id="worker-a")

    release = AsyncMock(side_effect=RuntimeError("valkey unavailable"))
    finalize_reconciled = FinalizeReconciledExecutionUseCase(repo)
    facade = SimpleNamespace(
        finalize_reconciled=finalize_reconciled,
        release_nested_wait=SimpleNamespace(execute=release),
    )
    fake_ws = AsyncMock()
    fake_worker_registry = SimpleNamespace(mark_idle=lambda **_kwargs: None)
    monkeypatch.setattr(
        task_finalizer,
        "build_task_execution_facade",
        lambda **_kwargs: facade,
    )
    monkeypatch.setattr(
        task_finalizer,
        "get_task_execution_registry",
        lambda: TaskExecutionRegistry(),
    )
    monkeypatch.setattr(task_finalizer, "get_worker_registry", lambda: fake_worker_registry)
    monkeypatch.setattr(task_finalizer.shared_ws_forward, "get", AsyncMock(return_value=fake_ws))

    finalized = await task_finalizer.finalize_task_terminal_status(
        task_id=task_id,
        user_id=user_id,
        project_id=project_id,
        worker_id="worker-a",
        mode=PipelineExecutionMode.FULL,
        status=TaskExecutionStatus.ERROR,
        termination_reason=TaskTerminationReason.WORKER_LOST,
        error_message="worker lost",
    )

    assert finalized is True
    release.assert_awaited_once()
    fake_ws.send_message.assert_awaited_once()
    with Session(test_db_engine) as session:
        row = session.exec(sa.select(TaskRecord).where(TaskRecord.task_id == task_id)).scalar_one()
    assert row.status == TaskExecutionStatus.ERROR
    assert row.termination_reason == TaskTerminationReason.WORKER_LOST


@pytest.mark.asyncio(loop_scope="session")
async def test_valkey_stop_notification_has_postgres_fallback(
    repository,
    execution_identity,
    redis_container,
):
    repo, factory = repository
    org_id, user_id, project_id = execution_identity
    task_id = f"task-{uuid4().hex}"
    await repo.enqueue_with_dispatch(
        _execution(task_id=task_id, org_id=org_id, user_id=user_id, project_id=project_id),
        {"task_id": task_id},
    )
    assert await repo.claim(task_id=task_id, worker_id="worker-a")
    assert await repo.mark_running(task_id=task_id, worker_id="worker-a")

    gateway = ValkeyTaskCancellationGateway(
        factory,
        redis_url=_redis_url(redis_container),
        poll_interval_sec=0.05,
    )
    waiter = asyncio.create_task(gateway.wait_for_stop(task_id=task_id))
    await asyncio.sleep(0.05)
    await repo.request_stop(
        task_id=task_id,
        reason=TaskTerminationReason.USER_STOP,
        hard=False,
    )
    # Deliberately do not publish the Valkey wakeup: DB polling is the recovery path.
    assert await asyncio.wait_for(waiter, timeout=2) == TaskTerminationReason.USER_STOP


@pytest.mark.asyncio(loop_scope="session")
async def test_stop_watcher_polls_postgres_when_valkey_is_unavailable_before_subscribe(
    repository,
    execution_identity,
):
    repo, factory = repository
    org_id, user_id, project_id = execution_identity
    task_id = f"stop-no-valkey-{uuid4().hex}"
    await repo.enqueue_with_dispatch(
        _execution(task_id=task_id, org_id=org_id, user_id=user_id, project_id=project_id),
        {"task_id": task_id},
    )
    assert await repo.claim(task_id=task_id, worker_id="worker-a")
    assert await repo.mark_running(task_id=task_id, worker_id="worker-a")

    gateway = ValkeyTaskCancellationGateway(
        factory,
        redis_url=_unavailable_redis_url(),
        poll_interval_sec=0.05,
    )
    waiter = asyncio.create_task(gateway.wait_for_stop(task_id=task_id))
    await asyncio.sleep(0.15)
    stopped = await repo.request_stop(
        task_id=task_id,
        reason=TaskTerminationReason.USER_STOP,
        hard=False,
    )

    assert stopped is not None and stopped.status == TaskExecutionStatus.CANCEL_REQUESTED
    assert await asyncio.wait_for(waiter, timeout=2) == TaskTerminationReason.USER_STOP


@pytest.mark.asyncio(loop_scope="session")
async def test_redis_publish_failure_after_db_stop_does_not_reject_request(
    repository,
    execution_identity,
):
    repo, factory = repository
    org_id, user_id, project_id = execution_identity
    task_id = f"stop-publish-failure-{uuid4().hex}"
    await repo.enqueue_with_dispatch(
        _execution(task_id=task_id, org_id=org_id, user_id=user_id, project_id=project_id),
        {"task_id": task_id},
    )
    assert await repo.claim(task_id=task_id, worker_id="worker-a")
    assert await repo.mark_running(task_id=task_id, worker_id="worker-a")

    gateway = ValkeyTaskCancellationGateway(
        factory,
        redis_url=_unavailable_redis_url(),
        poll_interval_sec=0.05,
    )
    result = await RequestStopUseCase(repo, gateway, _Transport()).execute(
        task_id=task_id,
        reason=TaskTerminationReason.USER_STOP,
    )

    assert result is not None
    assert result.status == TaskExecutionStatus.CANCEL_REQUESTED
    async with factory() as session:
        row = await session.scalar(sa.select(TaskRecord).where(TaskRecord.task_id == task_id))
    assert row is not None
    assert row.status == TaskExecutionStatus.CANCEL_REQUESTED
    assert row.termination_reason == TaskTerminationReason.USER_STOP


@pytest.mark.asyncio(loop_scope="session")
async def test_stop_watcher_reconnects_to_valkey_without_mutating_lifecycle(
    repository,
    execution_identity,
    redis_container,
):
    repo, factory = repository
    org_id, user_id, project_id = execution_identity
    task_id = f"stop-reconnect-{uuid4().hex}"
    await repo.enqueue_with_dispatch(
        _execution(task_id=task_id, org_id=org_id, user_id=user_id, project_id=project_id),
        {"task_id": task_id},
    )
    assert await repo.claim(task_id=task_id, worker_id="worker-a")
    assert await repo.mark_running(task_id=task_id, worker_id="worker-a")

    gateway = ValkeyTaskCancellationGateway(
        factory,
        redis_url=_unavailable_redis_url(),
        poll_interval_sec=0.05,
    )
    waiter = asyncio.create_task(gateway.wait_for_stop(task_id=task_id))
    await asyncio.sleep(0.15)

    # Simulate Valkey becoming reachable again. The gateway must reconnect on its
    # own while PostgreSQL remains the only lifecycle writer.
    gateway._redis_url = _redis_url(redis_container)
    await asyncio.sleep(0.15)
    stopped = await repo.request_stop(
        task_id=task_id,
        reason=TaskTerminationReason.USER_STOP,
        hard=False,
    )
    assert stopped is not None and stopped.status == TaskExecutionStatus.CANCEL_REQUESTED
    await gateway.notify_stop(task_id=task_id)

    assert await asyncio.wait_for(waiter, timeout=2) == TaskTerminationReason.USER_STOP
    async with factory() as session:
        row = await session.scalar(sa.select(TaskRecord).where(TaskRecord.task_id == task_id))
    assert row is not None
    assert row.status == TaskExecutionStatus.CANCEL_REQUESTED
    assert row.termination_reason == TaskTerminationReason.USER_STOP


@pytest.mark.asyncio(loop_scope="session")
async def test_real_valkey_nested_wait_reservation_prevents_mutual_deadlock(redis_container):
    gateway = RedisNestedWaitReservationGateway(
        _redis_url(redis_container),
        key=f"task_execution:test:nested:{uuid4().hex}",
    )
    use_case = ReserveNestedWaitUseCase(gateway)

    first, second = await asyncio.gather(
        use_case.execute(
            parent_task_id="parent-a",
            child_task_id="child-a",
            origin_worker_id="worker-a",
            alive_worker_ids=["worker-a", "worker-b"],
        ),
        use_case.execute(
            parent_task_id="parent-b",
            child_task_id="child-b",
            origin_worker_id="worker-b",
            alive_worker_ids=["worker-a", "worker-b"],
        ),
    )

    assert sum(decision.accepted for decision in (first, second)) == 1
    assert len(await gateway.list()) == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_real_valkey_nested_wait_rebalance_evicts_newest_when_capacity_shrinks(redis_container):
    gateway = RedisNestedWaitReservationGateway(
        _redis_url(redis_container),
        key=f"task_execution:test:nested-rebalance:{uuid4().hex}",
    )
    base = datetime.now(tz=UTC)
    older = NestedWaitReservation(
        parent_task_id="parent-old",
        child_task_id="child-old",
        origin_worker_id="worker-a",
        created_at=base,
    )
    newer = NestedWaitReservation(
        parent_task_id="parent-new",
        child_task_id="child-new",
        origin_worker_id="worker-b",
        created_at=base + timedelta(seconds=1),
    )

    assert await gateway.reserve(older, max_waiters=2)
    assert await gateway.reserve(newer, max_waiters=2)
    evicted = await gateway.rebalance(max_waiters=1)

    assert [item.parent_task_id for item in evicted] == ["parent-new"]
    assert [item.parent_task_id for item in await gateway.list()] == ["parent-old"]


def _maintenance_sql(engine, statement: str) -> str:
    with (
        engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection,
        connection.connection.driver_connection.cursor() as cursor,
    ):
        cursor.execute(statement)
        found = []
        while True:
            if cursor.description:
                found.extend(str(row[0]) for row in cursor.fetchall())
            if not cursor.nextset():
                return "\n".join(found)


def _reset_maintenance_gate(engine):
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE task_admission_control SET operation_id=NULL, frozen=false"
        )


async def _wait_for_postgres_lock(factory, event: str) -> None:
    async with asyncio.timeout(5):
        while True:
            async with factory() as session:
                waiting = await session.scalar(sa.text(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE "
                    "wait_event_type = 'Lock' AND LOWER(wait_event) = :event "
                    "AND datname = current_database())"
                ), {"event": event})
                if waiting:
                    return
            await asyncio.sleep(0.02)


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("manual_first", [False, True])
async def test_timeout_excludes_queue_time_and_preserves_first_stop_across_escalation(
    repository, execution_identity, manual_first,
):
    repo, factory = repository
    org_id, user_id, project_id = execution_identity
    task_id = uuid4().hex
    task = replace(
        _execution(task_id=task_id, org_id=org_id, user_id=user_id, project_id=project_id),
        queued_at=datetime.now(UTC) - timedelta(hours=4),
    )
    await repo.enqueue_with_dispatch(task, {})
    assert await repo.claim(task_id=task_id, worker_id="worker-1", max_duration_sec=60)
    async with factory.begin() as session:
        record = await session.get(TaskRecord, task_id)
        assert record.deadline_at == record.started_at + timedelta(seconds=60)
    timeout = TaskTerminationReason.TASK_TIMEOUT
    manual = TaskTerminationReason.USER_STOP
    early = await repo.request_stop(task_id=task_id, reason=timeout, hard=False)
    assert early.status == TaskExecutionStatus.STARTED
    assert early.termination_reason is None
    async with factory.begin() as session:
        record = await session.get(TaskRecord, task_id)
        record.deadline_at = datetime.now(UTC) - timedelta(seconds=1)
    # A restarted process sees the immutable deadline. No live settings read.
    repo = SQLTaskExecutionRepository(factory)
    first, second = (manual, timeout) if manual_first else (timeout, manual)
    requested = await repo.request_stop(task_id=task_id, reason=first, hard=False)
    assert requested.status == TaskExecutionStatus.CANCEL_REQUESTED
    duplicate = await repo.request_stop(task_id=task_id, reason=second, hard=False)
    assert duplicate.termination_reason == first
    assert duplicate.updated_at == requested.updated_at
    result = await repo.finalize_reconciled(
        task_id=task_id, termination_reason=TaskTerminationReason.WORKER_LOST,
        message="Worker lost", expected_worker_id="worker-1",
    )
    assert result.termination_reason == first
    assert result.status == (TaskExecutionStatus.CANCELLED if manual_first else TaskExecutionStatus.ERROR)
    if not manual_first:
        assert result.message == "Task terminated: TASK_TIMEOUT"


@pytest.mark.asyncio(loop_scope="session")
async def test_worker_drain_preserves_prepared_roots_nested_work_and_extension_installs(
    repository, execution_identity, test_db_engine,
):
    repo, factory = repository
    org_id, user_id, project_id = execution_identity
    operation = uuid4()
    parent = _execution(
        task_id=f"root-{uuid4().hex}", org_id=org_id, user_id=user_id, project_id=project_id,
    )
    blocked = replace(parent, task_id=f"blocked-{uuid4().hex}")
    child = replace(
        parent, task_id=f"child-{uuid4().hex}", source=TaskSource.NODE,
        nested_parent=NestedTaskParent(parent.task_id, "worker-1"),
    )
    try:
        await repo.create_pending(parent)
        assert _maintenance_sql(test_db_engine, pause_workers_sql(operation)) == "waiting"
        assert _maintenance_sql(test_db_engine, close_sql(uuid4())) == ""
        with pytest.raises(WorkerDrainInProgress):
            await repo.create_pending(blocked)
        with pytest.raises(WorkerDrainInProgress):
            await repo.enqueue_with_dispatch(blocked, {})
        await repo.enqueue_with_dispatch(parent, {})
        assert await repo.claim(task_id=parent.task_id, worker_id="worker-1")
        await repo.create_pending(child)
        await repo.enqueue_with_dispatch(child, {})
        assert await repo.claim(task_id=child.task_id, worker_id="worker-2")
        assert _maintenance_sql(test_db_engine, pause_workers_sql(operation)) == "waiting"
        # Cancelling a wait leaves both executions alone. Another operation can retry.
        assert _maintenance_sql(test_db_engine, resume_workers_sql(operation)) == "open"
        operation = uuid4()
        assert _maintenance_sql(test_db_engine, pause_workers_sql(operation)) == "waiting"
        assert _maintenance_sql(test_db_engine, resume_workers_sql(uuid4())) == ""
        assert await repo.finalize(
            task_id=child.task_id, worker_id="worker-2", status=TaskExecutionStatus.SUCCESS,
        )
        assert _maintenance_sql(test_db_engine, pause_workers_sql(operation)) == "waiting"
        assert await repo.finalize(
            task_id=parent.task_id, worker_id="worker-1", status=TaskExecutionStatus.SUCCESS,
        )
        async with factory.begin() as session:
            await session.execute(sa.text(
                "SELECT pg_advisory_xact_lock_shared(hashtext('dvt.worker.extension_install'))"
            ))
            assert _maintenance_sql(test_db_engine, pause_workers_sql(operation)) == "waiting"
        assert _maintenance_sql(test_db_engine, pause_workers_sql(operation)) == "frozen"
        with pytest.raises(WorkerDrainInProgress):
            await repo.enqueue_with_dispatch(child, {})
        assert _maintenance_sql(test_db_engine, resume_workers_sql(operation)) == "open"
        await repo.create_pending(blocked)
    finally:
        _maintenance_sql(test_db_engine, resume_workers_sql(operation))


@pytest.mark.asyncio(loop_scope="session")
async def test_worker_drain_preserves_stale_unadmitted_root_and_settles_orphan_child(
    repository, execution_identity, test_db_engine,
):
    repo, _ = repository
    org_id, user_id, project_id = execution_identity
    operation = uuid4()
    parent = _execution(
        task_id=f"parent-{uuid4().hex}", org_id=org_id, user_id=user_id, project_id=project_id,
    )
    root = replace(parent, task_id=f"unadmitted-{uuid4().hex}")
    child = replace(
        parent, task_id=f"child-{uuid4().hex}", source=TaskSource.NODE,
        nested_parent=NestedTaskParent(parent.task_id, "worker-1"),
    )
    try:
        await repo.enqueue_with_dispatch(parent, {})
        assert await repo.claim(task_id=parent.task_id, worker_id="worker-1")
        await repo.create_pending(root)
        await repo.create_pending(child)
        with test_db_engine.begin() as connection:
            connection.exec_driver_sql(
                "UPDATE tasks SET updated_at=CURRENT_TIMESTAMP - INTERVAL '5 minutes' "
                "WHERE task_id IN (%s, %s)", (root.task_id, child.task_id),
            )
        assert _maintenance_sql(test_db_engine, pause_workers_sql(operation)) == "waiting"
        assert (await repo.get(task_id=child.task_id)).status == TaskExecutionStatus.PENDING
        assert await repo.finalize(
            task_id=parent.task_id, worker_id="worker-1", status=TaskExecutionStatus.SUCCESS,
        )
        assert _maintenance_sql(test_db_engine, pause_workers_sql(operation)) == "frozen"
        assert (await repo.get(task_id=child.task_id)).status == TaskExecutionStatus.ERROR
        assert (await repo.get(task_id=root.task_id)).status == TaskExecutionStatus.PENDING
        assert _maintenance_sql(test_db_engine, resume_workers_sql(operation)) == "open"
        result = await repo.enqueue_with_dispatch(root, {})
        assert result.execution.status == TaskExecutionStatus.QUEUED
    finally:
        _maintenance_sql(test_db_engine, resume_workers_sql(operation))


@pytest.mark.asyncio(loop_scope="session")
async def test_maintenance_close_serializes_with_real_durable_enqueue(
    repository, execution_identity, test_db_engine,
):
    repo, factory = repository
    org_id, user_id, project_id = execution_identity
    operation = uuid4()
    admitted = _execution(
        task_id=f"accepted-{uuid4().hex}", org_id=org_id, user_id=user_id, project_id=project_id,
    )
    blocked = replace(admitted, task_id=f"blocked-{uuid4().hex}", source=TaskSource.SCHEDULER)
    try:
        async with factory.begin() as session:
            # Pause real enqueue inside its transaction after it acquires the gate share.
            await session.execute(sa.text("SELECT pg_advisory_xact_lock(hashtext(:project))"), {
                "project": project_id,
            })
            async with asyncio.TaskGroup() as tasks:
                submission = tasks.create_task(repo.enqueue_with_dispatch(admitted, {"valid": True}))
                await _wait_for_postgres_lock(factory, "advisory")
                closure = tasks.create_task(
                    asyncio.to_thread(_maintenance_sql, test_db_engine, close_sql(operation))
                )
                await _wait_for_postgres_lock(factory, "transactionid")
                assert not closure.done()
                assert not submission.done()
                await session.commit()
        assert closure.result() == str(operation)
        assert submission.result().execution.status == TaskExecutionStatus.QUEUED

        with pytest.raises(TaskAdmissionClosed):
            await SQLTaskExecutionRepository(factory).enqueue_with_dispatch(blocked, {})
        assert await repo.get(task_id=blocked.task_id) is None
        items = await repo.pending_dispatches(limit=100)
        assert admitted.task_id in {item.task_id for item in items}
    finally:
        _reset_maintenance_gate(test_db_engine)


@pytest.mark.asyncio(loop_scope="session")
async def test_maintenance_drains_persisted_children_and_worker_loss(
    repository, execution_identity, test_db_engine,
):
    repo, factory = repository
    org_id, user_id, project_id = execution_identity
    operation = uuid4()
    parent = _execution(
        task_id=f"parent-{uuid4().hex}", org_id=org_id, user_id=user_id, project_id=project_id,
    )
    abandoned_root = replace(parent, task_id=f"unadmitted-{uuid4().hex}", source=TaskSource.MCP)
    child = replace(
        parent,
        task_id=f"child-{uuid4().hex}",
        source=TaskSource.NODE,
        nested_parent=NestedTaskParent(parent.task_id, "worker-1"),
    )
    try:
        # The already queued parent is safe to claim even after close.
        await repo.enqueue_with_dispatch(parent, {"valid": True})
        await repo.create_pending(abandoned_root)
        assert _maintenance_sql(test_db_engine, close_sql(operation)) == str(operation)
        assert (await repo.get(task_id=abandoned_root.task_id)).status == TaskExecutionStatus.CANCELLED
        for source in (TaskSource.API, TaskSource.UI, TaskSource.MCP, TaskSource.SCHEDULER):
            execution = replace(parent, task_id=f"blocked-{uuid4().hex}", source=source)
            with pytest.raises(TaskAdmissionClosed):
                await repo.create_pending(execution)
            with pytest.raises(TaskAdmissionClosed):
                await repo.enqueue_with_dispatch(execution, {})
        with pytest.raises(TaskAdmissionClosed):
            await repo.enqueue_with_dispatch(replace(child, nested_parent=None), {})
        assert await repo.claim(task_id=parent.task_id, worker_id="worker-1")
        await repo.create_pending(child)
        assert await repo.finalize(
            task_id=parent.task_id, worker_id="worker-1", status=TaskExecutionStatus.SUCCESS,
        )
        assert _maintenance_sql(test_db_engine, drain_sql(operation)) != "frozen"
        assert (await repo.enqueue_with_dispatch(child, {})).execution.status == TaskExecutionStatus.QUEUED
        assert await repo.claim(task_id=child.task_id, worker_id="worker-2")

        orphan = replace(
            child, task_id=f"orphan-{uuid4().hex}",
            nested_parent=NestedTaskParent(child.task_id, "worker-2"),
        )
        await repo.create_pending(orphan)
        await repo.finalize_reconciled(
            task_id=child.task_id, termination_reason=TaskTerminationReason.WORKER_LOST,
        )
        assert not await repo.claim(task_id=child.task_id, worker_id="another-worker")
        assert _maintenance_sql(test_db_engine, drain_sql(operation)) == "frozen"
        assert _maintenance_sql(test_db_engine, reopen_sql(operation)) == ""
        with Session(test_db_engine) as session:
            assert session.get(TaskRecord, child.task_id).maintenance_worker_lost is True
        expired = await repo.get(task_id=orphan.task_id)
        assert expired.status == TaskExecutionStatus.ERROR
        assert expired.termination_reason == TaskTerminationReason.WORKER_LOST

        fresh = SQLTaskExecutionRepository(factory)
        with pytest.raises(TaskAdmissionClosed):
            await fresh.enqueue_with_dispatch(child, {})
    finally:
        _reset_maintenance_gate(test_db_engine)


@pytest.mark.asyncio(loop_scope="session")
async def test_maintenance_fails_unadmitted_child_of_finished_parent_after_grace(
    repository, execution_identity, test_db_engine,
):
    repo, _factory = repository
    org_id, user_id, project_id = execution_identity
    operation = uuid4()
    parent = _execution(
        task_id=f"parent-{uuid4().hex}", org_id=org_id, user_id=user_id, project_id=project_id,
    )
    child = replace(
        parent,
        task_id=f"child-{uuid4().hex}",
        source=TaskSource.NODE,
        nested_parent=NestedTaskParent(parent.task_id, "worker-1"),
    )
    try:
        await repo.enqueue_with_dispatch(parent, {"valid": True})
        assert await repo.claim(task_id=parent.task_id, worker_id="worker-1")
        await repo.create_pending(child)
        # The parent was stopped while the child's enqueue command never reached admission.
        assert await repo.finalize(
            task_id=parent.task_id,
            worker_id="worker-1",
            status=TaskExecutionStatus.CANCELLED,
            termination_reason=TaskTerminationReason.USER_STOP,
        )
        assert _maintenance_sql(test_db_engine, close_sql(operation)) == str(operation)

        # A freshly prepared child may still be admitted, so maintenance keeps waiting.
        assert _maintenance_sql(test_db_engine, drain_sql(operation)) != "frozen"
        assert (await repo.get(task_id=child.task_id)).status == TaskExecutionStatus.PENDING
        # The operator of a timed-out drain is told which task it waits for.
        blocking = _maintenance_sql(test_db_engine, blocking_tasks_sql()).splitlines()
        child_line = next(line for line in blocking if line.startswith(child.task_id))
        assert "PENDING" in child_line
        assert f"project={project_id}" in child_line
        assert not any(line.startswith(parent.task_id) for line in blocking)

        with test_db_engine.begin() as connection:
            connection.exec_driver_sql(
                "UPDATE tasks SET updated_at = CURRENT_TIMESTAMP - INTERVAL '5 minutes' "
                "WHERE task_id = %s",
                (child.task_id,),
            )
        # The same holds for a child whose parent row is gone (its project was deleted).
        orphan = replace(child, task_id=f"orphan-{uuid4().hex}")
        with test_db_engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO tasks (task_id, user_id, organization_id, project_id, mode, "
                "force_exec, source, status, queued_at, updated_at, prepared_by_parent_id, "
                "maintenance_worker_lost) "
                "SELECT %s, user_id, organization_id, project_id, mode, force_exec, source, "
                "'PENDING', queued_at, CURRENT_TIMESTAMP - INTERVAL '5 minutes', %s, false "
                "FROM tasks WHERE task_id = %s",
                (orphan.task_id, f"deleted-{uuid4().hex}", child.task_id),
            )
        assert _maintenance_sql(test_db_engine, drain_sql(operation)) == "frozen"
        for task_id in (child.task_id, orphan.task_id):
            expired = await repo.get(task_id=task_id)
            assert expired.status == TaskExecutionStatus.ERROR
            assert expired.termination_reason is None
    finally:
        _reset_maintenance_gate(test_db_engine)


def test_admission_migration_cycle_keeps_closed_gate_and_previous_layout(test_db_engine):
    migration = import_module("migrations.versions.0070_add_task_admission_control")
    operation = uuid4()
    fixture_schema = f"migration_{uuid4().hex}"
    # A transaction-scoped schema containing the prior layout. No application
    # migration is executed against a non-fixture database.
    with test_db_engine.connect() as connection, connection.begin():
        connection.exec_driver_sql(f'CREATE SCHEMA "{fixture_schema}"')
        connection.exec_driver_sql(f'SET LOCAL search_path TO "{fixture_schema}"')
        connection.exec_driver_sql("CREATE TABLE tasks (task_id text PRIMARY KEY, status text)")
        connection.exec_driver_sql("INSERT INTO tasks VALUES ('historical', 'SUCCESS')")
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            connection.execute(
                sa.text("UPDATE task_admission_control SET operation_id=:operation, frozen=true"),
                {"operation": operation},
            )
            migration.downgrade()
            # Original binary uses its existing columns and can still read/write old data.
            assert connection.exec_driver_sql(
                "SELECT status FROM tasks WHERE task_id = 'historical'"
            ).scalar_one() == "SUCCESS"
            connection.exec_driver_sql(
                "INSERT INTO tasks (task_id, status) VALUES ('legacy', 'QUEUED')"
            )
            migration.upgrade()
        assert connection.exec_driver_sql(
            "SELECT operation_id, frozen FROM task_admission_control"
        ).one() == (operation, True)
        assert connection.exec_driver_sql(
            "SELECT maintenance_worker_lost, prepared_by_parent_id FROM tasks"
        ).all() == [(False, None), (False, None)]
        connection.exec_driver_sql(f'DROP SCHEMA "{fixture_schema}" CASCADE')


@pytest.mark.asyncio(loop_scope="session")
async def test_unadmitted_children_lists_only_old_prepared_children_without_a_dispatch(
    repository, execution_identity, test_db_engine,
):
    repo, _factory = repository
    org_id, user_id, project_id = execution_identity
    parent = _execution(
        task_id=f"parent-{uuid4().hex}", org_id=org_id, user_id=user_id, project_id=project_id,
    )
    await repo.enqueue_with_dispatch(parent, {"valid": True})
    assert await repo.claim(task_id=parent.task_id, worker_id="worker-1")

    def _child(name: str) -> TaskExecution:
        return replace(
            parent,
            task_id=f"{name}-{uuid4().hex}",
            source=TaskSource.NODE,
            nested_parent=NestedTaskParent(parent.task_id, "worker-1"),
        )

    lost, fresh, admitted = _child("lost"), _child("fresh"), _child("admitted")
    for child in (lost, fresh, admitted):
        await repo.create_pending(child)
    # Its command arrived: the child is queued with a dispatch.
    await repo.enqueue_with_dispatch(admitted, {"valid": True})
    with test_db_engine.begin() as connection:
        connection.exec_driver_sql(
            "UPDATE tasks SET updated_at = CURRENT_TIMESTAMP - INTERVAL '10 minutes' "
            "WHERE task_id IN (%s, %s)",
            (lost.task_id, admitted.task_id),
        )

    older_than = datetime.now(tz=UTC) - timedelta(minutes=2)
    listed = {task.task_id for task in await repo.list_unadmitted_children(older_than=older_than)}

    assert lost.task_id in listed
    assert fresh.task_id not in listed
    assert admitted.task_id not in listed
    # The root parent itself is never a candidate.
    assert parent.task_id not in listed


@pytest.mark.asyncio(loop_scope="session")
async def test_lost_dispatch_of_a_task_queued_too_long_ago_is_failed_not_resent(
    repository, execution_identity, test_db_engine,
):
    repo, _factory = repository
    org_id, user_id, project_id = execution_identity
    now = datetime.now(tz=UTC)
    cutoff = now - timedelta(minutes=30)
    oldest_runnable = now - timedelta(hours=6)
    published_at = now - timedelta(hours=1)
    queued_at = {"stale": now - timedelta(days=3), "recent": now - timedelta(hours=2)}
    task_ids = {name: f"expire-{name}-{uuid4().hex}" for name in queued_at}
    with Session(test_db_engine) as session:
        for name, when in queued_at.items():
            session.add(
                TaskRecord(
                    task_id=task_ids[name],
                    mode=PipelineExecutionMode.FULL,
                    status=TaskExecutionStatus.QUEUED,
                    source=TaskSource.API,
                    user_id=user_id,
                    organization_id=org_id,
                    project_id=project_id,
                    queued_at=when,
                )
            )
        session.flush()
        for name in queued_at:
            session.add(
                TaskDispatchOutboxRecord(
                    task_id=task_ids[name],
                    payload={"task_id": task_ids[name]},
                    status="PUBLISHED",
                    published_at=published_at,
                )
            )
        session.commit()

    expired = await repo.expire_dispatches_published_before(
        cutoff=cutoff, queued_before=oldest_runnable, message="too old", limit=100,
    )
    rearmed = await repo.rearm_dispatches_published_before(
        cutoff=cutoff, queued_since=oldest_runnable, limit=100,
    )

    assert task_ids["stale"] in {task.task_id for task in expired}
    assert task_ids["recent"] not in {task.task_id for task in expired}
    assert rearmed >= 1
    stale = await repo.get(task_id=task_ids["stale"])
    assert (stale.status, stale.message) == (TaskExecutionStatus.ERROR, "too old")
    # A worker that still holds the old message can no longer claim the failed task.
    assert await repo.claim(task_id=task_ids["stale"], worker_id="worker-1") is False
    assert (await repo.get(task_id=task_ids["recent"])).status == TaskExecutionStatus.QUEUED
    pending_ids = {item.task_id for item in await repo.pending_dispatches(limit=1000)}
    assert task_ids["recent"] in pending_ids
    assert task_ids["stale"] not in pending_ids


async def _running_execution(repo, execution_identity, *, prefix: str, worker_id: str) -> str:
    org_id, user_id, project_id = execution_identity
    task_id = f"{prefix}-{uuid4().hex}"
    await repo.enqueue_with_dispatch(
        _execution(task_id=task_id, org_id=org_id, user_id=user_id, project_id=project_id),
        {"task_id": task_id},
    )
    assert await repo.claim(task_id=task_id, worker_id=worker_id)
    assert await repo.mark_running(task_id=task_id, worker_id=worker_id)
    return task_id


def _task_row(test_db_engine, task_id: str) -> TaskRecord:
    with Session(test_db_engine) as session:
        return session.exec(
            sa.select(TaskRecord).where(TaskRecord.task_id == task_id)
        ).scalar_one()


_KERNEL_DETAIL = TerminationDetail(
    mechanism=TerminationMechanism.KERNEL,
    scope=TerminationScope.CONTAINER,
    memory_bytes=2_000_000_000,
    memory_limit_bytes=4_294_967_296,
)


@pytest.mark.asyncio(loop_scope="session")
async def test_finalize_stores_memory_peak_only_with_the_terminal_write(
    repository, execution_identity, test_db_engine,
):
    repo, _factory = repository
    task_id = await _running_execution(
        repo, execution_identity, prefix="peak", worker_id="worker-a",
    )
    peak = 5 * 1024**3  # Beyond 32-bit range on purpose.

    assert await repo.finalize(
        task_id=task_id,
        worker_id="worker-a",
        status=TaskExecutionStatus.SUCCESS,
        memory_peak_bytes=peak,
    )
    # A refused second write leaves the stored peak alone.
    assert not await repo.finalize(
        task_id=task_id,
        worker_id="worker-a",
        status=TaskExecutionStatus.ERROR,
        memory_peak_bytes=1,
    )

    row = _task_row(test_db_engine, task_id)
    assert (row.status, row.memory_peak_bytes) == (TaskExecutionStatus.SUCCESS, peak)
    assert row.termination_detail is None
    # SQL NULL, not the JSON literal null, so that ``IS NULL`` finds rows without a detail.
    with test_db_engine.connect() as connection:
        detail_is_sql_null = connection.execute(
            sa.text("SELECT termination_detail IS NULL FROM tasks WHERE task_id = :task_id"),
            {"task_id": task_id},
        ).scalar_one()
    assert detail_is_sql_null is True
    assert (await repo.get(task_id=task_id)).memory_peak_bytes == peak


@pytest.mark.asyncio(loop_scope="session")
async def test_reconciled_oom_guard_finalizes_running_row_with_detail_and_peak(
    repository, execution_identity, test_db_engine,
):
    repo, _factory = repository
    task_id = await _running_execution(
        repo, execution_identity, prefix="kernel-oom", worker_id="worker-a",
    )

    finalized = await FinalizeReconciledExecutionUseCase(repo).execute(
        task_id=task_id,
        termination_reason=TaskTerminationReason.OOM_GUARD,
        message="killed by the kernel",
        termination_detail=_KERNEL_DETAIL,
        memory_peak_bytes=3_000_000_000,
        expected_worker_id="worker-a",
    )

    assert finalized is not None
    assert finalized.status == TaskExecutionStatus.ERROR
    assert finalized.termination_reason == TaskTerminationReason.OOM_GUARD
    assert finalized.termination_detail == _KERNEL_DETAIL
    assert finalized.memory_peak_bytes == 3_000_000_000
    row = _task_row(test_db_engine, task_id)
    assert row.termination_detail == {
        "mechanism": "kernel",
        "scope": "container",
        "memory_bytes": 2_000_000_000,
        "memory_limit_bytes": 4_294_967_296,
    }
    assert row.maintenance_worker_lost is False
    assert (await repo.get(task_id=task_id)).termination_detail == _KERNEL_DETAIL


@pytest.mark.asyncio(loop_scope="session")
async def test_reconciled_finalization_fence_refuses_another_workers_row(
    repository, execution_identity, test_db_engine,
):
    repo, _factory = repository
    task_id = await _running_execution(
        repo, execution_identity, prefix="fence", worker_id="worker-owner",
    )

    refused = await repo.finalize_reconciled(
        task_id=task_id,
        termination_reason=TaskTerminationReason.OOM_GUARD,
        termination_detail=_KERNEL_DETAIL,
        memory_peak_bytes=1,
        expected_worker_id="worker-other",
    )

    assert refused is None
    row = _task_row(test_db_engine, task_id)
    assert row.status == TaskExecutionStatus.RUNNING
    assert (row.termination_reason, row.termination_detail, row.memory_peak_bytes) == (
        None, None, None,
    )

    accepted = await repo.finalize_reconciled(
        task_id=task_id,
        termination_reason=TaskTerminationReason.WORKER_LOST,
        expected_worker_id="worker-owner",
    )
    assert accepted is not None
    assert accepted.termination_reason == TaskTerminationReason.WORKER_LOST


@pytest.mark.asyncio(loop_scope="session")
async def test_reconciled_worker_lost_without_new_arguments_is_unchanged(
    repository, execution_identity, test_db_engine,
):
    repo, _factory = repository
    task_id = await _running_execution(
        repo, execution_identity, prefix="lost", worker_id="worker-a",
    )

    finalized = await repo.finalize_reconciled(
        task_id=task_id,
        termination_reason=TaskTerminationReason.WORKER_LOST,
        message="Task worker heartbeat was lost",
    )

    assert finalized is not None
    assert finalized.status == TaskExecutionStatus.ERROR
    assert finalized.termination_reason == TaskTerminationReason.WORKER_LOST
    assert (finalized.termination_detail, finalized.memory_peak_bytes) == (None, None)
    row = _task_row(test_db_engine, task_id)
    assert row.message == "Task worker heartbeat was lost"
    assert (row.termination_detail, row.memory_peak_bytes) == (None, None)


@pytest.mark.asyncio(loop_scope="session")
async def test_reconciled_finalization_rejects_other_reasons_for_a_running_row(
    repository, execution_identity, test_db_engine,
):
    repo, _factory = repository
    task_id = await _running_execution(
        repo, execution_identity, prefix="not-lost", worker_id="worker-a",
    )

    assert await repo.finalize_reconciled(
        task_id=task_id,
        termination_reason=TaskTerminationReason.NESTED_WAIT_CAPACITY_LOST,
    ) is None
    assert _task_row(test_db_engine, task_id).status == TaskExecutionStatus.RUNNING


@pytest.mark.parametrize(
    ("stored", "hard", "requested", "expected_status", "expected_reason"),
    [
        (
            TaskTerminationReason.USER_STOP, False, TaskTerminationReason.WORKER_LOST,
            TaskExecutionStatus.CANCELLED, TaskTerminationReason.USER_STOP,
        ),
        (
            TaskTerminationReason.USER_STOP, True, TaskTerminationReason.WORKER_LOST,
            TaskExecutionStatus.CANCELLED, TaskTerminationReason.USER_HARD_STOP,
        ),
        (
            TaskTerminationReason.OOM_GUARD, True, TaskTerminationReason.WORKER_LOST,
            TaskExecutionStatus.ERROR, TaskTerminationReason.OOM_GUARD,
        ),
        (
            TaskTerminationReason.USER_STOP, False, TaskTerminationReason.OOM_GUARD,
            TaskExecutionStatus.ERROR, TaskTerminationReason.OOM_GUARD,
        ),
    ],
)
@pytest.mark.asyncio(loop_scope="session")
async def test_reconciled_finalization_of_cancel_requested_row_keeps_precedence(
    repository,
    execution_identity,
    stored,
    hard,
    requested,
    expected_status,
    expected_reason,
):
    repo, _factory = repository
    task_id = await _running_execution(
        repo, execution_identity, prefix="cancel-requested", worker_id="worker-a",
    )
    stopping = await repo.request_stop(task_id=task_id, reason=stored, hard=hard)
    assert stopping is not None and stopping.status == TaskExecutionStatus.CANCEL_REQUESTED

    finalized = await repo.finalize_reconciled(
        task_id=task_id,
        termination_reason=requested,
        expected_worker_id="worker-a",
    )

    assert finalized is not None
    assert (finalized.status, finalized.termination_reason) == (
        expected_status, expected_reason,
    )


def test_termination_detail_migration_cycle_keeps_previous_layout(test_db_engine):
    migration = import_module(
        "migrations.versions.0072_add_task_termination_detail_and_memory_peak"
    )
    fixture_schema = f"migration_{uuid4().hex}"
    new_columns_sql = (
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'tasks' "
        "AND column_name IN ('termination_detail', 'memory_peak_bytes') ORDER BY column_name"
    )
    # A transaction-scoped schema containing the prior layout. No application
    # migration is executed against a non-fixture database.
    with test_db_engine.connect() as connection, connection.begin():
        connection.exec_driver_sql(f'CREATE SCHEMA "{fixture_schema}"')
        connection.exec_driver_sql(f'SET LOCAL search_path TO "{fixture_schema}"')
        connection.exec_driver_sql("CREATE TABLE tasks (task_id text PRIMARY KEY, status text)")
        connection.exec_driver_sql("INSERT INTO tasks VALUES ('historical', 'SUCCESS')")
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()  # A re-run must not fail on the existing columns.
            assert connection.exec_driver_sql(new_columns_sql).all() == [
                ("memory_peak_bytes", "bigint"),
                ("termination_detail", "json"),
            ]
            connection.exec_driver_sql(
                "UPDATE tasks SET memory_peak_bytes = 6442450944, "
                "termination_detail = '{\"mechanism\": \"kernel\"}'"
            )
            migration.downgrade()
            migration.downgrade()
            assert connection.exec_driver_sql(new_columns_sql).all() == []
            # The previous binary still reads its existing columns.
            assert connection.exec_driver_sql(
                "SELECT status FROM tasks WHERE task_id = 'historical'"
            ).scalar_one() == "SUCCESS"
            migration.upgrade()
        assert connection.exec_driver_sql(
            "SELECT termination_detail::text, memory_peak_bytes FROM tasks"
        ).all() == [(None, None)]
        connection.exec_driver_sql(f'DROP SCHEMA "{fixture_schema}" CASCADE')


@pytest.mark.asyncio(loop_scope="session")
async def test_reconciled_detail_is_dropped_when_a_stronger_reason_wins(
    repository, execution_identity, test_db_engine,
):
    repo, _factory = repository
    task_id = await _running_execution(
        repo, execution_identity, prefix="stronger", worker_id="worker-a",
    )
    assert await repo.request_stop(
        task_id=task_id, reason=TaskTerminationReason.USER_STOP, hard=False,
    ) is not None

    finalized = await repo.finalize_reconciled(
        task_id=task_id,
        termination_reason=TaskTerminationReason.WORKER_LOST,
        termination_detail=_KERNEL_DETAIL,
        memory_peak_bytes=7,
    )

    assert finalized is not None
    assert finalized.termination_reason == TaskTerminationReason.USER_STOP
    assert finalized.termination_detail is None
    assert finalized.memory_peak_bytes == 7

