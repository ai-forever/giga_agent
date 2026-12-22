"""Keenable connector runtime."""

from __future__ import annotations

import os
from typing import Any

import httpx
from pydantic import Field

from giga_agent.connectors.base import BaseConnector
from giga_agent.connectors.registry import ConnectorRegistry


@ConnectorRegistry.register("keenable")
class KeenableConnector(BaseConnector):
    api_key: str | None = Field(default=None, description="Keenable API key")
    _search_endpoint = "https://api.keenable.ai/v1/search"

    @classmethod
    async def validate_settings(cls, settings: dict[str, Any]) -> dict[str, Any]:
        validated = await super().validate_settings(settings)

        provided = str(validated.get("api_key", "") or "").strip()
        from_env = (os.getenv("KEENABLE_API_KEY") or "").strip()

        if provided:
            validated["api_key"] = provided
            return validated

        if from_env:
            validated.pop("api_key", None)
            return validated

        raise ValueError(
            "Keenable api_key is required when KEENABLE_API_KEY environment variable is not set."
        )

    def get_connection_kwargs(self) -> dict[str, Any] | None:
        api_key = (
            str(self.api_key or "").strip()
            or (os.getenv("KEENABLE_API_KEY") or "").strip()
        )
        if not api_key:
            return None
        return {"api_key": api_key}

    def get_api_object(self) -> Any:
        kwargs = self.get_connection_kwargs()
        if kwargs is None:
            raise ValueError("Invalid connection settings for connector type 'keenable'")
        return kwargs

    async def check_connection(self) -> bool:
        kwargs = self.get_connection_kwargs()
        if kwargs is None:
            raise ValueError("Invalid connection settings for connector type 'keenable'")

        headers = {
            "Authorization": f"Bearer {kwargs['api_key']}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                self._search_endpoint,
                headers=headers,
                json={"query": "keenable", "max_results": 1},
            )

        if response.status_code == 401:
            raise ValueError("Keenable connection check failed: unauthorized (401)")

        response.raise_for_status()
        return True
