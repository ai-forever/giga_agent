"""TinyFish connector runtime (TinySearch)."""

from __future__ import annotations

import os
from typing import Any

import httpx
from pydantic import Field

from giga_agent.connectors.base import BaseConnector
from giga_agent.connectors.registry import ConnectorRegistry

TINYSEARCH_URL = "https://api.search.tinyfish.ai/"
TINYFISH_CLIENT_NAME = "giga_agent"


@ConnectorRegistry.register("tinyfish")
class TinyfishConnector(BaseConnector):
    api_key: str | None = Field(default=None, description="TinyFish API key")
    _search_endpoint = TINYSEARCH_URL

    @classmethod
    async def validate_settings(cls, settings: dict[str, Any]) -> dict[str, Any]:
        validated = await super().validate_settings(settings)

        provided = str(validated.get("api_key", "") or "").strip()
        from_env = (os.getenv("TINYFISH_API_KEY") or "").strip()

        if provided:
            validated["api_key"] = provided
            return validated

        if from_env:
            validated.pop("api_key", None)
            return validated

        raise ValueError(
            "TinyFish api_key is required when TINYFISH_API_KEY environment variable is not set."
        )

    def get_connection_kwargs(self) -> dict[str, Any] | None:
        api_key = (
            str(self.api_key or "").strip()
            or (os.getenv("TINYFISH_API_KEY") or "").strip()
        )
        if not api_key:
            return None
        return {"api_key": api_key}

    def get_api_object(self) -> Any:
        kwargs = self.get_connection_kwargs()
        if kwargs is None:
            raise ValueError(
                "Invalid connection settings for connector type 'tinyfish'"
            )
        return kwargs

    async def check_connection(self) -> bool:
        kwargs = self.get_connection_kwargs()
        if kwargs is None:
            raise ValueError(
                "Invalid connection settings for connector type 'tinyfish'"
            )

        headers = {
            "X-API-Key": kwargs["api_key"],
            "X-TF-Client-Name": TINYFISH_CLIENT_NAME,
        }
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                self._search_endpoint,
                headers=headers,
                params={"query": "tinyfish"},
            )

        if response.status_code == 401:
            raise ValueError("TinyFish connection check failed: unauthorized (401)")

        response.raise_for_status()
        return True
