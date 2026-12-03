"""可用临时 Redis 复现跨进程命中和缓存故障回退。"""

import asyncio
import json
import os
import sys
import time
import unittest
import uuid
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from rag.services import Embedding, Qdrant
from ragent.__main__ import create_app
from ragent.retrieval import AsyncManualRetriever


def p95_ms(values):
    index = (len(values) * 95 + 99) // 100 - 1
    return round(sorted(values)[index] * 1000, 2)


async def run_agent(queries):
    address = "http://127.0.0.1:1"
    store = Qdrant(address, "manual_fixture", "fixture", address)
    retrieve = AsyncManualRetriever(Embedding(address, "fixture", "fixture"), store)
    transport = await retrieve.start()

    async def embed(query):
        await asyncio.sleep(0.01)
        return [1.0]

    evidence = {"source": "ls(1)", "chunk_id": "fixture", "text": "证据", "score": 1.0}
    times = []
    retrieval_times = []

    def observe(stage: str, wait: float, value: float):
        if stage == "retrieval":
            retrieval_times.append(value)

    retrieve.observe = observe

    try:
        with (
            patch.object(transport, "embed", new=AsyncMock(side_effect=embed)) as embedding,
            patch.object(
                transport, "search_manual", new=AsyncMock(return_value=[evidence])
            ) as manual,
        ):
            async with TestClient(TestServer(create_app(retrieve))) as client:
                for i, query in enumerate(queries):
                    started = time.monotonic()
                    response = await client.post(
                        "/agent", json={"query": query, "mode": "rag", "request_id": str(i)}
                    )
                    response.raise_for_status()
                    assert (await response.json())["sources"][0]["chunk_id"] == "fixture"
                    times.append(time.monotonic() - started)
            cache = retrieve.shared_cache
            return {
                "embedding": embedding.await_count,
                "manual": manual.await_count,
                "redis": dict(cache.counts) if cache is not None else {},
                "http_p95_ms": p95_ms(times),
                "retrieval_p95_ms": p95_ms(retrieval_times),
            }
    finally:
        await retrieve.close()


@unittest.skipUnless(os.environ.get("RAGENT_TEST_REDIS_URL"), "未配置专项 Redis 实例")
class RedisRetrievalTests(unittest.IsolatedAsyncioTestCase):
    async def test_process_reuses_evidence_and_version_isolates(self):
        version = uuid.uuid4().hex

        async def agent(index_version, ttl="60"):
            env = dict(
                os.environ,
                RAGENT_RETRIEVAL_REDIS_URL=os.environ["RAGENT_TEST_REDIS_URL"],
                RAGENT_RETRIEVAL_REDIS_INDEX_VERSION=index_version,
                RAGENT_RETRIEVAL_CACHE_TTL_SECONDS=ttl,
            )
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                __file__,
                "process",
                '["测试问题"]',
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            output, error = await process.communicate()
            self.assertEqual(process.returncode, 0, error.decode())
            return json.loads(output)

        first = await agent(version)
        self.assertEqual((first["embedding"], first["manual"]), (1, 1))
        second = await agent(version)
        self.assertEqual(
            (second["embedding"], second["manual"], second["redis"]), (0, 0, {"hit": 1})
        )
        self.assertEqual((await agent(version + "-next"))["embedding"], 1)
        self.assertEqual((await agent(version, ttl="0"))["redis"], {})

    async def test_ttl_invalid_record_and_connection_failure(self):
        from ragent.retrieval_cache import SharedManualCache

        url = os.environ["RAGENT_TEST_REDIS_URL"]
        cache = SharedManualCache(url, (uuid.uuid4().hex,), 60, 1)
        self.addAsyncCleanup(cache.close)
        key = cache.key("问题")
        await cache.client.set(key, b"[[1], []]", px=750)
        entry = await cache.read(key, 1)
        assert entry is not None
        self.assertLessEqual(entry[0] - time.monotonic(), 0.75)
        await asyncio.sleep(0.8)
        self.assertIsNone(await cache.read(key, 1))
        await cache.client.set(key, b"[[1, 2], []]", ex=5)
        self.assertIsNone(await cache.read(key, 1))
        self.assertEqual(cache.counts["error"], 1)

        with patch.dict(
            os.environ,
            {
                "RAGENT_RETRIEVAL_REDIS_URL": "redis://127.0.0.1:1/0",
                "RAGENT_RETRIEVAL_REDIS_INDEX_VERSION": "fixture",
                "RAGENT_RETRIEVAL_CACHE_TTL_SECONDS": "60",
            },
        ):
            fallback = await run_agent(["同一问题", "同一问题"])
        self.assertEqual((fallback["embedding"], fallback["manual"]), (1, 1))
        self.assertEqual(fallback["redis"]["error"], 2)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "process":
        print(json.dumps(asyncio.run(run_agent(json.loads(sys.argv[2])))))
    else:
        unittest.main()
