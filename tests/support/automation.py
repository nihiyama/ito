from uuid import uuid4

from core.infra.gateway import MockGateway
from core.infra.model_config import ModelSettings
from core.services.automation import Automation
from tests.support.mattermost import cases, drain, setup


async def model_setup(db, proposals=None, gateway=None):
    service, api, dispatcher = await setup(db)
    evaluation_id = uuid4()
    async with db.session() as conn:
        await conn.exec_driver_sql(
            "INSERT INTO evaluations(id,profile) VALUES(%s,'mock')", (evaluation_id,)
        )
    settings = ModelSettings(
        _env_file=None, ito_model_profile="mock", ito_model_evaluation_id=evaluation_id
    )
    worker = Automation(service, settings, gateway or MockGateway(proposals))
    await worker.validate()
    return service, api, dispatcher, worker


async def submit(service, api, dispatcher, text="@ito 一般的な質問です", root="", **kwargs):
    post = api.add(text, root=root, **kwargs)
    await service.ingest(post, live=True)
    await drain(service, dispatcher)
    return post


async def latest(db):
    return (await cases(db))[-1]


async def tick(worker, service, dispatcher):
    assert await worker.process_one()
    await drain(service, dispatcher)
