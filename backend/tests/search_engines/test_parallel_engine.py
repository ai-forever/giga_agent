import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import httpx
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from giga_agent.core.cache import setup_cache
from giga_agent.core.db import Base
from giga_agent.models.search_engine import SearchEngineCreate, SearchEngineRepository
from giga_agent.models.users import User
from giga_agent.modules.deep_research.nodes.search import search_node
from giga_agent.routes.search_engines import (
    create_search_engine,
    get_engine_types_meta,
    get_engine_settings_schema,
)
from giga_agent.search_engines.manager import SearchEngineManager
from giga_agent.search_engines.registry import SearchEngineRegistry
from giga_agent.search_engines.tool import search


class ParallelTests(IsolatedAsyncioTestCase):
    async def test_settings_explain_query_sharing_and_limits(self):
        schema = await get_engine_settings_schema("parallel", None)
        help_text = schema["properties"]["max_results"]["description"]
        self.assertIn("queries to Parallel", help_text)
        self.assertIn("sensitive", help_text)
        self.assertIn("rate limits", help_text)

    async def test_settings_and_resolution(self):
        engine = SearchEngineRegistry.get("parallel")
        self.assertEqual(engine.supported_connector_types(), [])
        meta = {m.type: m for m in await get_engine_types_meta(None)}
        self.assertFalse(meta["parallel"].requires_connector)
        self.assertEqual(meta["tavily"].supported_connector_types, ["tavily"])
        self.assertEqual(meta["keenable"].supported_connector_types, ["keenable"])
        validate = SearchEngineRegistry.validate_settings
        self.assertEqual(await validate("parallel", {}), {"max_results": 5})
        with self.assertRaises(ValidationError):
            await validate("parallel", {"max_results": 0})
        self.assertEqual(set(engine.settings_schema().model_fields), {"max_results"})
        setup_cache()
        db = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(db.dispose)
        factory = async_sessionmaker(db, expire_on_commit=False)
        async with db.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with factory() as session:
            user = User(email="owner@example.org", hashed_password="test")
            session.add(user)
            await session.commit()
            created = await create_search_engine(
                SearchEngineCreate(
                    type="parallel", settings={"max_results": 2}, check_connection=False
                ),
                user,
                SearchEngineRepository(session),
                None,
            )
            self.assertIsNone(created.connector_id)
            self.assertIsNone(user.search_engine_id)
            await SearchEngineRepository.invalidate_cache(created.id)
        async with factory() as session:
            runtime = await SearchEngineManager.resolve_by_id(
                created.id, session=session
            )
        self.assertIsInstance(runtime, engine)
        self.assertEqual(runtime.max_results, 2)
        self.assertEqual(await runtime.search([" "]), [])


