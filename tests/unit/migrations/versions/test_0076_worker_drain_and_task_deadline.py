from importlib import import_module

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

migration = import_module("migrations.versions.0076_worker_drain_and_task_deadline")


def test_upgrade_preserves_existing_maintenance_and_leaves_running_tasks_unlimited():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        connection.exec_driver_sql("CREATE TABLE tasks (task_id VARCHAR PRIMARY KEY)")
        connection.exec_driver_sql("INSERT INTO tasks VALUES ('running')")
        connection.exec_driver_sql("CREATE TABLE task_admission_control (operation_id VARCHAR)")
        connection.exec_driver_sql("INSERT INTO task_admission_control VALUES ('update')")
        migration.upgrade()
        migration.upgrade()
        assert connection.exec_driver_sql("SELECT deadline_at FROM tasks").scalar_one() is None
        assert connection.exec_driver_sql(
            "SELECT operation_id, worker_operation_id, worker_frozen FROM task_admission_control"
        ).one() == ("update", None, False)
        migration.downgrade()
        assert connection.exec_driver_sql("SELECT * FROM tasks").one() == ("running",)
    engine.dispose()
