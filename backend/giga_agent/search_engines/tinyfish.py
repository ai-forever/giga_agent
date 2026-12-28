"""Search engine via TinySearch, TinyFish's web search API."""

from __future__ import annotations

import asyncio
import os
from typing import Any, Literal

import httpx
from pydantic import Field, PrivateAttr

from giga_agent.core.logging import get_logger
from giga_agent.connectors.tinyfish import TINYFISH_CLIENT_NAME, TINYSEARCH_URL
from giga_agent.search_engines.base import BaseSearchEngine
from giga_agent.search_engines.registry import SearchEngineRegistry

logger = get_logger(__name__)

# Bounded so a deep-research batch does not trip per-minute rate limits.
TINYSEARCH_MAX_CONCURRENCY = 4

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

    _api_key: str | None = PrivateAttr(default=None)

    @classmethod
    def supported_connector_types(cls) -> list[str]:
        return ["tinyfish"]

    @classmethod
    async def validate_settings(cls, settings: dict) -> dict:
        return await super().validate_settings(settings)

    async def check_connection(self) -> bool:
        if not self._resolve_api_key():
            raise ValueError(
                "TinyFish API key is not configured. "
                "Provide connector credentials or set TINYFISH_API_KEY."
            )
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
            TINYSEARCH_URL,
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

        semaphore = asyncio.Semaphore(TINYSEARCH_MAX_CONCURRENCY)

        async def run(client: httpx.AsyncClient, query: str) -> dict[str, Any]:
            async with semaphore:
                return await self._search_one(client, query)

        async with httpx.AsyncClient(timeout=30.0) as client:
            outcomes = await asyncio.gather(
                *(run(client, q) for q in prepared_queries),
                return_exceptions=True,
            )

        for outcome in outcomes:
            if isinstance(outcome, BaseException) and not isinstance(
                outcome, Exception
            ):
                raise outcome
        failures = [o for o in outcomes if isinstance(o, Exception)]
        if len(failures) == len(outcomes):
            raise failures[0]

        results: list[dict[str, Any]] = []
        for query, outcome in zip(prepared_queries, outcomes):
            if isinstance(outcome, Exception):
                # Keep the batch: one failed query returns no results.
                logger.warning(
                    "TinySearch query failed (%s); returning no results for it",
                    type(outcome).__name__,
                )
                results.append({"query": query, "result": {"results": []}})
            else:
                results.append(outcome)
        return results

    def _resolve_api_key(self) -> str:
        if self.connector is not None and (self.connector.api_key or "").strip():
            return self.connector.api_key.strip()
        return (os.getenv("TINYFISH_API_KEY") or "").strip()
