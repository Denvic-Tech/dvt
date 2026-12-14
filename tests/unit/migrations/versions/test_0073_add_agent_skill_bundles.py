import importlib
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

migration = importlib.import_module("migrations.versions.0073_add_agent_skill_bundles")

TABLE = "agent_skill_bundles"


def _run(engine, operation) -> None:
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            operation()


def _has_table(engine) -> bool:
    return sa.inspect(engine).has_table(TABLE)


def test_upgrade_is_idempotent_keeps_rows_and_downgrade_restores_previous_state() -> None:
    engine = sa.create_engine("sqlite://")

    _run(engine, migration.upgrade)
    columns = {column["name"]: column for column in sa.inspect(engine).get_columns(TABLE)}
    assert set(columns) == {
        "source", "archive", "sha256", "file_name", "received_at", "received_by_user_id",
    }
    assert sa.inspect(engine).get_pk_constraint(TABLE)["constrained_columns"] == ["source"]
    assert {name for name, column in columns.items() if column["nullable"]} == {
        "file_name", "received_by_user_id",
    }

    with engine.begin() as connection:
        connection.execute(
            sa.text(
                f"INSERT INTO {TABLE} (source, archive, sha256, received_at) "
                "VALUES ('imported', :archive, :sha, :at)"
            ),
            {"archive": b"zip", "sha": "0" * 64, "at": datetime.now(UTC)},
        )
    _run(engine, migration.upgrade)
    with engine.connect() as connection:
        assert connection.execute(sa.text(f"SELECT count(*) FROM {TABLE}")).scalar() == 1

    _run(engine, migration.downgrade)
    assert not _has_table(engine)
    _run(engine, migration.downgrade)

    _run(engine, migration.upgrade)
    assert _has_table(engine)
