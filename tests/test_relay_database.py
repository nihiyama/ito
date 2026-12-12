import shutil
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from relay_support import run_db
from sqlalchemy import exc as sa_exc

from core.crud.channels import bind_route
from core.crud.database import all_rows, one
from core.infra.config import RelayError
from core.services.purge import purge_case
from migrations.legacy import LEGACY
from migrations.runtime import configuration

INBOX_REVISION = "28496560e29c"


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


def test_worker_migration_preserves_existing_relay_case_and_pending_delivery():
    async def scenario(db):
        case_id, delivery_id = uuid4(), uuid4()
        async with db.session() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO channel_sync(channel_id,cursor_ms,accept_after_ms) "
                "VALUES('source',1,1)"
            )
            await conn.exec_driver_sql(
                "INSERT INTO cases(id,requester_id,reviewer_id,source_channel,source_root,"
                "reviewer_channel) VALUES(%s,'u','r','source','root','review')",
                (case_id,),
            )
            await conn.exec_driver_sql(
                "INSERT INTO outbox(id,case_id,kind,channel_id,body) "
                "VALUES(%s,%s,'answer','source','SYNTHETIC_PENDING')",
                (delivery_id, case_id),
            )
        with pytest.raises(RelayError, match="版"):
            await db.check_migrations()
        await db.migrate()
        await db.migrate()
        async with db.session() as conn:
            case = await one(conn, "SELECT * FROM cases WHERE id=%s", (case_id,))
            assert case["response_mode"] == "relay" and case["model_profile"] == "disabled"
            item = await one(conn, "SELECT * FROM outbox WHERE id=%s", (delivery_id,))
            assert item["body"] == "" and item["status"] == "canceled"
            assert item["reason"] == "reply_migration"
            assert item["worker_run_id"] is None

    run_db(scenario, revision=INBOX_REVISION)


def test_transaction_rolls_back():
    async def scenario(db):
        with pytest.raises(sa_exc.DataError):
            async with db.session() as conn:
                await conn.exec_driver_sql(
                    "INSERT INTO channel_sync VALUES('rollback',true,true,1,1,0,'')"
                )
                await conn.exec_driver_sql("SELECT 1/0")
        async with db.session() as conn:
            assert not await one(conn, "SELECT * FROM channel_sync WHERE channel_id='rollback'")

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


def test_single_runner_and_server_binding():
    async def scenario(db):
        async with db.runner_lock():
            with pytest.raises(RelayError, match="稼働"):
                async with db.runner_lock():
                    pytest.fail("second runner must not start")
        async with db.runner_lock():
            pass
        async with db.session() as conn:
            for _ in range(2):
                await bind_route(
                    conn, "http://mattermost:8065", "reviewer", "review", "bot", "human"
                )
            with pytest.raises(RelayError, match="設定"):
                await bind_route(conn, "http://other", "reviewer", "review", "bot", "human")
            with pytest.raises(RelayError, match="設定"):
                await bind_route(
                    conn, "http://mattermost:8065", "reviewer", "other", "bot", "human"
                )

    run_db(scenario)


def test_purge_is_scoped_and_retains_channel_boundaries():
    async def scenario(db):
        a, b = uuid4(), uuid4()
        async with db.session() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO channel_sync VALUES('source',true,true,50,1,0,''),('review',"
                "true,true,60,1,0,'')"
            )
            for case_id, root in [(a, "a"), (b, "b")]:
                await conn.exec_driver_sql(
                    "INSERT INTO cases(id,requester_id,reviewer_id,source_channel,source_"
                    "root,reviewer_channel) VALUES(%s,'requester','reviewer','source',%s,"
                    "'review')",
                    (case_id, root),
                )
            await conn.exec_driver_sql(
                "INSERT INTO case_posts VALUES('pa',%s,'source','a','u','synthetic',1,1,f"
                "alse,'[]')",
                (a,),
            )
        with pytest.raises(RelayError):
            await purge_case(db, a, b)
        await purge_case(db, a, a)
        async with db.session() as conn:
            assert not await one(conn, "SELECT * FROM cases WHERE id=%s", (a,))
            assert await one(conn, "SELECT * FROM cases WHERE id=%s", (b,))
            assert not await all_rows(conn, "SELECT * FROM case_posts")
            assert (await one(conn, "SELECT * FROM channel_sync WHERE channel_id='source'"))[
                "context_after_ms"
            ] == 50

    run_db(scenario)
