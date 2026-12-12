import asyncio

import pytest
from pydantic import ValidationError
from relay_fakes import ITO, REVIEW, REVIEWER, setup
from relay_support import run_db

from bot.__main__ import execute, main, parser
from core.infra.config import RelayError, RelaySettings


def test_missing_ids_are_needed_for_running_but_not_id_lookup(tmp_path):
    settings = RelaySettings(
        _env_file=None,
        ito_database_url="postgresql://ito_app@postgres/ito",
        mattermost_url="http://mattermost:8065",
        mattermost_bot_token_file=tmp_path / "token",
    )
    with pytest.raises(RelayError, match="ITO_REVIEWER"):
        settings.require_review_settings()
    with pytest.raises(RelayError, match="トークン"):
        settings.read_token()


def test_bad_origin_and_ids_hide_input(tmp_path):
    with pytest.raises(ValidationError) as exc:
        RelaySettings(
            _env_file=None,
            ito_database_url="postgresql://ito_app@postgres/ito",
            mattermost_url="http://fake-secret@mattermost/",
            mattermost_bot_token_file=tmp_path / "token",
            ito_reviewer_user_id="fake-secret",
        )
    assert "fake-secret" not in str(exc.value)


def test_startup_rejects_wrong_reviewer_and_bot_roles():
    async def scenario(db):
        service, api, _ = await setup(db)
        service.reviewer_id = ITO
        with pytest.raises(RelayError, match="担当者"):
            await service.validate()
        service.reviewer_id = REVIEWER
        api.users[ITO]["roles"] = "system_admin"
        with pytest.raises(RelayError, match="非管理者"):
            await service.validate()
        api.users[ITO]["roles"] = "system_user"
        api.channel_data[REVIEW]["type"] = "D"
        with pytest.raises(RelayError, match="通常チャンネル"):
            await service.validate()

    run_db(scenario)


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


def test_env_token_and_single_channel_pair(monkeypatch, tmp_path):
    monkeypatch.setenv("ITO_DATABASE_URL", "postgresql://ito_app@db/ito")
    monkeypatch.setenv("MATTERMOST_BOT_TOKEN", "t" * 26)
    monkeypatch.delenv("MATTERMOST_BOT_TOKEN_FILE", raising=False)
    monkeypatch.setenv("MATTERMOST_BOT_USERNAME", "another-ito")
    monkeypatch.setenv("ITO_REVIEW_CHANNEL_ID", "a" * 26)
    monkeypatch.setenv("ITO_REVIEWER_CHANNEL_ID", REVIEW)
    monkeypatch.setenv("ITO_REVIEWER_USER_ID", REVIEWER)
    config = RelaySettings(_env_file=None)
    config.require_review_settings()
    assert config.read_token() == "t" * 26
    assert config.mattermost_bot_username == "another-ito"
    assert "t" * 26 not in repr(config)
    monkeypatch.setenv("MATTERMOST_BOT_TOKEN_FILE", str(tmp_path / "token"))
    with pytest.raises(RelayError, match="片方"):
        RelaySettings(_env_file=None).read_token()
    monkeypatch.setenv("ITO_REVIEW_CHANNEL_ID", REVIEW)
    with pytest.raises(RelayError, match="分けて"):
        RelaySettings(_env_file=None).require_review_settings()
    monkeypatch.setenv("ITO_REVIEW_CHANNEL_ID", REVIEW + "," + "b" * 26)
    with pytest.raises(ValidationError):
        RelaySettings(_env_file=None)


def test_wrong_bot_account_is_rejected():
    async def scenario(db):
        service, _, _ = await setup(db)
        service.bot_username = "not-ito"
        with pytest.raises(RelayError, match="MATTERMOST_BOT_USERNAME"):
            await service.validate()

    run_db(scenario)
