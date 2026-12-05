import asyncio
from collections import deque
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from redis.exceptions import ConnectionError

from rag.document_store import DocumentStore
from rag.services import Embedding
from ragent.retrieval import AsyncDocumentRetriever


class RetrievalCacheTests(unittest.IsolatedAsyncioTestCase):
    def retriever(self, port: int = 6333):
        endpoint = "https://embedding.example"
        embedding = Embedding(endpoint, "test-model", "mock")
        documents = DocumentStore(f"http://127.0.0.1:{port}", "docs", "test-model", endpoint)
        return AsyncDocumentRetriever(embedding, documents)

    async def test_two_nodes_share_and_local_generation_change_disables_cache(self):
        env = {
            "RAGENT_RETRIEVAL_REDIS_URL": "redis://localhost/15",
            "RAGENT_RETRIEVAL_REDIS_INDEX_VERSION": "unit-test",
        }
        records = {}
        clients: list[AsyncMock] = []
        transports: list[AsyncMock] = []
        query = "如何查看隐藏文件？"
        timings = deque()
        with patch.dict(os.environ, env):
            first = self.retriever()
            second = self.retriever(6334)
        self.addAsyncCleanup(first.close)
        self.addAsyncCleanup(second.close)
        for index, retriever in enumerate((first, second)):
            self.assertIsNotNone(retriever.cache)
            cache = retriever.cache
            assert cache is not None
            await cache.close()
            client = AsyncMock()
            clients.append(client)
            cache.client = client
            client.get.side_effect = records.get

            async def save(key, value, *, ex):
                self.assertEqual(ex, 60)
                records[key] = value

            client.set.side_effect = save
            retriever.observe = lambda stage, *_: timings.append(stage)
            store = SimpleNamespace(url=f"local-{index}")
            transport = AsyncMock()
            transports.append(transport)
            transport.current.return_value = (store, {})
            transport.search_documents.return_value = [{
                "source": "guide.pdf",
                "chunk_id": "chunk-1",
                "text": "ls -a lists hidden files",
                "score": 0.8,
                "source_path": "guide.pdf",
                "document_type": "pdf",
                "page": 5,
            }]
            with (
                patch("ragent.retrieval.AsyncSearch", return_value=transport),
                patch("ragent.retrieval.aiohttp.ClientSession", return_value=transport.session),
            ):
                await retriever.start()

        first_result = await first(query)
        second_result = await second(query)
        self.assertEqual(first_result, second_result)
        self.assertEqual(second_result["sources"][0]["citation_location"], "guide.pdf，第5页")
        transports[1].embed.assert_not_awaited()
        self.assertIn("retrieval_redis_hit", timings)

        transports[1].current.return_value = (SimpleNamespace(url="updated"), {})
        await second(query)
        transports[1].embed.assert_awaited_once()
        self.assertIsNone(second.cache_generation)
        clients[1].get.assert_awaited_once()
        clients[1].set.assert_not_awaited()

        assert first.cache is not None
        key = first.cache.key(query)
        records[key] = b'{"text": "invalid"}'
        self.assertEqual(await first(query), first_result)
        clients[0].get.side_effect = ConnectionError("test")
        clients[0].set.side_effect = ConnectionError("test")
        self.assertEqual(await first(query), first_result)
        self.assertIn("retrieval_redis_error", timings)

        async def delayed(_key):
            await asyncio.sleep(1)

        clients[0].get.side_effect = delayed
        transports[0].search_documents.return_value = []
        self.assertTrue((await first(query))["no_match"])
        self.assertEqual(clients[0].set.await_count, 3)

    def test_disabled_without_url(self):
        with patch.dict(os.environ, {"RAGENT_RETRIEVAL_REDIS_URL": ""}):
            self.assertIsNone(self.retriever().cache)
