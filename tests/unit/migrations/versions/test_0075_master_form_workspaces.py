from importlib import import_module
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

migration = import_module("migrations.versions.0075_master_form_workspaces")


def test_retry_and_rollback_leave_scratch_and_forms_intact():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        connection.exec_driver_sql("CREATE TABLE master_forms (id VARCHAR PRIMARY KEY)")
        connection.exec_driver_sql("CREATE TABLE users (id VARCHAR PRIMARY KEY)")
        connection.exec_driver_sql("INSERT INTO master_forms VALUES ('form')")
        connection.exec_driver_sql("INSERT INTO users VALUES ('user')")
        migration.upgrade()
        connection.exec_driver_sql("INSERT INTO master_form_workspaces (form_id,user_id,scratch) VALUES ('form','user','{}')")
        migration.upgrade()
        migration.downgrade()
        migration.upgrade()
        assert connection.exec_driver_sql("SELECT scratch FROM master_form_workspaces").scalar_one() == "{}"
        assert connection.exec_driver_sql("SELECT id FROM master_forms").scalar_one() == "form"
    engine.dispose()
