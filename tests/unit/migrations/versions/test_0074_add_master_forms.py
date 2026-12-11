import importlib
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

migration = importlib.import_module("migrations.versions.0074_add_master_forms")

FORMS = "master_forms"
VERSIONS = "master_form_versions"
ROWS = "master_form_row_revisions"


def _run(connection, operation) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        operation()


def test_upgrade_retry_restores_missing_objects_and_keeps_existing_rows() -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        connection.exec_driver_sql("CREATE TABLE organizations (id VARCHAR PRIMARY KEY)")
        connection.exec_driver_sql("CREATE TABLE users (id VARCHAR PRIMARY KEY)")
        connection.exec_driver_sql("INSERT INTO organizations VALUES ('org')")
        connection.exec_driver_sql("INSERT INTO users VALUES ('user')")
        _run(connection, migration.upgrade)

        metadata = sa.MetaData()
        forms = sa.Table(FORMS, metadata, autoload_with=connection)
        versions = sa.Table(VERSIONS, metadata, autoload_with=connection)
        rows = sa.Table(ROWS, metadata, autoload_with=connection)
        now = datetime.now(UTC)
        connection.execute(
            forms.insert().values(
                id="form",
                organization_id="org",
                created_by_user_id="user",
                name="Catalog",
                created_at=now,
                updated_at=now,
            )
        )
        connection.execute(
            versions.insert().values(
                id="v1",
                form_id="form",
                version_number=1,
                status="ACTIVE",
                schema_snapshot={},
                created_by_user_id="user",
                created_at=now,
                updated_at=now,
            )
        )
        connection.execute(
            rows.insert().values(
                id="revision",
                form_id="form",
                row_id="row",
                valid_from_ver=1,
                sort_key=10,
                values_by_field_id={"sku": "ABC"},
                updated_at=now,
            )
        )

        connection.exec_driver_sql("DROP INDEX ix_master_forms_name")
        _run(connection, migration.upgrade)
        inspector = sa.inspect(connection)
        assert {item["name"] for item in inspector.get_indexes(FORMS)} == {
            "ix_master_forms_name",
            "ix_master_forms_organization_id",
        }
        assert {item["name"] for item in inspector.get_indexes(VERSIONS)} == {
            "ix_master_form_versions_form_id"
        }
        assert inspector.get_indexes(ROWS)[0]["column_names"] == [
            "form_id",
            "valid_to_ver",
            "valid_from_ver",
        ]
        assert inspector.get_unique_constraints(VERSIONS) == [
            {
                "name": "uq_master_form_versions_form_ver",
                "column_names": ["form_id", "version_number"],
            }
        ]
        assert inspector.get_unique_constraints(ROWS) == [
            {
                "name": "uq_master_form_row_rev_start",
                "column_names": ["form_id", "row_id", "valid_from_ver"],
            }
        ]
        assert connection.scalar(sa.select(forms.c.latest_version_number)) == 1
        assert connection.scalar(sa.select(versions.c.schema_snapshot)) == {}
        assert connection.execute(
            sa.select(rows.c.values_by_field_id, rows.c.row_rev, rows.c.is_deleted)
        ).one() == ({"sku": "ABC"}, 1, False)

        connection.execute(forms.delete())
        assert connection.scalar(sa.select(sa.func.count()).select_from(versions)) == 0
        assert connection.scalar(sa.select(sa.func.count()).select_from(rows)) == 0

        # Retry after one of the new tables was removed, then exercise the rollback cycle.
        connection.exec_driver_sql(f"DROP TABLE {ROWS}")
        _run(connection, migration.upgrade)
        assert sa.inspect(connection).has_table(ROWS)
        _run(connection, migration.downgrade)
        _run(connection, migration.downgrade)
        assert set(sa.inspect(connection).get_table_names()) == {"organizations", "users"}
        _run(connection, migration.upgrade)
        assert {FORMS, VERSIONS, ROWS} <= set(sa.inspect(connection).get_table_names())
    engine.dispose()
