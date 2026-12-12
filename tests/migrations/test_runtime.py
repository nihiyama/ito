import shutil
from pathlib import Path

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import exc as sa_exc

from core.crud.database import one
from core.infra.config import RelayError
from migrations.runtime import configuration
from tests.migrations import INBOX_REVISION
from tests.support.database import run_db


def test_alembic_can_rebuild_schema_and_matches_models():
    async def scenario(db):
        with pytest.raises(RelayError, match="未適用"):
            await db.check_migrations()
        for _ in range(2):
            await db.migrate()
            await db.check_migrations()
        async with db.session() as conn:

            def verify(c):
                config = configuration(c, db.schema)
                assert len(ScriptDirectory.from_config(config).get_heads()) == 1
                command.check(config)
                command.downgrade(config, "base")

            await conn.run_sync(verify)
            assert not (await one(conn, "SELECT to_regclass('cases') AS name"))["name"]
            assert not (await one(conn, "SELECT to_regclass('schema_migrations') AS name"))["name"]
        await db.migrate()
        await db.check_migrations()
        async with db.session() as conn:
            await conn.exec_driver_sql("UPDATE alembic_version SET version_num='future'")
        with pytest.raises(RelayError, match="版"):
            await db.check_migrations()

    run_db(scenario, revision=None)


def test_autogenerate_detects_a_missing_column_and_rebuilds_it(tmp_path):
    async def scenario(db):
        async with db.session() as conn:
            # Simulate adding a column to the model. Keep generated files outside src/.
            await conn.exec_driver_sql("ALTER TABLE channel_sync DROP COLUMN issue")

            def generate(connection):
                config = configuration(connection, db.schema)
                destination = tmp_path / "migrations"
                shutil.copytree(
                    Path(config.get_main_option("script_location")),
                    destination,
                    ignore=shutil.ignore_patterns("__pycache__"),
                )
                config.set_main_option("script_location", str(destination))
                change = command.revision(config, message="restore issue", autogenerate=True)
                source = Path(change.path).read_text()
                assert "op.add_column(" in source and "issue" in source
                assert "op.drop_table(" not in source
                command.upgrade(config, "head")
                command.check(config)

            await conn.run_sync(generate)
            await conn.exec_driver_sql("SELECT issue FROM channel_sync")

    run_db(scenario)


def test_failed_migration_rolls_back_ddl_and_alembic_version():
    async def scenario(db):
        async with db.session() as conn:
            # The worker upgrade creates evaluations before worker_contexts.
            await conn.exec_driver_sql("CREATE TABLE worker_contexts (id integer)")
        with pytest.raises(sa_exc.ProgrammingError):
            await db.migrate()
        async with db.session() as conn:
            assert not (await one(conn, "SELECT to_regclass('evaluations') AS name"))["name"]
            row = await one(conn, "SELECT version_num FROM alembic_version")
            assert row["version_num"] == INBOX_REVISION

    run_db(scenario, revision=INBOX_REVISION)


def test_migration_requires_stopped_runner():
    async def scenario(db):
        async with db.runner_lock():
            with pytest.raises(RelayError):
                await db.migrate()

    run_db(scenario)
