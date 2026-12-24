"""Search engine via Keenable Search API."""

from __future__ import annotations

import asyncio
import os
from typing import Any

import httpx
from pydantic import Field, PrivateAttr

from giga_agent.search_engines.base import BaseSearchEngine
from giga_agent.search_engines.registry import SearchEngineRegistry

KEENABLE_SEARCH_URL = "https://api.keenable.ai/v1/search"


@SearchEngineRegistry.register("keenable")
class KeenableSearchEngine(BaseSearchEngine):
    """Keenable search engine runtime."""

    mode: str = Field(
        default="pro",
        description="Search mode ('pro' or 'realtime')",
    )
    max_results: int = Field(default=5, ge=1, description="Max results per query")
    base_url: str = Field(
        default=KEENABLE_SEARCH_URL,
        description="Keenable Search API endpoint",
    )

    _api_key: str | None = PrivateAttr(default=None)

    @classmethod
    def supported_connector_types(cls) -> list[str]:
        return ["keenable"]

    @classmethod
    async def validate_settings(cls, settings: dict) -> dict:
        return await super().validate_settings(settings)

    async def check_connection(self) -> bool:
        return True

    async def init(self) -> None:
        resolved_api_key = self._resolve_api_key()
        if not resolved_api_key:
            raise ValueError(
                "Keenable API key is not configured. "
                "Provide connector credentials or set KEENABLE_API_KEY."
            )

        self._api_key = resolved_api_key
        await super().init()

    async def _search_one(
        self, client: httpx.AsyncClient, query: str
    ) -> dict[str, Any]:
        response = await client.post(
            self.base_url,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
            json={
                "query": query,
                "max_results": self.max_results,
                "mode": self.mode,
            },
        )
        response.raise_for_status()
        data = response.json()
        normalized = [
            {
                "title": item.get("title", ""),
                "url": item.get("url", ""),
                "snippet": item.get("snippet", ""),
                **(
                    {"published_at": item["published_at"]}
                    if item.get("published_at")
                    else {}
                ),
            }
            for item in data.get("results", [])
            if isinstance(item, dict)
        ]
        return {"query": query, "result": {"results": normalized}}

    async def _search(
        self,
        queries: list[str],
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        if not self._api_key:
            raise RuntimeError("KeenableSearchEngine is not initialized. Call init().")
        del kwargs

        prepared_queries = [query.strip() for query in queries if query.strip()]
        if not prepared_queries:
            return []

        async with httpx.AsyncClient(timeout=30.0) as client:
            return list(
                await asyncio.gather(
                    *(self._search_one(client, q) for q in prepared_queries)
                )
            )

    def _resolve_api_key(self) -> str:
        if self.connector is not None:
            return (self.connector.api_key or "").strip()
        return (os.getenv("KEENABLE_API_KEY") or "").strip()
