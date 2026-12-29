"""SearchApi connector runtime."""

from __future__ import annotations

import os
from typing import Any

import httpx
from pydantic import Field

from giga_agent.connectors.base import BaseConnector
from giga_agent.connectors.registry import ConnectorRegistry


@ConnectorRegistry.register("searchapi")
class SearchApiConnector(BaseConnector):
    api_key: str | None = Field(default=None, description="SearchApi API key")
    _account_endpoint = "https://www.searchapi.io/api/v1/me"

    @classmethod
    async def validate_settings(cls, settings: dict[str, Any]) -> dict[str, Any]:
        validated = await super().validate_settings(settings)

        provided = str(validated.get("api_key", "") or "").strip()
        from_env = (os.getenv("SEARCHAPI_API_KEY") or "").strip()

        if provided:
            validated["api_key"] = provided
            return validated

        if from_env:
            validated.pop("api_key", None)
            return validated

        raise ValueError(
            "SearchApi api_key is required when SEARCHAPI_API_KEY environment variable is not set."
        )

    def get_connection_kwargs(self) -> dict[str, Any] | None:
        api_key = (
            str(self.api_key or "").strip()
            or (os.getenv("SEARCHAPI_API_KEY") or "").strip()
        )
        if not api_key:
            return None
        # httpx puts a header it cannot encode into the exception, key included.
        if not (api_key.isascii() and api_key.isprintable()):
            raise ValueError(
                "SearchApi api_key contains characters that are not allowed in an HTTP header."
            )
        return {"api_key": api_key}

    def get_api_object(self) -> Any:
        kwargs = self.get_connection_kwargs()
        if kwargs is None:
            raise ValueError(
                "Invalid connection settings for connector type 'searchapi'"
            )
        return kwargs

    async def check_connection(self) -> bool:
        kwargs = self.get_connection_kwargs()
        if kwargs is None:
            raise ValueError(
                "Invalid connection settings for connector type 'searchapi'"
            )

        headers = {"Authorization": f"Bearer {kwargs['api_key']}"}
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(self._account_endpoint, headers=headers)

        if response.status_code == 401:
            raise ValueError("SearchApi connection check failed: unauthorized (401)")

        response.raise_for_status()
        return True
