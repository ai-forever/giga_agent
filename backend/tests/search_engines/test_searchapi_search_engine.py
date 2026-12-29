import asyncio
import json
import os
import types
import unittest
import uuid
from unittest.mock import patch

import httpx
from pydantic import ValidationError

import giga_agent.connectors  # noqa: F401
import giga_agent.search_engines  # noqa: F401
from giga_agent.connectors.registry import ConnectorRegistry
from giga_agent.connectors.searchapi import SearchApiConnector
from giga_agent.core.agent.cli_conf import CliRuntimeConf
from giga_agent.core.agent.runtime_resolver import CliRuntimeResolver
from giga_agent.models.users import UserShort
from giga_agent.search_engines.registry import SearchEngineRegistry
from giga_agent.search_engines.searchapi import SearchApiError, SearchApiSearchEngine
from giga_agent.search_engines.tool import search

KEY = "sa-test-key"
IMAGE = "data:image/png;base64,iVBORw0KGgo="
GOTO = "https://www.google.com/goto?url=CAESbwHEIk"
SUCCESS = {"search_metadata": {"status": "Success"}}
ROW = {
    "position": 1,
    "title": "GigaAgent Docs",
    "link": "https://example.com/giga",
    "domain": "example.com",
    "snippet": "Universal AI agent framework.",
    "date": "Dec 1, 2026",
    "favicon": IMAGE,
    "thumbnail": IMAGE,
    "rich_snippet": {"images": [IMAGE]},
}

_AsyncClient = httpx.AsyncClient


def _transport(handler):
    """Send every httpx.AsyncClient request to ``handler`` instead of the network."""
    return patch(
        "httpx.AsyncClient",
        lambda **kwargs: _AsyncClient(transport=httpx.MockTransport(handler), **kwargs),
    )


def _payload(*rows, **extra):
    return {**SUCCESS, "organic_results": list(rows), **extra}


class SearchApiConnectorTests(unittest.IsolatedAsyncioTestCase):
    async def test_validate_settings(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "SEARCHAPI_API_KEY"):
                await SearchApiConnector.validate_settings({})
            validated = await SearchApiConnector.validate_settings(
                {"api_key": f" {KEY} "}
            )
            self.assertEqual(validated["api_key"], KEY)

        with patch.dict(os.environ, {"SEARCHAPI_API_KEY": "env"}, clear=True):
            self.assertNotIn(
                "api_key", await SearchApiConnector.validate_settings({"api_key": ""})
            )

    async def test_key_invalid_in_a_header_is_not_echoed(self):
        for bad in ("ключ-secret", "secret\nkey"):
            with self.assertRaises(ValueError) as ctx:
                SearchApiConnector(api_key=bad).get_connection_kwargs()
            self.assertNotIn("secret", repr(ctx.exception))

    async def test_check_connection_reads_the_account_without_searching(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, json={"account": {}})

        with _transport(handler):
            self.assertTrue(await SearchApiConnector(api_key=KEY).check_connection())

        self.assertEqual(
            [str(r.url) for r in requests], ["https://www.searchapi.io/api/v1/me"]
        )
        self.assertEqual(requests[0].headers["Authorization"], f"Bearer {KEY}")

    async def test_check_connection_reports_401_without_the_key(self):
        with _transport(lambda request: httpx.Response(401)):
            with self.assertRaisesRegex(ValueError, "401") as ctx:
                await SearchApiConnector(api_key=KEY).check_connection()
        self.assertNotIn(KEY, repr(ctx.exception))


