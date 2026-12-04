from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator


from termi_smart_chat.ai.reasoning import ReasoningEffort

MAX_CONTEXT_MESSAGES = 100
MIN_KEEP_RECENT_MESSAGES = 4
CompactionStrategy = Literal["summary", "responses_compact"]


class ContextCompactionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    strategy: CompactionStrategy = "summary"
    auto_compact_ratio: float = Field(default=0.80, ge=0.30, le=0.95)
    auto_threshold_tokens: int | None = Field(default=None, ge=1000, le=2_000_000)
    reserve_output_tokens: int = Field(default=8192, ge=512, le=128_000)
    keep_recent_messages: int = Field(default=6, ge=MIN_KEEP_RECENT_MESSAGES, le=50)
    manual_keep_recent: int = Field(default=MIN_KEEP_RECENT_MESSAGES, ge=MIN_KEEP_RECENT_MESSAGES, le=50)
    summary_max_tokens: int = Field(default=1500, ge=256, le=8000)
    fold_tool_result_chars: int = Field(default=1200, ge=200, le=12000)
    summary_bot: str | None = None
    fallback_to_summary: bool = True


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
    context_window: int | None = Field(default=None, ge=4096, le=4_000_000)
    compaction: ContextCompactionConfig | None = None

    @model_validator(mode="after")
    def _supported_reasoning(self):
        from termi_smart_chat.ai.reasoning import reasoning_options
        if self.reasoning_effort is not None and self.reasoning_effort not in reasoning_options(self.model, self.compatibility):
            raise ValueError("reasoning_effort is not supported for this model and compatibility profile")
        if (
            self.compaction is not None
            and self.compaction.strategy == "responses_compact"
            and (self.type != BotType.OPENAI_RESPONSES or self.compatibility != "openai")
        ):
            raise ValueError("responses_compact strategy requires type=openai_responses and compatibility=openai")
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
    compaction: ContextCompactionConfig = Field(default_factory=ContextCompactionConfig)
    bots: list[BotConfig] = []

    def effective_compaction(self, bot: BotConfig) -> ContextCompactionConfig:
        cfg = bot.compaction if bot.compaction is not None else self.compaction
        if cfg.strategy == "responses_compact" and (
            bot.type != BotType.OPENAI_RESPONSES or bot.compatibility != "openai"
        ):
            return cfg.model_copy(update={"strategy": "summary"})
        return cfg
