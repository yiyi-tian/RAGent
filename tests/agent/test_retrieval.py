"""真实检索适配路径与 HTTP 请求错误。"""

import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from rag.services import Embedding, Qdrant, ServiceError
from ragent.__main__ import create_app
from ragent.retrieval import AsyncManualRetriever


class RetrievalTests(unittest.IsolatedAsyncioTestCase):
    async def test_projection_and_empty(self):
        address = "http://127.0.0.1:1"
        retrieve = AsyncManualRetriever(
            Embedding(address, "fixture", "fixture"),
            Qdrant(address, "manual", "fixture", address),
            cache_ttl=0,
        )
        self.addAsyncCleanup(retrieve.close)
        transport = await retrieve.start()
        manual = {
            "source": "ls(1)",
            "chunk_id": "1",
            "text": "正文",
            "score": 1.0,
            "license_file": "/private/path",
        }
        document = {
            "source": "guide.pdf，第2页",
            "chunk_id": "document-1",
            "text": "文档正文",
            "score": 0.8,
            "document_type": "pdf",
            "private_metadata": "不应回传",
        }
        with (
            patch.object(transport, "embed", new=AsyncMock(return_value=[1.0])),
            patch.object(
                transport, "search_manual", new=AsyncMock(side_effect=[[manual], [manual], []])
            ),
            patch.object(
                transport, "search_documents", new=AsyncMock(side_effect=[[], [document], []])
            ),
        ):
            result = await retrieve("查询")
            self.assertNotIn("license_file", result["sources"][0])
            self.assertIn("[1] ls(1)\n正文", result["text"])
            result = await retrieve("文档查询")
            self.assertEqual(len(result["sources"]), 2)
            self.assertNotIn("private_metadata", result["sources"][1])
            self.assertEqual((await retrieve("查询"))["sources"], [])

    async def test_async_cancel_releases_retrieval_slot(self):
        blocked = asyncio.Event()
        release = asyncio.Event()

        async def embed(request):
            payload = await request.json()
            if payload["input"] == ["等待取消"]:
                blocked.set()
                await release.wait()
            return web.json_response({"data": [{"index": 0, "embedding": [1.0]}]})

        app = web.Application()
        app.router.add_post("/embeddings", embed)
        async with TestServer(app) as backend:
            address = str(backend.make_url("/")).rstrip("/")
            embedding = Embedding(address, "fixture", "fixture")
            store = Qdrant(address, "manual", "fixture", address)
            retrieve = AsyncManualRetriever(embedding, store, workers=1)
            transport = await retrieve.start()
            with patch.object(transport, "search_manual", new=AsyncMock(return_value=[])):
                first = asyncio.create_task(retrieve("等待取消"))
                try:
                    await asyncio.wait_for(blocked.wait(), 3)
                    first.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await first
                    result = await asyncio.wait_for(retrieve("取消后继续检索"), 3)
                    self.assertEqual(result["sources"], [])
                finally:
                    release.set()
                    if not first.done():
                        first.cancel()
                        await asyncio.gather(first, return_exceptions=True)
                    await retrieve.close()

    async def test_http_errors(self):
        async def unavailable(query):
            raise ServiceError("受控故障")

        async with TestClient(TestServer(create_app(unavailable))) as client:
            response = await client.post("/agent", data="invalid")
            self.assertEqual(response.status, 400)
            response = await client.post(
                "/agent", json={"request_id": "1", "mode": "rag", "query": "查询"}
            )
            self.assertEqual(response.status, 502)
            self.assertEqual((await response.json())["code"], "UPSTREAM_UNAVAILABLE")
            response = await client.post(
                "/agent", json={"request_id": "2", "mode": "chat", "query": "查询"}
            )
            self.assertEqual(response.status, 200)

    async def test_manual_cache_coalesces_and_expires_without_caching_documents(self):
        address = "http://127.0.0.1:1"
        embedding = Embedding(address, "fixture", "fixture")
        store = Qdrant(address, "manual", "fixture", address)
        with patch.dict("os.environ", {"RAGENT_RETRIEVAL_CACHE_TTL_SECONDS": "60"}):
            retrieve = AsyncManualRetriever(embedding, store, workers=4)
        self.addAsyncCleanup(retrieve.close)
        transport = await retrieve.start()
        embedding_started = asyncio.Event()
        release = asyncio.Event()

        async def embed(query):
            embedding_started.set()
            await release.wait()
            return [1.0]

        search_manual = AsyncMock(return_value=[])
        search_documents = AsyncMock(side_effect=[[], [], [], []])
        with (
            patch.object(transport, "embed", new=AsyncMock(side_effect=embed)) as mock_embed,
            patch.object(transport, "search_manual", new=search_manual),
            patch.object(transport, "search_documents", new=search_documents),
        ):
            first = asyncio.create_task(retrieve("相同查询"))
            try:
                await asyncio.wait_for(embedding_started.wait(), 3)
                second = asyncio.create_task(retrieve("相同查询"))
                release.set()
                await asyncio.wait_for(asyncio.gather(first, second), 3)
            finally:
                release.set()
                await first
            mock_embed.assert_awaited_once_with("相同查询")
            search_manual.assert_awaited_once()
            self.assertEqual(search_documents.await_count, 2)

            await retrieve("不同查询")
            self.assertEqual(mock_embed.await_count, 2)
            with patch("ragent.retrieval.time", wraps=time) as clock:
                clock.monotonic.return_value = time.monotonic() + 61
                await retrieve("相同查询")
            self.assertEqual(mock_embed.await_count, 3)
            self.assertEqual(search_documents.await_count, 4)
