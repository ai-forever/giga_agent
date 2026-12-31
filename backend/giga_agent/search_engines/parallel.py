"""Opt-in, connector-free search via Parallel's public MCP endpoint."""

import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from anyio import CancelScope, fail_after
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult
from pydantic import Field, HttpUrl, ValidationError

from giga_agent.search_engines.base import BaseSearchEngine
from giga_agent.search_engines.registry import SearchEngineRegistry

_ENDPOINT = "https://mcp.parallel.ai/mcp?tools=web_search"
_TIMEOUT = 30.0
_MAX_BYTES = 1024 * 1024


class _LimitedStream(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream, scope: CancelScope):
        self.stream = stream
        self.scope = scope

    async def __aiter__(self) -> AsyncIterator[bytes]:
        remaining = _MAX_BYTES
        async for chunk in self.stream:
            remaining -= len(chunk)
            if remaining < 0:
                # The SDK can treat SSE read errors as reconnectable.
                self.scope.cancel()
                raise ValueError("Parallel response too large")
            yield chunk

    async def aclose(self) -> None:
        await self.stream.aclose()


async def _anonymous(request: httpx.Request) -> None:
    # HTTPX stores Set-Cookie even on an otherwise anonymous client.
    for name in ("cookie", "authorization", "proxy-authorization"):
        request.headers.pop(name, None)


@asynccontextmanager
async def _session() -> AsyncIterator[ClientSession]:
    limit = CancelScope()

    async def bound_response(response: httpx.Response) -> None:
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError("Unexpected content encoding")
        if int(response.headers.get("content-length", "0")) > _MAX_BYTES:
            raise ValueError("Parallel response too large")
        response.stream = _LimitedStream(response.stream, limit)

    try:
        # Include discovery, streamed bodies and the entire batch in one deadline.
        with fail_after(_TIMEOUT), limit:
            async with (
                httpx.AsyncClient(
                    trust_env=False,
                    follow_redirects=False,
                    timeout=_TIMEOUT,
                    headers={"Accept-Encoding": "identity"},
                    event_hooks={"request": [_anonymous], "response": [bound_response]},
                ) as client,
                streamable_http_client(_ENDPOINT, http_client=client) as (
                    read,
                    write,
                    _,
                ),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                tools = await session.list_tools()
                if not any(tool.name == "web_search" for tool in tools.tools):
                    raise RuntimeError("Missing web_search")
                yield session
        if limit.cancel_called:
            raise RuntimeError("Parallel response too large")
    except TimeoutError:
        raise TimeoutError("Parallel search timed out") from None
    except Exception:
        # SDK task groups can include the full remote error and query.
        raise RuntimeError("Parallel search failed") from None


def _text_item(text: str) -> dict:
    """Only the header of a text block can supply a citation."""
    lines = iter(line.strip() for line in text.splitlines() if line.strip())
    line = next(lines, "")
    title = ""
    label = line.lstrip("# ").removeprefix("**")
    if label.startswith("Title:") or line.startswith("# "):
        title = label.removeprefix("Title:").strip("* ")
        line = next(lines, "")
    label = line.removeprefix("**")
    if not label.startswith("URL:"):
        raise ValueError("Missing source URL")
    url = label.removeprefix("URL:").removeprefix("**").strip()
    snippet = "\n".join(lines).removeprefix("Excerpts:").strip()
    return {"title": title, "url": url, "snippet": snippet}


def _items(reply: CallToolResult) -> list:
    if reply.structuredContent is not None:
        results = reply.structuredContent.get("results")
        if not isinstance(results, list):
            raise ValueError("Invalid structured results")
        return results
    items = []
    blocks = [block.text for block in reply.content if block.type == "text"]
    if not blocks:
        raise ValueError("Missing search results")
    for text in blocks:
        try:
            data = json.loads(text)
        except ValueError:
            items.append(_text_item(text))
        else:
            if isinstance(data, dict) and isinstance(data.get("results"), list):
                items.extend(data["results"])
            elif isinstance(data, dict) and "url" in data:
                items.append(data)
            else:
                raise ValueError("Invalid search results")
    return items


def _results(reply: CallToolResult, limit: int) -> list[dict[str, str]]:
    if reply.isError:
        raise RuntimeError("web_search failed")
    results = []
    items = _items(reply)
    for item in items:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not re.fullmatch(
            r"https?://[^/?#\s\\@]+(?:[/?#][^\s\\]*)?", url
        ):
            continue
        try:
            parsed = HttpUrl(url)
        except ValidationError:
            continue
        if parsed.username or parsed.password:
            continue
        title = item.get("title")
        excerpts = item.get("excerpts")
        snippet = item.get("snippet", "")
        if isinstance(excerpts, list):
            snippet = "\n".join(s for s in excerpts if isinstance(s, str) and s)
        results.append(
            {
                "url": url,
                "title": title[:512] if isinstance(title, str) else "",
                "snippet": snippet[:4000] if isinstance(snippet, str) else "",
            }
        )
        if len(results) == limit:
            break
    if items and not results:
        raise ValueError("No valid sources")
    return results


@SearchEngineRegistry.register("parallel")
class ParallelSearchEngine(BaseSearchEngine):
    """Run queries in order, keeping each result tied to its original query."""

    connector: None = None
    max_results: int = Field(
        default=5,
        ge=1,
        le=20,
        description=(
            "Max results per query. Search and Deep Research send queries to Parallel "
            "(mcp.parallel.ai). Avoid sensitive information. Anonymous rate limits apply."
        ),
    )

    async def check_connection(self) -> bool:
        async with _session():
            return True

    async def _search(self, queries: list[str], **kwargs: Any) -> list[dict[str, Any]]:
        prepared = [q.strip() for q in queries if q.strip()]
        if not prepared:
            return []
        batch = []
        async with _session() as session:
            for query in prepared:
                reply = await session.call_tool(
                    "web_search", {"objective": query, "search_queries": [query]}
                )
                results = _results(reply, self.max_results)
                batch.append({"query": query, "result": {"results": results}})
        return batch