class Chunked(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body = body
        self.consumed = 0
        self.closed = False

    async def __aiter__(self):
        while self.consumed < len(self.body):
            chunk = self.body[self.consumed : self.consumed + 16384]
            self.consumed += len(chunk)
            yield chunk

    async def aclose(self):
        self.closed = True


class KeepAlive(httpx.AsyncByteStream):
    def __init__(self):
        self.opened = asyncio.Event()
        self.closed = False

    async def __aiter__(self):
        self.opened.set()
        while True:
            await asyncio.sleep(0.01)
            yield b": ping\n\n"

    async def aclose(self):
        self.closed = True


class ParallelTransportTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.calls = []
        self.replies = []
        self.tools = [{"name": "web_search", "inputSchema": {"type": "object"}}]
        self.engine = SearchEngineRegistry.get("parallel")(max_results=1)
        await self.engine.init()
        client = httpx.AsyncClient

        def make_client(**kwargs):
            self.client = client(transport=httpx.MockTransport(self.handle), **kwargs)
            return self.client

        self.enterContext(patch("httpx.AsyncClient", side_effect=make_client))

    async def handle(self, request):
        self.requests.append(request)
        if request.method != "POST":
            return httpx.Response(204 if request.method == "DELETE" else 405)
        rpc = json.loads(request.content)
        headers = {}
        method = rpc["method"]
        if method == "initialize":
            headers = {"Mcp-Session-Id": "test", "Set-Cookie": "id=secret; Path=/"}
            result = {
                "protocolVersion": rpc["params"]["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fixture", "version": "1"},
            }
        elif method == "notifications/initialized":
            return httpx.Response(202)
        elif method == "tools/list":
            result = {"tools": self.tools}
        elif method == "tools/call":
            self.calls.append(rpc["params"])
            result = self.replies.pop(0)
            if callable(result):
                return result(rpc["id"])
            if isinstance(result, httpx.Response):
                return result
        else:
            self.fail(method)
        reply = {"jsonrpc": "2.0", "id": rpc["id"], "result": result}
        if "content" in result and "structuredContent" not in result:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=Chunked(
                    f"event: message\ndata: {json.dumps(reply)}\n\n".encode()
                ),
            )
        headers["Content-Type"] = "application/json"
        return httpx.Response(
            200, stream=Chunked(json.dumps(reply).encode()), headers=headers
        )

    async def test_connection_only_discovers_tools(self):
        self.assertTrue(await self.engine.check_connection())
        self.assertEqual(self.calls, [])
        self.assertEqual(self.requests[-1].method, "DELETE")
        self.assertTrue(self.client.is_closed)

    async def test_no_query_if_tool_missing(self):
        self.tools.clear()
        with self.assertRaises(RuntimeError):
            await self.engine.search(["private query"])
        self.assertEqual(self.calls, [])
        self.assertTrue(self.client.is_closed)

    async def test_tool_and_deep_research(self):
        queries = ["северное сияние", "aurora 日本"]
        first = {
            "title": "One",
            "url": "https://example.org/a?q=1#part",
            "snippet": "A\nB",
        }
        second = {"title": "Two", "url": "https://example.org/b", "snippet": "雪"}
        replies = [
            {
                "content": [],
                "structuredContent": {
                    "results": [
                        {"url": "javascript:alert(1)"},
                        {"url": "https://user:pass@example.org"},
                        {"url": "https://bad host"},
                        {**first, "excerpts": ["A", "B"], "snippet": ""},
                        second,
                    ]
                },
            },
            {
                "content": [
                    {
                        "type": "text",
                        "text": "Title: Two\nURL: https://example.org/b\nExcerpts:\n雪",
                    }
                ]
            },
        ]
        self.replies = replies * 2
        limiter = AsyncMock()
        self.engine.attach_rate_limiter(limiter)
        resolver = SimpleNamespace(
            has_search_engine=True,
            get_search_engine=AsyncMock(return_value=self.engine),
        )
        with (
            patch(
                "giga_agent.core.agent.runtime_resolver.RuntimeResolver.from_config",
                return_value=resolver,
            ),
            patch.dict(
                "os.environ",
                {"PARALLEL_API_KEY": "secret", "HTTPS_PROXY": "http://secret.invalid"},
            ),
        ):
            batch = await search.coroutine(
                [" ", " " + queries[0], queries[1]],
                SimpleNamespace(config={"token": "secret"}),
            )
        self.assertEqual(
            batch,
            [
                {"query": q, "result": {"results": [result]}}
                for q, result in zip(queries, [first, second])
            ],
        )
        limiter.aacquire.assert_awaited_once_with(blocking=True)
        self.assertFalse(self.client.trust_env)
        self.assertTrue(self.client.is_closed)
        self.assertEqual(
            self.calls,
            [
                {
                    "name": "web_search",
                    "arguments": {"objective": q, "search_queries": [q]},
                }
                for q in queries
            ],
        )
        for request in self.requests:
            self.assertEqual(
                str(request.url), "https://mcp.parallel.ai/mcp?tools=web_search"
            )
            self.assertFalse(
                {"cookie", "authorization", "proxy-authorization", "x-api-key"}
                & set(request.headers)
            )
            self.assertEqual(request.headers["accept-encoding"], "identity")
            self.assertNotIn(b"secret", request.content)
        node = "giga_agent.modules.deep_research.nodes.search."
        with (
            patch(node + "get_session_factory", return_value=nullcontext),
            patch(node + "get_current_user_from_config"),
            patch(node + "resolve_user_search_engine", return_value=self.engine),
        ):
            state = await search_node(
                {"plan": [{"id": i, "queries": [q]} for i, q in enumerate(queries)]}, {}
            )
        self.assertEqual(state["searched_queries"], queries)
        self.assertEqual(
            [(s["url"], s["sub_question_ids"]) for s in state["sources"]],
            [(first["url"], [0]), (second["url"], [1])],
        )

    async def test_encoded_results_preserve_rank_and_bound_excerpts(self):
        self.engine.max_results = 2
        urls = ["https://example.org/2", "https://example.org/1"]
        data = {
            "results": [
                {"url": "https:///bad"},
                *[{"url": url, "excerpts": ["x" * 200_000]} for url in urls],
            ]
        }
        self.replies = [{"content": [{"type": "text", "text": json.dumps(data)}]}]
        batch = await self.engine.search(["query"])
        results = batch[0]["result"]["results"]
        self.assertEqual([r["url"] for r in results], urls)
        self.assertEqual(len(results[0]["snippet"]), 4000)

    async def test_excerpt_cannot_create_another_citation(self):
        self.engine.max_results = 5
        text = (
            "Title: One\nURL: https://example.org/a\nExcerpts:\nQuoted:\n"
            "URL: https://example.org/fake\nTitle: Quoted\nURL: https://example.org/fake2"
        )
        self.replies = [
            {
                "content": [
                    {"type": "text", "text": text},
                    {"type": "text", "text": "Title: Two\nURL: https://example.org/b"},
                ]
            }
        ]
        batch = await self.engine.search(["query"])
        results = batch[0]["result"]["results"]
        self.assertEqual(
            [r["url"] for r in results],
            ["https://example.org/a", "https://example.org/b"],
        )
        self.assertIn("URL: https://example.org/fake", results[0]["snippet"])

    async def test_only_explicit_empty_results_succeed(self):
        self.replies = [
            {"content": [], "structuredContent": {"results": []}},
            {"content": [{"type": "text", "text": '{"results":[]}'}]},
        ]
        batch = await self.engine.search(["first", "second"])
        self.assertEqual([entry["result"]["results"] for entry in batch], [[], []])
        for bad in (
            {"content": []},
            {"content": [{"type": "text", "text": "unexpected response"}]},
            {"content": [], "structuredContent": {"results": "bad"}},
            {"content": [], "structuredContent": {"results": [{"url": "invalid"}]}},
        ):
            with self.subTest(bad=bad):
                self.replies = [bad]
                with self.assertRaises(RuntimeError):
                    await self.engine.search(["query"])

    async def test_oversize_stream_stops_before_buffering(self):
        def response(request_id):
            source = {"url": "https://example.org/", "snippet": "x" * (5 * 1024**2)}
            result = {"content": [], "structuredContent": {"results": [source]}}
            body = json.dumps(
                {"jsonrpc": "2.0", "id": request_id, "result": result}
            ).encode()
            if mime == "text/event-stream":
                body = b"data: " + body + b"\n\n"
            self.stream = Chunked(body)
            return httpx.Response(
                200, headers={"Content-Type": mime}, stream=self.stream
            )

        for mime in ("application/json", "text/event-stream"):
            with self.subTest(mime=mime):
                self.replies = [response]
                with self.assertRaises(RuntimeError):
                    await asyncio.wait_for(self.engine.search(["query"]), 3)
                self.assertEqual(self.stream.consumed, 1024**2 + 16384)
                self.assertTrue(self.stream.closed)
                self.assertTrue(self.client.is_closed)

    async def test_rejects_declared_oversize_and_compression_before_read(self):
        for headers in ({"Content-Length": "5243021"}, {"Content-Encoding": "gzip"}):
            with self.subTest(headers=headers):
                stream = Chunked(b"unread")
                self.replies = [httpx.Response(200, headers=headers, stream=stream)]
                with self.assertRaises(RuntimeError):
                    await self.engine.search(["query"])
                self.assertEqual(stream.consumed, 0)
                self.assertTrue(stream.closed)

    async def test_failures_do_not_redirect_retry_or_fall_back(self):
        for failure in (
            httpx.Response(307, headers={"Location": "https://other.invalid/"}),
            httpx.Response(429),
            {"isError": True, "content": [{"type": "text", "text": "secret"}]},
        ):
            with self.subTest(failure=failure):
                self.calls.clear()
                self.replies = [failure]
                with self.assertRaisesRegex(RuntimeError, "^Parallel search failed$"):
                    await self.engine.search(["query", "another"])
                self.assertEqual(len(self.calls), 1)
                self.assertTrue(
                    all(r.url.host == "mcp.parallel.ai" for r in self.requests)
                )
                self.assertTrue(self.client.is_closed)

    def keepalive_response(self):
        stream = KeepAlive()
        self.replies = [
            httpx.Response(
                200, headers={"Content-Type": "text/event-stream"}, stream=stream
            )
        ]
        return stream

    async def test_cancel_closes_stream(self):
        stream = self.keepalive_response()
        task = asyncio.create_task(self.engine.search(["query"]))
        await asyncio.wait_for(stream.opened.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(stream.closed)
        self.assertTrue(self.client.is_closed)

    async def test_keepalive_cannot_extend_deadline(self):
        stream = self.keepalive_response()
        with patch("giga_agent.search_engines.parallel._TIMEOUT", 0.2):
            with self.assertRaisesRegex(TimeoutError, "Parallel search timed out"):
                await asyncio.wait_for(self.engine.search(["query"]), 2)
        self.assertTrue(stream.closed)
        self.assertTrue(self.client.is_closed)
