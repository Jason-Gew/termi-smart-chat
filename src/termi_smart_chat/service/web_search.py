import asyncio
import httpx
from tavily import AsyncTavilyClient
from tavily.errors import InvalidAPIKeyError, UsageLimitExceededError, TimeoutError as TavilyTimeoutError

from termi_smart_chat.ai.tools import SearchError, SearchResult, SearchRequest, SearchResponse, WebSearchClient
from termi_smart_chat.config.ai_tool_config import TavilySearchConfig


class TavilyWebSearchClient(WebSearchClient):

    def __init__(self, config: TavilySearchConfig):
        self.config = config

    async def search(self, request: SearchRequest) -> SearchResponse:
        timeout_seconds = min(request.timeout_seconds, 120.0)
        parameters = {"timeout_seconds": timeout_seconds,
                      "max_results": request.max_results, "time_range": request.time_range,
                      "language": request.language, "search_depth": self.config.search_depth}
        try:
            async with asyncio.timeout(timeout_seconds):
                async with AsyncTavilyClient(api_key=self.config.api_key.get_secret_value()) as client:
                    data = await client.search(
                        query=request.query, timeout=timeout_seconds,
                        search_depth=self.config.search_depth, max_results=request.max_results,
                        time_range=request.time_range, language=request.language,
                        include_answer=False, include_raw_content=False, include_images=False, include_favicon=False,
                        auto_parameters=False,
                    )
        except (TimeoutError, httpx.TimeoutException, TavilyTimeoutError):
            raise SearchError("search_timeout", parameters) from None

        except InvalidAPIKeyError:
            raise SearchError("search_auth_failed", parameters) from None

        except UsageLimitExceededError:
            raise SearchError("search_quota_exceeded", parameters) from None

        except Exception:
            raise SearchError("search_failed", parameters) from None

        results = [SearchResult(
            title=str(row.get("title") or ""), url=str(row.get("url") or ""),
            snippet=str(row.get("content") or "")[:2000], source="tavily",
            content=row.get("raw_content") or row.get("content"), score=row.get("score"),
            published_at=row.get("published_date"), raw=dict(row),
        ) for row in data.get("results", [])[:request.max_results]]
        return SearchResponse(total=len(results), results=results, parameters=parameters)
