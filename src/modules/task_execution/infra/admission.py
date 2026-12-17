from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from .db_models.admission import TaskAdmissionControlRecord


@dataclass(frozen=True, slots=True)
class AdmissionState:
    operation_id: str | None = None
    frozen: bool = False
    worker_operation_id: str | None = None
    worker_frozen: bool = False


async def task_admission_state(session: AsyncSession, *, lock: bool = False) -> AdmissionState:
    # Production uses PostgreSQL. SQLite is the in-process unit-test backend.
    if session.get_bind().dialect.name == "sqlite":
        return AdmissionState()
    admission = TaskAdmissionControlRecord
    query = sa.select(
        admission.operation_id, admission.frozen, admission.worker_operation_id, admission.worker_frozen
    ).where(admission.singleton == 1)
    if lock:
        # Shared across submissions; the maintenance executor takes the exclusive row lock.
        query = query.with_for_update(read=True)
    return AdmissionState(*(await session.execute(query)).one())
