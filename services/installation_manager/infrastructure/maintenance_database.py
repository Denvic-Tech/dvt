"""PostgreSQL side of the Compose maintenance contract.

The admission adapter takes FOR SHARE on the same row when preparing and enqueuing.
All maintenance updates and drain checks take the exclusive lock first.
"""

from uuid import UUID

LOCK = """
DO $$ BEGIN
    PERFORM singleton FROM task_admission_control WHERE singleton = 1 FOR UPDATE;
END $$;
"""
TERMINAL = "('SUCCESS', 'ERROR', 'CANCELLED')"
NO_OUTBOX = """
NOT EXISTS (SELECT 1 FROM task_dispatch_outbox AS o WHERE o.task_id = tasks.task_id)
"""
PARENT = "SELECT 1 FROM tasks AS parent WHERE parent.task_id = tasks.prepared_by_parent_id"
PARENT_WORKER_LOST = f"""
EXISTS ({PARENT} AND parent.status = 'ERROR' AND parent.termination_reason = 'WORKER_LOST')
"""
# True for a finished parent and for a parent row that no longer exists (deleted project).
NO_ACTIVE_PARENT = f"NOT EXISTS ({PARENT} AND parent.status NOT IN {TERMINAL})"
# A prepared child normally gets admitted within moments, even after its parent has finished.
# One that is still not admitted this long after its last change has lost its enqueue command.
ORPHAN_CHILD_GRACE = "60 seconds"
BLOCKING_TASKS_LIMIT = 20


def close_sql(operation_id: UUID) -> str:
    operation = UUID(str(operation_id))
    return f"""
BEGIN;
{LOCK}
UPDATE task_admission_control
SET operation_id = '{operation}'
WHERE singleton = 1 AND operation_id IS NULL
  AND to_jsonb(task_admission_control)->>'worker_operation_id' IS NULL;
UPDATE tasks
SET status = 'CANCELLED', message = 'Task was not yet admitted before maintenance',
    finished_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
WHERE status = 'PENDING' AND prepared_by_parent_id IS NULL AND {NO_OUTBOX}
  AND EXISTS (
    SELECT 1 FROM task_admission_control
    WHERE singleton = 1 AND operation_id = '{operation}' AND NOT frozen
  );
SELECT COALESCE(operation_id::text, '') FROM task_admission_control WHERE singleton = 1;
COMMIT;
"""


def _orphan_children_sql(operation: UUID, *, workers: bool) -> str:
    key, frozen = ("worker_operation_id", "worker_frozen") if workers else ("operation_id", "frozen")
    return f"""
UPDATE tasks
SET status = 'ERROR',
    termination_reason = CASE WHEN {PARENT_WORKER_LOST} THEN 'WORKER_LOST' END,
    message = CASE WHEN {PARENT_WORKER_LOST}
        THEN 'Worker lost before admitting the child'
        ELSE 'Parent task ended before the child was admitted' END,
    finished_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP
WHERE status = 'PENDING' AND source = 'NODE' AND {NO_OUTBOX}
  AND (
    {PARENT_WORKER_LOST}
    OR (
      {NO_ACTIVE_PARENT}
      AND updated_at < CURRENT_TIMESTAMP - INTERVAL '{ORPHAN_CHILD_GRACE}'
    )
  )
  AND EXISTS (
    SELECT 1 FROM task_admission_control
    WHERE singleton = 1 AND {key} = '{operation}' AND NOT {frozen}
  );
"""


def drain_sql(operation_id: UUID) -> str:
    operation = UUID(str(operation_id))
    return f"""
BEGIN;
{LOCK}
{_orphan_children_sql(operation, workers=False)}
UPDATE task_admission_control SET frozen = true
WHERE singleton = 1 AND operation_id = '{operation}'
  AND NOT EXISTS (SELECT 1 FROM tasks WHERE status NOT IN {TERMINAL});
SELECT CASE WHEN frozen THEN 'frozen' ELSE (
    SELECT count(*) FROM tasks WHERE status NOT IN {TERMINAL}
)::text END FROM task_admission_control
WHERE singleton = 1 AND operation_id = '{operation}';
COMMIT;
"""


def blocking_tasks_sql() -> str:
    """One line per unfinished task, oldest first, for the operator of a timed-out drain."""
    return f"""
SELECT format(
    '%s  %s  source=%s  project=%s  worker=%s  queued %s min ago',
    task_id, status, source, project_id, COALESCE(assigned_worker_id, '-'),
    floor(extract(epoch FROM CURRENT_TIMESTAMP - queued_at) / 60)::int
)
FROM tasks WHERE status NOT IN {TERMINAL}
ORDER BY queued_at, task_id LIMIT {BLOCKING_TASKS_LIMIT};
"""