class SearchApiSearchEngineTests(unittest.IsolatedAsyncioTestCase):
    async def _search(self, handler, queries=("q",), **settings):
        engine = SearchApiSearchEngine(
            connector=SearchApiConnector(api_key=KEY), **settings
        )
        await engine.init()
        with _transport(handler):
            return await engine.search(list(queries))

    async def _results(self, payload, **settings):
        entries = await self._search(
            lambda request: httpx.Response(200, json=payload), **settings
        )
        return entries[0]["result"]["results"]

    def test_registered(self):
        self.assertIs(ConnectorRegistry.get("searchapi"), SearchApiConnector)
        self.assertIs(SearchEngineRegistry.get("searchapi"), SearchApiSearchEngine)

    async def test_key_comes_from_connector_then_env(self):
        with patch.dict(os.environ, {"SEARCHAPI_API_KEY": "env"}, clear=True):
            for connector, expected in (
                (SearchApiConnector(api_key=KEY), KEY),
                (SearchApiConnector(), "env"),
                (None, "env"),
            ):
                engine = SearchApiSearchEngine(connector=connector)
                self.assertTrue(await engine.check_connection())
                self.assertEqual(engine._api_key, expected)

        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "SEARCHAPI_API_KEY"):
                await SearchApiSearchEngine().check_connection()

    async def test_settings_reach_the_request(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, json=_payload(ROW))

        await self._search(handler, [" q "], gl="ru", hl="ru")
        await self._search(handler, ["q"], gl="", hl=None)

        self.assertEqual(
            [dict(r.url.params) for r in requests],
            [
                {"engine": "google", "q": "q", "gl": "ru", "hl": "ru"},
                {"engine": "google", "q": "q"},
            ],
        )
        self.assertEqual(requests[0].url.path, "/api/v1/search")
        self.assertEqual(requests[0].headers["Authorization"], f"Bearer {KEY}")

    async def test_max_results(self):
        rows = [{**ROW, "link": f"https://example.com/{i}"} for i in range(8)]
        self.assertEqual(len(await self._results(_payload(*rows))), 5)
        self.assertEqual(len(await self._results(_payload(*rows), max_results=2)), 2)
        with self.assertRaises(ValidationError):
            await SearchApiSearchEngine.validate_settings({"max_results": 11})

    async def test_maps_text_fields_and_drops_images(self):
        results = await self._results(_payload(ROW, inline_images=[{"image": IMAGE}]))
        self.assertEqual(
            results,
            [
                {
                    "title": "GigaAgent Docs",
                    "url": "https://example.com/giga",
                    "snippet": "Universal AI agent framework.",
                    "published_at": "Dec 1, 2026",
                }
            ],
        )

    async def test_google_redirect_shows_the_site_in_the_title(self):
        results = await self._results(
            _payload(
                {"title": "Borscht", "link": GOTO, "domain": "example.com"},
                {"title": "Heat pumps", "link": GOTO, "source": "Quora"},
                {"title": "No site", "link": GOTO},
                {"link": "https://example.com/untitled", "domain": "example.com"},
                {"title": "No link"},
                "odd row",
            )
        )
        self.assertEqual(
            [(item["title"], item["url"]) for item in results],
            [
                ("Borscht (example.com)", GOTO),
                ("Heat pumps (Quora)", GOTO),
                ("No site", GOTO),
                ("https://example.com/untitled", "https://example.com/untitled"),
            ],
        )

    async def test_empty_result_pages(self):
        for payload in (
            {**SUCCESS, "error": "Google didn't return any results."},
            {**SUCCESS, "organic_results": []},
            SUCCESS,
        ):
            with self.subTest(payload=payload):
                self.assertEqual(await self._results(payload), [])

    async def test_failures_are_not_empty_results(self):
        def timeout(request):
            raise httpx.ReadTimeout("slow", request=request)

        def offline(request):
            raise httpx.ConnectError("down", request=request)

        def answer(status, **kwargs):
            return lambda request: httpx.Response(status, **kwargs)

        cases = {
            "HTTP 400.*gl and hl": answer(400, json={"error": KEY}),
            "HTTP 401.*SEARCHAPI_API_KEY": answer(401, json={"error": KEY}),
            "HTTP 429.*limit": answer(429, json={"error": KEY}),
            r"HTTP 503\)$": answer(503, text=KEY),
            "timed out": timeout,
            "ConnectError": offline,
            "search error": answer(200, json={**_payload(ROW), "error": KEY}),
            "did not complete": answer(
                200, json={"error": "Google didn't return any results."}
            ),
            "did not complete the search": answer(
                200, json={**_payload(ROW), "search_metadata": {"status": "Error"}}
            ),
            r"did not complete the search \(HTTP 200\)": answer(200, text="<html>"),
            "malformed": answer(200, json=_payload({"title": "No link"})),
        }
        for message, handler in cases.items():
            with self.subTest(message=message):
                with self.assertRaisesRegex(SearchApiError, message) as ctx:
                    await self._search(handler)
                self.assertNotIn(KEY, repr(ctx.exception))

    async def test_timeout_covers_the_whole_request(self):
        async def slow(request):
            await asyncio.sleep(5)

        with patch("giga_agent.search_engines.searchapi.SEARCHAPI_TIMEOUT_S", 0.01):
            with self.assertRaisesRegex(SearchApiError, "timed out"):
                await self._search(slow)

    async def test_one_failed_query_keeps_the_others(self):
        def handler(request):
            if request.url.params["q"] == "bad":
                return httpx.Response(429)
            return httpx.Response(200, json=_payload(ROW))

        good, bad = await self._search(handler, ["good", "bad"])

        self.assertEqual(good["query"], "good")
        self.assertEqual(len(good["result"]["results"]), 1)
        self.assertEqual(bad["query"], "bad")
        self.assertIn("HTTP 429", bad["result"]["error"])

    async def test_search_tool_with_cli_config(self):
        conf = CliRuntimeConf.model_validate(
            {
                "llm": {
                    "connector": {"__type": "openai", "api_key": "sk-x"},
                    "__type": "openai",
                    "model_id": "gpt-4o",
                },
                "search_engine": {
                    "__type": "searchapi",
                    "connector": {"__type": "searchapi"},
                    "max_results": 1,
                },
            }
        )
        user = UserShort(
            id=uuid.uuid4(), email="cli@example.com", is_active=True, is_superuser=True
        )
        with (
            patch.dict(os.environ, {"SEARCHAPI_API_KEY": KEY}),
            patch(
                "giga_agent.core.agent.runtime_resolver.RuntimeResolver.from_config",
                return_value=CliRuntimeResolver(user, conf),
            ),
            _transport(lambda request: httpx.Response(200, json=_payload(ROW, ROW))),
        ):
            entries = await search.coroutine(
                queries=["one", "two"], runtime=types.SimpleNamespace(config={})
            )

        text = json.dumps(entries)
        self.assertEqual([entry["query"] for entry in entries], ["one", "two"])
        self.assertEqual(text.count("https://example.com/giga"), 2)
        self.assertNotIn("data:image", text)


if __name__ == "__main__":
    unittest.main()
