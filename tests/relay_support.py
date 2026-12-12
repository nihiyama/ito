import asyncio
import os
from uuid import uuid4

import pytest
from sqlalchemy.schema import DropSchema

from core.crud.database import Database


def run_db(scenario, *, revision="head"):
    """Use only a test-specific DSN and a newly allocated schema."""

    async def run():
        dsn = os.environ.get("ITO_TEST_DATABASE_URL")
        if not dsn:
            pytest.skip("PostgreSQL テストには ITO_TEST_DATABASE_URL を設定してください。")
        schema = "ito_relay_test_" + uuid4().hex
        db = Database(dsn, schema)
        try:
            await db.open()
            if revision is not None:
                await db.migrate(revision)
            return await scenario(db)
        finally:
            try:
                async with db.session() as conn:
                    await conn.execute(DropSchema(schema, cascade=True, if_exists=True))
            finally:
                await db.close()

    return asyncio.run(run())
