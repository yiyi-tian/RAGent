"""请求截止时间、异步取消及非付费就绪检查。"""

import asyncio
import time
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from rag.runtime import REQUEST_STATE, RequestExpired, RequestState, remaining_timeout
from rag.services import Embedding, Qdrant, ServiceError, request_json
from ragent.__main__ import create_app
from ragent.agent import answer
from ragent.retrieval import AsyncManualRetriever


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_rejects_wrong_dimension_before_first_query(self):
        store = Qdrant(
            "http://127.0.0.1:6333", "fixture", "text-embedding-v4", "https://embedding.example"
        )
        vectors = {"size": 512, "distance": "Cosine"}
        metadata = {
            "ragent_embedding_model": store.model,
            "ragent_embedding_endpoint_sha256": store.embedding_identity,
        }
        info = {"result": {"config": {"params": {"vectors": vectors}, "metadata": metadata}}}
        with patch.object(store, "_call", return_value=info):
            with self.assertRaises(ServiceError):
                store.check_ready()
            vectors["size"] = 1024
            store.check_ready()
            metadata["ragent_embedding_model"] = "other-model"
            with self.assertRaises(ServiceError):
                store.check_ready()

    async def test_deadline_and_cancel_before_http(self):
        state = RequestState(time.monotonic() + 0.05)
        token = REQUEST_STATE.set(state)
        try:
            self.assertLessEqual(remaining_timeout(20), 0.05)
            state.cancelled.set()
            with patch("rag.services.http_opener") as opener:
                with self.assertRaises(RequestExpired):
                    request_json("GET", "http://127.0.0.1:9")
                opener.assert_not_called()
        finally:
            REQUEST_STATE.reset(token)

    async def test_running_retrieval_cannot_start_next_call_after_cancel(self):
        started = asyncio.Event()
        release = asyncio.Event()
        address = "http://127.0.0.1:1"

        async def embed(query):
            self.assertIsNotNone(REQUEST_STATE.get())
            started.set()
            await release.wait()
            return [1.0]

        retrieve = AsyncManualRetriever(
            Embedding(address, "fixture", "fixture"),
            Qdrant(address, "manual", "fixture", address),
            workers=1,
            cache_ttl=0,
            embed_query=embed,
        )
        self.addAsyncCleanup(retrieve.close)
        transport = await retrieve.start()
        with patch.object(transport, "search_manual", new=AsyncMock()) as search:
            task = asyncio.create_task(answer("问题", "rag", retriever=retrieve, timeout=2))
            try:
                await asyncio.wait_for(started.wait(), 2)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                search.assert_not_awaited()
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def test_health_stays_live_and_readiness_recovers(self):
        class Dependency:
            failing = True

            async def check_ready(self):
                if self.failing:
                    raise ServiceError("受控依赖不可用")

        dependency = Dependency()
        async with TestClient(TestServer(create_app(dependency))) as client:
            response = await client.get("/health")
            self.assertEqual(response.status, 200)
            self.assertTrue((await response.json())["alive"])
            response = await client.get("/ready")
            self.assertEqual(response.status, 503)
            self.assertFalse((await response.json())["cloud_checked"])
            dependency.failing = False
            response = await client.get("/ready")
            self.assertEqual(response.status, 200)
            self.assertTrue((await response.json())["ready"])
