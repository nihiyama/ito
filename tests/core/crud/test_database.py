import pytest
from sqlalchemy import exc as sa_exc

from core.crud.database import one
from tests.support.database import run_db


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
