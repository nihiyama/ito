import pytest
from pydantic import ValidationError

from core.infra.config import RelayError, RelaySettings
from tests.support.mattermost import REVIEW, REVIEWER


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
