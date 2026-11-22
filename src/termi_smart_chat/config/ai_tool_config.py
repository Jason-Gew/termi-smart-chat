from typing import Literal

from pydantic import BaseModel, Field


class TavilySearchConfig(BaseModel):
    apikey: str = Field(..., description="Tavily API key")
    enable: bool = Field(default=False, description="Enable Tavily search")
    search_depth: Literal["advanced", "basic", "fast", "ultra-fast"] = Field(default="advanced", description="Search depth")
    max_result: int = Field(default=5, le=20, ge=1, description="Maximum number of results")
    include_images: bool = Field(default=False, description="Include images: Only for LLM Supporting Visual Process")
    include_favicon: bool = Field(default=False, description="Include favicons")


