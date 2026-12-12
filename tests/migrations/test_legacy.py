import pytest
from alembic import command

from core.crud.database import one
from core.infra.config import RelayError
from migrations.legacy import LEGACY
from migrations.runtime import configuration
from tests.migrations import INBOX_REVISION
from tests.support.database import run_db


@pytest.mark.parametrize("corruption", [None, "checksum", "missing"])
def test_adopt_only_a_verified_prefix_of_legacy_history(corruption):
    async def scenario(db):
        async with db.session() as conn:
            # The schema already has the first two changes. Simulate its original ledger.
            await conn.exec_driver_sql("DROP TABLE alembic_version")
            await conn.exec_driver_sql(
                "CREATE TABLE schema_migrations (name text PRIMARY KEY,checksum text NOT NULL)"
            )
            for name, checksum, _ in LEGACY[:2]:
                await conn.exec_driver_sql(
                    "INSERT INTO schema_migrations VALUES (%s,%s)", (name, checksum)
                )
            await conn.exec_driver_sql(
                "INSERT INTO channel_sync(channel_id,cursor_ms,accept_after_ms) "
                "VALUES ('review',123,100)"
            )
            if corruption == "checksum":
                await conn.exec_driver_sql("UPDATE schema_migrations SET checksum='unexpected'")
            if corruption == "missing":
                await conn.exec_driver_sql(
                    "DELETE FROM schema_migrations WHERE name = '001_initial.sql'"
                )
        if corruption:
            with pytest.raises(RelayError, match="checksum"):
                await db.migrate()
            async with db.session() as conn:
                assert not (await one(conn, "SELECT to_regclass('alembic_version') AS name"))[
                    "name"
                ]
        else:
            await db.migrate()
            await db.migrate()
            await db.check_migrations()
            async with db.session() as conn:
                await conn.run_sync(lambda c: command.check(configuration(c, db.schema)))
        async with db.session() as conn:
            assert (await one(conn, "SELECT cursor_ms FROM channel_sync"))["cursor_ms"] == 123

    run_db(scenario, revision=INBOX_REVISION)
