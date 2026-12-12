from uuid import uuid4

from core.infra.gateway import MockGateway
from core.infra.model_config import ModelSettings
from core.infra.source_config import SourceSettings
from core.services.automation import Automation
from tests.support.mattermost import drain, setup


async def source_setup(db, tmp_path):
    service, api, dispatcher = await setup(db)
    eid = uuid4()
    async with db.session() as conn:
        await conn.exec_driver_sql(
            (
                "INSERT INTO evaluations(id,profile,contract_version,limit_nano) "
                "VALUES(%s,'mock','source-review-v1',10000000000)"
            ),
            (eid,),
        )
    worker = Automation(
        service,
        ModelSettings(_env_file=None, ito_model_profile="mock", ito_model_evaluation_id=eid),
        MockGateway(),
        source_settings=SourceSettings(
            _env_file=None, ito_source_enabled=True, ito_source_storage_dir=tmp_path
        ),
    )
    await worker.validate()
    return service, api, dispatcher, worker


async def work(service, dispatcher, worker):
    for _ in range(10):
        await drain(service, dispatcher)
        if not await worker.process_one():
            await drain(service, dispatcher)
            return
    raise AssertionError("worker did not quiesce")
