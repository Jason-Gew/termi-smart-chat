"""Explicit live Tavily check; not collected by pytest. Never prints credentials."""
import asyncio
import json
from pathlib import Path
from datetime import UTC, datetime

import yaml

from termi_smart_chat.ai.tools import SearchRequest
from termi_smart_chat.config.ai_tool_config import TavilySearchConfig
from termi_smart_chat.service.web_search import TavilyWebSearchClient


async def main():
    data = yaml.safe_load(Path("config/config.yaml").read_text(encoding="utf-8"))
    config = dict(data.get("web_search", {}).get("tavily", data.get("tavily", {})))
    config.pop("enable", None)
    client = TavilyWebSearchClient(TavilySearchConfig.model_validate(config))
    request = SearchRequest(query="查询当前黄金价格与市场分析", timeout_seconds=60,
                            max_results=5, time_range="day", language="zh-CN")
    try:
        response = await client.search(request)
    except Exception as exc:
        print("Tavily live search failed:", type(exc).__name__)
        raise SystemExit(1) from None
    artifact = Path("output/tavily-gold-search.json")
    artifact.parent.mkdir(exist_ok=True)
    artifact.write_text(json.dumps({"queried_at": datetime.now(UTC).isoformat(),
        "request": request.model_dump(), "response": response.model_dump()}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Tavily results:", response.total)
    print("Saved:", artifact.resolve())
    for result in response.results:
        print(result.title, result.url)
    if not response.results:
        raise SystemExit("No results returned")


if __name__ == "__main__":
    asyncio.run(main())
