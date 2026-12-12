import re
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class RelayError(Exception):
    """Only fixed, safe messages cross CLI/log boundaries."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_ignore_empty=True, extra="ignore", hide_input_in_errors=True
    )


MattermostId = Annotated[str, Field(pattern=r"^(?:[a-z0-9]{26})?$")]


class RelaySettings(Settings):
    ito_database_url: str = Field(repr=False)
    mattermost_url: str = "http://localhost:18065"
    ito_mattermost_public_url: str | None = None
    mattermost_bot_username: str | None = None
    mattermost_bot_token: SecretStr | None = Field(default=None, repr=False)
    mattermost_bot_token_file: Path | None = Field(default=None, repr=False)
    ito_review_channel_id: MattermostId = ""
    ito_reviewer_channel_id: MattermostId = ""
    ito_reviewer_user_id: MattermostId = ""
    ito_relay_http_timeout: float = Field(default=10, gt=0, le=30)
    ito_relay_refresh_seconds: float = Field(default=30, ge=1, le=60)

    @field_validator("mattermost_url", "ito_mattermost_public_url")
    @classmethod
    def valid_origin(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or parts.path not in {"", "/"}
        ):
            raise ValueError("Mattermostの接続元URLを指定してください。")
        return value.rstrip("/")

    def read_token(self) -> str:
        if self.mattermost_bot_token and self.mattermost_bot_token_file:
            raise RelayError("Bot トークンは環境変数またはファイルの片方だけを設定してください。")
        if self.mattermost_bot_token:
            token = self.mattermost_bot_token.get_secret_value().strip()
        elif self.mattermost_bot_token_file:
            try:
                token = self.mattermost_bot_token_file.read_text().strip()
            except (OSError, UnicodeError):
                raise RelayError("ITOのトークンファイルを読み取れません。") from None
        else:
            raise RelayError("MATTERMOST_BOT_TOKEN または MATTERMOST_BOT_TOKEN_FILE が必要です。")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{20,200}", token):
            raise RelayError("有効なBotトークンを設定してください。")
        return token

    def require_review_settings(self) -> None:
        if not all(
            (self.ito_review_channel_id, self.ito_reviewer_channel_id, self.ito_reviewer_user_id)
        ):
            raise RelayError(
                "ITO_REVIEW_CHANNEL_ID、ITO_REVIEWER_CHANNEL_ID、ITO_REVIEWER_USER_ID が必要です。"
            )
        if self.ito_review_channel_id == self.ito_reviewer_channel_id:
            raise RelayError("レビュー専用とレビュアー専用のチャンネルIDを分けてください。")
