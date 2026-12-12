import pytest
from sqlalchemy import exc as sa_exc

from tests.support.automation import tick
from tests.support.database import run_db
from tests.support.replies import draft, edit, reviewed_setup


def test_database_rejects_duplicate_active_drafts_and_versions():
    async def scenario(db):
        service, api, dispatcher, worker, root, case = await reviewed_setup(db)
        await edit(service, api, dispatcher, case)
        await tick(worker, service, dispatcher)
        d = await draft(db)
        with pytest.raises(sa_exc.IntegrityError):
            async with db.session() as conn:
                await conn.exec_driver_sql(
                    "INSERT INTO reply_drafts(case_id) VALUES(%s)", (case["id"],)
                )
        with pytest.raises(sa_exc.IntegrityError):
            async with db.session() as conn:
                await conn.exec_driver_sql(
                    "INSERT INTO reply_versions SELECT * FROM reply_versions WHERE draft_id=%s",
                    (d["id"],),
                )

    run_db(scenario)
