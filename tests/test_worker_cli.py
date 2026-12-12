import json

import pytest
from relay_support import run_db

from bot.__main__ import execute, parser
from core.crud.database import Database
from core.infra.config import RelayError, RelaySettings
from core.infra.model_config import ModelSettings


def test_evaluation_cli_and_safe_model_check(monkeypatch, capsys, tmp_path):
    import bot.__main__ as entry

    async def scenario(db):
        monkeypatch.setattr(entry, "Database", lambda _: Database(db.dsn, db.schema))
        monkeypatch.setattr(
            entry,
            "RelaySettings",
            lambda: RelaySettings(
                _env_file=None,
                ito_database_url=db.dsn,
                mattermost_url="http://mattermost:8065",
                mattermost_bot_token_file=tmp_path / "absent-token",
            ),
        )
        await execute(parser().parse_args(["evaluations", "create", "--profile", "mock"]))
        data = json.loads(capsys.readouterr().out)
        evaluation_id = data["evaluation_id"]
        assert data["limit_nano"] == 5_000_000_000
        monkeypatch.setattr(
            entry,
            "ModelSettings",
            lambda: ModelSettings(
                _env_file=None,
                ito_model_profile="mock",
                ito_model_evaluation_id=evaluation_id,
                openai_api_key="NEVER_PRINT_OR_USE",
            ),
        )
        await execute(parser().parse_args(["model-check"]))
        status = json.loads(capsys.readouterr().out)
        assert status["configuration"] == "OK" and status["model_api_called"] is False
        await execute(parser().parse_args(["evaluations", "list"]))
        assert json.loads(capsys.readouterr().out)[0]["id"] == evaluation_id
        await execute(parser().parse_args(["runs"]))
        assert json.loads(capsys.readouterr().out) == []
        await execute(parser().parse_args(["evaluations", "close", evaluation_id]))
        assert "整理" in capsys.readouterr().out
        with pytest.raises(RelayError, match="作成済み"):
            await execute(parser().parse_args(["model-check"]))

    run_db(scenario)
