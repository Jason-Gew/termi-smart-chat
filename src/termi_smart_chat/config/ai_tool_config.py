from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, SecretStr, model_validator


class TavilySearchConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_key: SecretStr = Field(default=SecretStr(""), validation_alias=AliasChoices("api_key", "apikey"))
    search_depth: Literal["advanced", "basic", "fast", "ultra-fast"] = "advanced"
    max_results: int = Field(default=5, ge=1, le=20, validation_alias=AliasChoices("max_results", "max_result"))
    include_images: Literal[False] = False
    include_favicon: Literal[False] = False


class WebSearchConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    provider: Literal["tavily"] = "tavily"
    timeout_seconds: int = Field(default=20, ge=1, le=3600)
    max_tool_rounds: int = Field(default=3, ge=1, le=20)
    max_search_calls: int = Field(default=5, ge=1, le=50)
    tavily: TavilySearchConfig = Field(default_factory=TavilySearchConfig)

    @model_validator(mode="after")
    def validate_key(self):
        if self.enabled and not self.tavily.api_key.get_secret_value().strip():
            raise ValueError("web_search.tavily.api_key is required when enabled")
        return self


