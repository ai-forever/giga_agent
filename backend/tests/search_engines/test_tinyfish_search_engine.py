import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

import giga_agent.connectors  # noqa: F401
import giga_agent.search_engines  # noqa: F401
from giga_agent.connectors.registry import ConnectorRegistry
from giga_agent.connectors.tinyfish import TinyfishConnector
from giga_agent.search_engines.registry import SearchEngineRegistry
from giga_agent.search_engines.tinyfish import TinyfishSearchEngine


def _mock_client(response):
    mock_client = AsyncMock()
    mock_client.get.return_value = response
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = False
    return mock_client


def _json_response(payload):
    fake_resp = MagicMock()
    fake_resp.raise_for_status.return_value = None
    fake_resp.json.return_value = payload
    return fake_resp


class TinyfishSearchEngineTests(unittest.IsolatedAsyncioTestCase):
    def test_registered(self):
        self.assertIs(ConnectorRegistry.get("tinyfish"), TinyfishConnector)
        self.assertIs(SearchEngineRegistry.get("tinyfish"), TinyfishSearchEngine)

    async def test_connector_validate_settings(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "TINYFISH_API_KEY"):
                await TinyfishConnector.validate_settings({})
            validated = await TinyfishConnector.validate_settings(
                {"api_key": " tf_test "}
            )
            self.assertEqual(validated["api_key"], "tf_test")

        with patch.dict(os.environ, {"TINYFISH_API_KEY": "tf_env"}, clear=True):
            validated = await TinyfishConnector.validate_settings({})
            self.assertNotIn("api_key", validated)

    async def test_engine_uses_env_key_when_connector_has_none(self):
        with patch.dict(os.environ, {"TINYFISH_API_KEY": "tf_env_key"}, clear=True):
            engine = TinyfishSearchEngine(connector=TinyfishConnector())
            await engine.init()
        mock_client = _mock_client(_json_response({"results": []}))
        with patch(
            "giga_agent.search_engines.tinyfish.httpx.AsyncClient",
            return_value=mock_client,
        ):
            await engine._search(["q"])
        _, kwargs = mock_client.get.call_args
        self.assertEqual(kwargs["headers"]["X-API-Key"], "tf_env_key")

    async def test_engine_requires_key(self):
        with patch.dict(os.environ, {}, clear=True):
            engine = TinyfishSearchEngine(connector=TinyfishConnector())
            with self.assertRaisesRegex(ValueError, "TINYFISH_API_KEY"):
                await engine.init()

    async def test_search_maps_results(self):
        engine = TinyfishSearchEngine(
            connector=TinyfishConnector(api_key="tf_test_key"),
            max_results=2,
            domain_type="news",
        )
        await engine.init()

        mock_client = _mock_client(
            _json_response(
                {
                    "query": "giga agent",
                    "results": [
                        {
                            "position": 1,
                            "site_name": "example.com",
                            "title": "GigaAgent Docs",
                            "url": "https://example.com/giga",
                            "snippet": "Universal AI agent framework.",
                            "date": "Jul 17, 2026",
                        },
                        {
                            "position": 2,
                            "title": "Two",
                            "url": "https://example.com/2",
                            "snippet": "b",
                        },
                        {
                            "position": 3,
                            "title": "Three",
                            "url": "https://example.com/3",
                            "snippet": "c",
                        },
                    ],
                    "total_results": 3,
                    "page": 0,
                }
            )
        )

        with patch(
            "giga_agent.search_engines.tinyfish.httpx.AsyncClient",
            return_value=mock_client,
        ):
            results = await engine._search(["  giga agent  ", "   "])

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["query"], "giga agent")
        self.assertEqual(
            results[0]["result"]["results"],
            [
                {
                    "title": "GigaAgent Docs",
                    "url": "https://example.com/giga",
                    "snippet": "Universal AI agent framework.",
                    "published_at": "Jul 17, 2026",
                },
                {"title": "Two", "url": "https://example.com/2", "snippet": "b"},
            ],
        )

        args, kwargs = mock_client.get.call_args
        self.assertEqual(args[0], "https://api.search.tinyfish.ai/")
        self.assertEqual(
            kwargs["headers"],
            {"X-API-Key": "tf_test_key", "X-TF-Client-Name": "giga_agent"},
        )
        self.assertEqual(
            kwargs["params"], {"query": "giga agent", "domain_type": "news"}
        )

    async def test_search_rejects_long_query(self):
        engine = TinyfishSearchEngine(connector=TinyfishConnector(api_key="k"))
        await engine.init()
        with self.assertRaisesRegex(ValueError, "2000"):
            await engine._search(["x" * 2001])

    async def test_check_connection_401_hides_key(self):
        request = httpx.Request("GET", "https://api.search.tinyfish.ai/")
        response = httpx.Response(
            401,
            json={
                "error": {
                    "code": "INVALID_API_KEY",
                    "message": "Invalid or expired API key",
                }
            },
            request=request,
        )
        connector = TinyfishConnector(api_key="tf_secret_key")
        with patch(
            "giga_agent.connectors.tinyfish.httpx.AsyncClient",
            return_value=_mock_client(response),
        ):
            with self.assertRaisesRegex(ValueError, "401") as ctx:
                await connector.check_connection()
        self.assertNotIn("tf_secret_key", str(ctx.exception))

    def test_base_url_is_not_configurable(self):
        self.assertNotIn("base_url", TinyfishSearchEngine.model_fields)

    async def test_check_connection_requires_key(self):
        with patch.dict(os.environ, {}, clear=True):
            engine = TinyfishSearchEngine(connector=None)
            with self.assertRaisesRegex(ValueError, "TINYFISH_API_KEY"):
                await engine.check_connection()

    async def test_one_failed_query_keeps_the_batch(self):
        engine = TinyfishSearchEngine(connector=TinyfishConnector(api_key="k"))
        await engine.init()
        request = httpx.Request("GET", "https://api.search.tinyfish.ai/")
        limited = httpx.Response(429, request=request)
        ok = _json_response(
            {"results": [{"title": "A", "url": "https://a.example", "snippet": "a"}]}
        )

        async def fake_get(url, headers, params):
            if params["query"] == "bad":
                return limited
            return ok

        mock_client = _mock_client(None)
        mock_client.get.side_effect = fake_get
        with patch(
            "giga_agent.search_engines.tinyfish.httpx.AsyncClient",
            return_value=mock_client,
        ):
            results = await engine._search(["good", "bad"])
            self.assertEqual(
                results,
                [
                    {
                        "query": "good",
                        "result": {
                            "results": [
                                {
                                    "title": "A",
                                    "url": "https://a.example",
                                    "snippet": "a",
                                }
                            ]
                        },
                    },
                    {"query": "bad", "result": {"results": []}},
                ],
            )
            with self.assertRaises(httpx.HTTPStatusError):
                await engine._search(["bad"])


if __name__ == "__main__":
    unittest.main()
