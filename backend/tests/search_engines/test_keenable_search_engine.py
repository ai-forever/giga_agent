from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import giga_agent.connectors  # noqa: F401
import giga_agent.search_engines  # noqa: F401
from giga_agent.connectors.keenable import KeenableConnector
from giga_agent.connectors.registry import ConnectorRegistry
from giga_agent.search_engines.keenable import KeenableSearchEngine
from giga_agent.search_engines.registry import SearchEngineRegistry


def test_keenable_registered():
    assert ConnectorRegistry.get("keenable") is KeenableConnector
    assert SearchEngineRegistry.get("keenable") is KeenableSearchEngine


@pytest.mark.asyncio
async def test_keenable_connector_validate_settings(monkeypatch):
    monkeypatch.delenv("KEENABLE_API_KEY", raising=False)
    with pytest.raises(ValueError, match="KEENABLE_API_KEY"):
        await KeenableConnector.validate_settings({})

    validated = await KeenableConnector.validate_settings({"api_key": "kn_test"})
    assert validated["api_key"] == "kn_test"


@pytest.mark.asyncio
async def test_keenable_search_engine_maps_snippet():
    connector = KeenableConnector(api_key="kn_test_key")
    engine = KeenableSearchEngine(connector=connector, max_results=3, mode="realtime")
    await engine.init()

    fake_resp = MagicMock()
    fake_resp.raise_for_status.return_value = None
    fake_resp.json.return_value = {
        "query": "giga agent",
        "mode": "realtime",
        "results": [
            {
                "title": "GigaAgent Docs",
                "url": "https://example.com/giga",
                "snippet": "Universal AI agent framework.",
                "published_at": "2026-11-15T00:00:00Z",
            }
        ],
    }

    mock_client = AsyncMock()
    mock_client.post.return_value = fake_resp
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = False

    with patch("giga_agent.search_engines.keenable.httpx.AsyncClient", return_value=mock_client):
        results = await engine._search(["giga agent"])

    assert len(results) == 1
    assert results[0]["query"] == "giga agent"
    items = results[0]["result"]["results"]
    assert len(items) == 1
    assert items[0]["title"] == "GigaAgent Docs"
    assert items[0]["url"] == "https://example.com/giga"
    assert items[0]["snippet"] == "Universal AI agent framework."
    assert items[0]["published_at"] == "2026-11-15T00:00:00Z"

    _, kwargs = mock_client.post.call_args
    assert kwargs["headers"]["Authorization"] == "Bearer kn_test_key"
    assert kwargs["json"] == {"query": "giga agent", "max_results": 3, "mode": "realtime"}