def reopen_sql(operation_id: UUID) -> str:
    operation = UUID(str(operation_id))
    return f"""
BEGIN;
{LOCK}
UPDATE task_admission_control SET operation_id = NULL
WHERE singleton = 1 AND operation_id = '{operation}' AND NOT frozen;
SELECT 'open' FROM task_admission_control
WHERE singleton = 1 AND operation_id IS NULL AND NOT frozen;
COMMIT;
"""


def frozen_sql(operation_id: UUID) -> str:
    operation = UUID(str(operation_id))
    return f"""
SELECT 'frozen' FROM task_admission_control
WHERE singleton = 1 AND operation_id = '{operation}' AND frozen
  AND NOT EXISTS (SELECT 1 FROM tasks WHERE status NOT IN {TERMINAL});
"""


def open_for_defer_sql(operation_id: UUID) -> str:
    operation = UUID(str(operation_id))
    return f"""
SELECT 'safe' FROM task_admission_control WHERE singleton = 1 AND NOT frozen
  AND (operation_id IS NULL OR operation_id = '{operation}');
"""


def confirm_return_to_source_sql(operation_id: UUID) -> str:
    operation = UUID(str(operation_id))
    return f"""
BEGIN;
{LOCK}
CREATE TABLE IF NOT EXISTS dvt_release_control.pre_migration_returns (
    operation_id uuid PRIMARY KEY
);
WITH opened AS (
    UPDATE task_admission_control SET operation_id = NULL, frozen = false
    WHERE singleton = 1 AND frozen AND operation_id = '{operation}'
      AND NOT EXISTS (SELECT 1 FROM tasks WHERE status NOT IN {TERMINAL})
    RETURNING singleton
)
INSERT INTO dvt_release_control.pre_migration_returns
SELECT '{operation}' FROM opened ON CONFLICT DO NOTHING;
COMMIT;
SELECT 'open' FROM task_admission_control
WHERE singleton = 1 AND operation_id IS NULL AND NOT frozen
  AND EXISTS (SELECT 1 FROM dvt_release_control.pre_migration_returns
              WHERE operation_id = '{operation}');
"""


DATABASE_PROFILE = """
SELECT CASE WHEN
    NOT EXISTS (SELECT 1 FROM pg_tablespace WHERE spcname NOT IN ('pg_default', 'pg_global'))
    AND NOT EXISTS (SELECT 1 FROM pg_prepared_xacts)
    AND NOT EXISTS (SELECT 1 FROM pg_subscription)
    AND current_database() NOT IN ('template0', 'template1')
    AND NOT EXISTS (
        SELECT 1 FROM pg_database
        WHERE datname NOT IN (current_database(), 'postgres', 'template0', 'template1')
    )
    THEN 'local' END
"""
NO_OTHER_CONNECTIONS = """
SELECT CASE WHEN NOT EXISTS (
    SELECT 1 FROM pg_stat_activity
    WHERE pid <> pg_backend_pid() AND backend_type = 'client backend'
) THEN 'exclusive' END
"""


def pause_workers_sql(operation_id: UUID) -> str:
    # Shared admission locks serialize preparation and durable enqueue with the freeze.
    # An old, unowned root without a dispatch is not runnable. Keep it intact so the
    # client can complete its submission after admission reopens.
    operation = UUID(str(operation_id))
    return f"""
BEGIN;
{LOCK}
UPDATE task_admission_control SET worker_operation_id = '{operation}'
WHERE singleton = 1 AND operation_id IS NULL AND NOT frozen AND worker_operation_id IS NULL;
{_orphan_children_sql(operation, workers=True)}
UPDATE task_admission_control SET worker_frozen = true
WHERE singleton = 1 AND worker_operation_id = '{operation}'
  AND NOT EXISTS (
    SELECT 1 FROM tasks WHERE status NOT IN {TERMINAL}
      AND NOT (
        status = 'PENDING' AND source <> 'NODE'
        AND assigned_worker_id IS NULL AND prepared_by_parent_id IS NULL AND {NO_OUTBOX}
        AND updated_at < CURRENT_TIMESTAMP - INTERVAL '{ORPHAN_CHILD_GRACE}'
      )
  )
  AND NOT EXISTS (SELECT 1 FROM extensions WHERE upper(deps_status::text) = 'INSTALLING')
  AND pg_try_advisory_xact_lock(hashtext('dvt.worker.extension_install'));
SELECT CASE WHEN worker_frozen THEN 'frozen' ELSE 'waiting' END
FROM task_admission_control WHERE singleton = 1 AND worker_operation_id = '{operation}';
COMMIT;
"""


def resume_workers_sql(operation_id: UUID) -> str:
    operation = UUID(str(operation_id))
    return f"""
BEGIN;
{LOCK}
UPDATE task_admission_control SET worker_operation_id = NULL, worker_frozen = false
WHERE singleton = 1 AND worker_operation_id = '{operation}';
SELECT 'open' FROM task_admission_control
WHERE singleton = 1 AND operation_id IS NULL AND worker_operation_id IS NULL
  AND NOT frozen AND NOT worker_frozen;
COMMIT;
"""
