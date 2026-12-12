from uuid import uuid4

import pytest
from relay_support import run_db
from sqlalchemy import exc as sa_exc

from core.crud.database import one
from core.infra.config import RelayError


@pytest.mark.parametrize("delivery_status", ["ready", "sending", "unknown"])
def test_worker_migration_preserves_general_budget_and_requires_reconciliation(delivery_status):
    worker_revision = "1dd67d3fc36c"

    async def scenario(db):
        case_id, evaluation_id, delivery_id = uuid4(), uuid4(), uuid4()
        async with db.session() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO evaluations(id,profile,spent_nano) VALUES(%s,'mock',123)",
                (evaluation_id,),
            )
            await conn.exec_driver_sql(
                "INSERT INTO channel_sync(channel_id,cursor_ms,acce"
                "pt_after_ms) VALUES('source',1,1)"
            )
            await conn.exec_driver_sql(
                (
                    "INSERT INTO cases(id,requester_id,reviewer_id,sour"
                    "ce_channel,source_root,reviewer_channel,response_m"
                    "ode,model_profile,model_name,evaluation_id,model_c"
                    "alls,model_cost_nano) VALUES(%s,'q','r','source','"
                    "root','review','model','mock','gpt-6-luna',%s,3,12"
                    "3)"
                ),
                (case_id, evaluation_id),
            )
            await conn.exec_driver_sql(
                (
                    "INSERT INTO outbox(id,case_id,kind,channel_id,body"
                    ",status) VALUES(%s,%s,'answer','source','synthetic"
                    "',%s)"
                ),
                (delivery_id, case_id, delivery_status),
            )
        if delivery_status != "ready":
            with pytest.raises(sa_exc.ProgrammingError):
                await db.migrate()
            async with db.session() as conn:
                current = await one(conn, "SELECT version_num FROM alembic_version")
                assert current["version_num"] == worker_revision
                await conn.exec_driver_sql(
                    "UPDATE outbox SET status='sent' WHERE id=%s", (delivery_id,)
                )
        await db.migrate()
        await db.migrate()
        async with db.session() as conn:
            c = await one(conn, "SELECT * FROM cases")
            assert (
                c["model_calls"] == 3
                and c["model_cost_nano"] == 123
                and c["edit_calls"] == c["edit_cost_nano"] == 0
            )
            assert c["response_mode"] == "model" and c["evaluation_id"] == evaluation_id
            item = await one(conn, "SELECT * FROM outbox WHERE id=%s", (delivery_id,))
            assert item["status"] == ("canceled" if delivery_status == "ready" else "sent")

    run_db(scenario, revision=worker_revision)


def test_migration_requires_stopped_runner():
    async def scenario(db):
        async with db.runner_lock():
            with pytest.raises(RelayError):
                await db.migrate()

    run_db(scenario)
