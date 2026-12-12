from core.crud.database import one
from core.infra.gateway import MockGateway
from core.infra.model_config import ModelSettings
from core.services.automation import Automation
from tests.support.database import run_db
from tests.support.mattermost import cases, drain, setup


def test_service_usage_survives_restart_without_a_manual_evaluation():
    async def scenario(db):
        service, api, dispatcher = await setup(db)

        def worker():
            settings = ModelSettings(_env_file=None, ito_model_profile="mock")
            return Automation(service, settings, MockGateway())

        first = worker()
        await first.validate()
        post = api.add("@ito 一般的な質問です")
        await service.ingest(post, live=True)
        await drain(service, dispatcher)
        await first.process_one()
        await drain(service, dispatcher)
        (saved,) = await cases(db)
        assert saved["state"] == "answered"
        second = worker()
        await second.validate()
        assert first.settings.ito_model_evaluation_id == second.settings.ito_model_evaluation_id
        async with db.session() as conn:
            record = await one(
                conn, "SELECT * FROM evaluations WHERE id=%s", (saved["evaluation_id"],)
            )
        assert record["limit_nano"] is None and record["spent_nano"] > 0
        assert saved["model_name"] == "mock"

    run_db(scenario)
