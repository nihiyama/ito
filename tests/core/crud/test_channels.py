import pytest

from core.crud.channels import bind_route
from core.infra.config import RelayError
from tests.support.database import run_db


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
