import asyncio

from core.crud.database import one
from tests.support.database import run_db
from tests.support.mattermost import cases, drain, setup


def test_replayed_reception_is_idempotent_and_other_threads_are_not_saved():
    async def scenario(db):
        service, api, dispatcher = await setup(db)
        post = api.add("@ito 架空依頼")
        await asyncio.gather(service.ingest(post, live=True), service.ingest(post, live=True))
        await asyncio.gather(service.process_one(), service.process_one())
        await drain(service, dispatcher)
        count = len(api.sent)
        await service.ingest(post)
        await service.ingest(api.add("案件外の雑談"), live=True)
        await drain(service, dispatcher)
        assert len(await cases(db)) == 1 and len(api.sent) == count
        async with db.session() as conn:
            assert not await one(conn, "SELECT * FROM case_posts WHERE message='案件外の雑談'")

    run_db(scenario)
