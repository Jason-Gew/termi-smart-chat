from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator


from termi_smart_chat.ai.reasoning import ReasoningEffort

MAX_CONTEXT_MESSAGES = 100


class BotType(StrEnum):
    OPENAI_CHAT = "openai_chat"
    OPENAI_RESPONSES = "openai_responses"


class BotConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    type: BotType
    base_url: str = Field(min_length=1)
    model: str = Field(min_length=1)
    api_key: SecretStr
    system_prompt: str | None = None
    compatibility: Literal["generic", "openai", "deepseek", "glm", "qwen"] = "generic"
    web_search: bool = False
    reasoning_effort: ReasoningEffort | None = None

    @model_validator(mode="after")
    def _supported_reasoning(self):
        from termi_smart_chat.ai.reasoning import reasoning_options
        if self.reasoning_effort is not None and self.reasoning_effort not in reasoning_options(self.model, self.compatibility):
            raise ValueError("reasoning_effort is not supported for this model and compatibility profile")
        return self

    @field_validator("api_key")
    @classmethod
    def _non_empty_key(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("api_key must not be empty")
        return value


class AIConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    context_messages: int = Field(default=20, ge=0, le=MAX_CONTEXT_MESSAGES)
    timeout_seconds: int = Field(default=120, ge=5, le=3600)
    bots: list[BotConfig] = []
