import asyncio
import json

import pytest

from bot.__main__ import execute, main, parser
from core.crud.database import Database
from core.infra.config import RelayError, RelaySettings
from core.infra.model_config import ModelSettings
from tests.support.database import run_db


def test_migrate_does_not_read_bot_token_or_need_reviewer(monkeypatch):
    import bot.__main__ as entry

    calls = []

    class FakeDB:
        def __init__(self, _):
            pass

        async def migrate(self):
            calls.append("migrate")

        async def close(self):
            pass

    monkeypatch.setattr(entry, "Database", FakeDB)
    monkeypatch.setattr(
        entry, "RelaySettings", lambda: type("S", (), {"ito_database_url": "fake"})()
    )
    asyncio.run(execute(parser().parse_args(["migrate"])))
    assert calls == ["migrate"]


def test_cli_never_prints_provider_or_input_errors(monkeypatch, capsys):
    import bot.__main__ as entry

    async def bad(_):
        raise RuntimeError("fake-secret and synthetic private body")

    monkeypatch.setattr(entry, "execute", bad)
    monkeypatch.setattr("sys.argv", ["relay", "check"])
    assert main() == 1
    output = capsys.readouterr()
    assert "fake-secret" not in output.out + output.err
    assert "private body" not in output.out + output.err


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
