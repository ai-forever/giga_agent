"""Search engine via SearchApi (Google results)."""

from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import Field, PrivateAttr

from giga_agent.connectors.searchapi import SearchApiConnector
from giga_agent.search_engines.base import BaseSearchEngine
from giga_agent.search_engines.registry import SearchEngineRegistry

SEARCHAPI_SEARCH_URL = "https://www.searchapi.io/api/v1/search"
SEARCHAPI_TIMEOUT_S = 30.0
NO_RESULTS_ERROR = "Google didn't return any results."

HTTP_ERROR_HINTS = {
    400: "check the gl and hl settings",
    401: "check the connector api_key or SEARCHAPI_API_KEY",
    429: "request limit reached",
}


class SearchApiError(RuntimeError):
    """A search that did not run; never raised for an empty result page."""


@SearchEngineRegistry.register("searchapi")
class SearchApiSearchEngine(BaseSearchEngine):
    """SearchApi search engine runtime."""

    max_results: int = Field(
        default=5, ge=1, le=10, description="Max results per query (1-10)"
    )
    gl: str | None = Field(
        default=None, description="Optional Google country code (e.g. ru, us)"
    )
    hl: str | None = Field(
        default=None, description="Optional Google interface language (e.g. ru, en)"
    )

    _api_key: str | None = PrivateAttr(default=None)

    @classmethod
    def supported_connector_types(cls) -> list[str]:
        return ["searchapi"]

    async def check_connection(self) -> bool:
        await self.init()
        return True

    async def init(self) -> None:
        # The connector resolves its own key first, then SEARCHAPI_API_KEY.
        connector = self.connector or SearchApiConnector()
        kwargs = connector.get_connection_kwargs()
        if kwargs is None:
            raise ValueError(
                "SearchApi API key is not configured. "
                "Provide connector credentials or set SEARCHAPI_API_KEY."
            )

        self._api_key = kwargs["api_key"]
        await super().init()

    async def _search_one(
        self, client: httpx.AsyncClient, query: str
    ) -> dict[str, Any]:
        params = {"engine": "google", "q": query}
        if gl := (self.gl or "").strip():
            params["gl"] = gl
        if hl := (self.hl or "").strip():
            params["hl"] = hl

        try:
            async with asyncio.timeout(SEARCHAPI_TIMEOUT_S):
                response = await client.get(
                    SEARCHAPI_SEARCH_URL,
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    params=params,
                )
        except (TimeoutError, httpx.TimeoutException):
            raise SearchApiError("SearchApi request timed out") from None
        except httpx.HTTPError as exc:
            raise SearchApiError(
                f"SearchApi request failed ({type(exc).__name__})"
            ) from None

        return {"query": query, "result": {"results": self._parse(response)}}

    def _parse(self, response: httpx.Response) -> list[dict[str, Any]]:
        status = response.status_code
        if status != 200:
            hint = HTTP_ERROR_HINTS.get(status)
            raise SearchApiError(
                f"SearchApi request failed (HTTP {status})"
                + (f": {hint}" if hint else "")
            )

        try:
            data = response.json()
        except ValueError:
            data = None
        metadata = data.get("search_metadata") if isinstance(data, dict) else None
        if not isinstance(metadata, dict) or metadata.get("status") != "Success":
            raise SearchApiError(
                f"SearchApi did not complete the search (HTTP {status})"
            )

        error = data.get("error")
        if error == NO_RESULTS_ERROR:
            return []
        if error:
            raise SearchApiError(f"SearchApi reported a search error (HTTP {status})")

        rows = data.get("organic_results")
        if rows is None:
            return []
        if not isinstance(rows, list):
            raise SearchApiError(
                f"SearchApi returned malformed results (HTTP {status})"
            )

        results = [item for row in rows if (item := _to_result(row))]
        if rows and not results:
            raise SearchApiError(
                f"SearchApi returned malformed results (HTTP {status})"
            )
        return results[: self.max_results]

    async def _search(
        self,
        queries: list[str],
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        if not self._api_key:
            raise RuntimeError("SearchApiSearchEngine is not initialized. Call init().")
        del kwargs

        prepared_queries = [query.strip() for query in queries if query.strip()]
        if not prepared_queries:
            return []

        async with httpx.AsyncClient(timeout=SEARCHAPI_TIMEOUT_S) as client:
            outcomes = await asyncio.gather(
                *(self._search_one(client, q) for q in prepared_queries),
                return_exceptions=True,
            )

        # One failed query must not drop the others, nor look like "no results".
        entries: list[dict[str, Any]] = []
        failures: list[SearchApiError] = []
        for query, outcome in zip(prepared_queries, outcomes):
            if isinstance(outcome, SearchApiError):
                failures.append(outcome)
                entries.append(
                    {"query": query, "result": {"results": [], "error": str(outcome)}}
                )
            elif isinstance(outcome, BaseException):
                raise outcome
            else:
                entries.append(outcome)
        if len(failures) == len(entries):
            raise failures[0]
        return entries


def _to_result(row: Any) -> dict[str, str] | None:
    """Pick text fields only: rows also carry base64 favicons and thumbnails."""
    if not isinstance(row, dict):
        return None
    url = _text(row.get("link"))
    if not url:
        return None

    title = _text(row.get("title")) or url
    site = _text(row.get("domain")) or _text(row.get("source"))
    if site and _is_google_redirect(url):
        # The link does not show the publisher, so the title has to.
        title = f"{title} ({site})"

    result = {"title": title, "url": url, "snippet": _text(row.get("snippet"))}
    if date := _text(row.get("date")):
        result["published_at"] = date
    return result


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _is_google_redirect(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.hostname in {"google.com", "www.google.com"} and parsed.path in {
        "/goto",
        "/url",
    }
