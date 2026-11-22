from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator


class BotType(StrEnum):
    OPENAI_CHAT = "openai_chat"


class BotConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    type: BotType
    base_url: str = Field(min_length=1)
    model: str = Field(min_length=1)
    api_key: SecretStr
    system_prompt: str | None = None

    @field_validator("api_key")
    @classmethod
    def _non_empty_key(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("api_key must not be empty")
        return value


class AIConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    context_messages: int = Field(default=20, ge=0, le=100)
    timeout_seconds: int = Field(default=120, ge=5, le=3600)
    bots: list[BotConfig] = []
