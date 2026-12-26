"""Search engine via TinySearch, TinyFish's web search API."""

from __future__ import annotations

import asyncio
import os
from typing import Any, Literal

import httpx
from pydantic import Field, PrivateAttr

from giga_agent.connectors.tinyfish import TINYFISH_CLIENT_NAME, TINYSEARCH_URL
from giga_agent.search_engines.base import BaseSearchEngine
from giga_agent.search_engines.registry import SearchEngineRegistry

# TinySearch accepts queries up to 2000 characters and returns 10 results a page.
TINYSEARCH_MAX_QUERY_CHARS = 2000


@SearchEngineRegistry.register("tinyfish")
class TinyfishSearchEngine(BaseSearchEngine):
    """TinySearch search engine runtime."""

    max_results: int = Field(
        default=5, ge=1, le=10, description="Max results per query (1-10)"
    )
    domain_type: Literal["web", "news", "research_paper"] | None = Field(
        default=None,
        description="Optional result type: web, news or research_paper",
    )
    base_url: str = Field(
        default=TINYSEARCH_URL,
        description="TinySearch API endpoint",
    )

    _api_key: str | None = PrivateAttr(default=None)

    @classmethod
    def supported_connector_types(cls) -> list[str]:
        return ["tinyfish"]

    @classmethod
    async def validate_settings(cls, settings: dict) -> dict:
        return await super().validate_settings(settings)

    async def check_connection(self) -> bool:
        return True

    async def init(self) -> None:
        resolved_api_key = self._resolve_api_key()
        if not resolved_api_key:
            raise ValueError(
                "TinyFish API key is not configured. "
                "Provide connector credentials or set TINYFISH_API_KEY."
            )

        self._api_key = resolved_api_key
        await super().init()

    async def _search_one(
        self, client: httpx.AsyncClient, query: str
    ) -> dict[str, Any]:
        params = {"query": query}
        if self.domain_type:
            params["domain_type"] = self.domain_type
        response = await client.get(
            self.base_url,
            headers={
                "X-API-Key": self._api_key,
                "X-TF-Client-Name": TINYFISH_CLIENT_NAME,
            },
            params=params,
        )
        response.raise_for_status()
        data = response.json()
        normalized = [
            {
                "title": item.get("title", ""),
                "url": item.get("url", ""),
                "snippet": item.get("snippet", ""),
                **({"published_at": item["date"]} if item.get("date") else {}),
            }
            for item in data.get("results", [])
            if isinstance(item, dict)
        ][: self.max_results]
        return {"query": query, "result": {"results": normalized}}

    async def _search(
        self,
        queries: list[str],
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        if not self._api_key:
            raise RuntimeError("TinyfishSearchEngine is not initialized. Call init().")
        del kwargs

        prepared_queries = [query.strip() for query in queries if query.strip()]
        if not prepared_queries:
            return []
        too_long = [q for q in prepared_queries if len(q) > TINYSEARCH_MAX_QUERY_CHARS]
        if too_long:
            raise ValueError(
                f"TinySearch queries are limited to {TINYSEARCH_MAX_QUERY_CHARS} characters."
            )

        async with httpx.AsyncClient(timeout=30.0) as client:
            return list(
                await asyncio.gather(
                    *(self._search_one(client, q) for q in prepared_queries)
                )
            )

    def _resolve_api_key(self) -> str:
        if self.connector is not None and (self.connector.api_key or "").strip():
            return self.connector.api_key.strip()
        return (os.getenv("TINYFISH_API_KEY") or "").strip()
