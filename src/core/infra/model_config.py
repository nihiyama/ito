from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, SecretStr

from core.infra.config import RelayError
from core.infra.source_config import SourceSettings


class ModelSettings(SourceSettings):
    ito_model_profile: Literal["disabled", "mock", "openai", "litellm"] = "disabled"
    ito_model_evaluation_id: UUID | None = None
    ito_perspectives_enabled: bool = False
    ito_perspectives_corpus: str = Field(default="main", pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    openai_model: str = ""
    openai_api_key: SecretStr = Field(default=SecretStr(""), repr=False)
    litellm_model: str = ""
    litellm_base_url: str = ""
    litellm_api_key: SecretStr = Field(default=SecretStr(""), repr=False)

    @property
    def enabled(self) -> bool:
        return self.ito_model_profile != "disabled"

    @property
    def model_name(self) -> str:
        match self.ito_model_profile:
            case "openai":
                return self.openai_model.strip()
            case "litellm":
                return self.litellm_model.strip()
            case _:
                return self.ito_model_profile

    def require_ready(self) -> None:
        if self.ito_perspectives_enabled and not self.enabled:
            raise RelayError("観点対応にはモデル設定が必要です。")
        if self.ito_model_profile == "openai":
            if not self.model_name or not self.openai_api_key.get_secret_value().strip():
                raise RelayError("OpenAI 用の OPENAI_MODEL と OPENAI_API_KEY を設定してください。")
        if self.ito_model_profile == "litellm":
            parts = urlsplit(self.litellm_base_url)
            if (
                not self.model_name
                or not self.litellm_api_key.get_secret_value().strip()
                or parts.scheme not in {"https", "http"}
                or not parts.hostname
                or parts.username is not None
                or parts.password is not None
                or parts.query
                or parts.fragment
            ):
                raise RelayError(
                    "LiteLLM 用の LITELLM_MODEL、LITELLM_API_KEY、LITELLM_BASE_URL が必要です。"
                )
