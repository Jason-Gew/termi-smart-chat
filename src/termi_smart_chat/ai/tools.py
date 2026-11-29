"""Provider-independent tool and search contracts."""
from abc import ABC, abstractmethod
import json
from importlib.resources import files
from urllib.parse import urlsplit
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    query: str = Field(min_length=1, max_length=2000)
    timeout_seconds: float = Field(default=20, gt=0)
    max_results: int = Field(default=5, ge=1, le=20)
    time_range: Literal["day", "week", "month", "year"] | None = None
    language: str | None = Field(default=None, min_length=1)


class SearchResult(BaseModel):
    title: str
    url: str
    snippet: str
    source: str
    content: str | None = None
    score: float | None = None
    published_at: str | None = None
    raw: dict = Field(default_factory=dict, repr=False)


class SearchResponse(BaseModel):
    total: int
    results: list[SearchResult] = Field(default_factory=list)
    parameters: dict = Field(default_factory=dict, repr=False)


class WebSearchClient(ABC):

    @abstractmethod
    async def search(self, request: SearchRequest) -> SearchResponse:
        ...


class SearchError(Exception):

    def __init__(self, code: str, parameters: dict | None = None):
        super().__init__(code)
        self.code = code
        self.parameters = parameters or {}


class ToolDefinition(BaseModel):
    name: str
    description: str
    parameters: dict


class ToolResult(BaseModel):
    content: str
    search: SearchResponse | None = None


class AITool(ABC):

    @abstractmethod
    def definition(self) -> ToolDefinition: ...

    @abstractmethod
    async def execute(self, arguments: dict, timeout_seconds: float) -> ToolResult: ...


class SearchArguments(BaseModel):

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    query: str = Field(min_length=1, max_length=2000)


class WebSearchTool(AITool):

    def __init__(self, client: WebSearchClient, max_results: int = 5):
        self.client = client
        self.max_results = max_results
        self._definition = ToolDefinition.model_validate_json(
            files("termi_smart_chat.ai").joinpath("schemas", "web_search.json").read_text(encoding="utf-8")
        )

    def definition(self) -> ToolDefinition:
        return self._definition.model_copy(deep=True)

    async def execute(self, arguments: dict, timeout_seconds: float) -> ToolResult:
        args = SearchArguments.model_validate(arguments)
        response = await self.client.search(SearchRequest(query=args.query, timeout_seconds=timeout_seconds, max_results=self.max_results))
        bounded = []
        for item in response.results:
            if urlsplit(item.url).scheme not in ("http", "https"):
                continue
            candidate = item.model_dump(exclude={"raw", "content"})
            candidate.update(snippet=item.snippet[:2000], title=item.title[:300])
            payload = {"total": len(bounded) + 1, "results": [*bounded, candidate]}
            if len(json.dumps(payload, ensure_ascii=False)) > 12000:
                break
            bounded.append(candidate)
        result = {"total": len(bounded), "results": bounded}
        return ToolResult(content=json.dumps(result, ensure_ascii=False), search=response)
