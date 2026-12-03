"""在线异步检索。"""

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
import os
import time
from typing import Any
from weakref import WeakValueDictionary

import aiohttp

from rag.async_search import AsyncSearch
from rag.search import bound_joint_evidence, validate_query
from rag.document_store import DocumentStore, configured_document_store
from rag.services import Embedding, Qdrant, configured_services

from .retrieval_cache import SharedManualCache


class AsyncManualRetriever:
    """在线 HTTP 连接池由服务进程持有，检索名额覆盖单次完整检索。"""

    def __init__(
        self,
        embedding: Embedding,
        store: Qdrant,
        workers: int | None = None,
        documents: DocumentStore | None = None,
        *,
        cache_ttl: int | None = None,
        embed_query: Callable[[str], Awaitable[list[float]]] | None = None,
    ):
        if workers is None:
            workers = int(os.environ.get("RAGENT_RETRIEVAL_WORKERS", "8"))
        if not 1 <= workers <= 64:
            raise ValueError("检索并发须在 1 至 64 之间")
        if cache_ttl is None:
            cache_ttl = int(os.environ.get("RAGENT_RETRIEVAL_CACHE_TTL_SECONDS", "60"))
        if not 0 <= cache_ttl <= 600:
            raise ValueError("检索缓存时限须在 0 至 600 秒之间")
        self.embedding = embedding
        self.embed_query = embed_query
        self.store = store
        self.documents = documents
        self.workers = workers
        self.slots = asyncio.Semaphore(workers)
        self.start_lock = asyncio.Lock()
        self.transport: AsyncSearch | None = None
        self.observe: Callable[[str, float, float], None] | None = None
        self.before_embedding: Callable[[], Awaitable[None]] | None = None
        self.cache_ttl = cache_ttl
        self.shared_cache = SharedManualCache.configured(store, cache_ttl, workers)
        self.manual_cache: OrderedDict[str, tuple[float, list[float], list[dict[str, Any]]]] = (
            OrderedDict()
        )
        # 等待或执行手册检索的协程持有锁，最后一个离开时自动释放。
        self.cache_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def start(self) -> AsyncSearch:
        async with self.start_lock:
            if self.transport is not None:
                return self.transport
            session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=self.workers),
                headers={"Accept-Encoding": "identity"},
                auto_decompress=False,
            )
            try:
                transport = AsyncSearch(session, self.embedding, self.store, self.documents)
                await transport.prepare_index()
            except BaseException:
                await session.close()
                raise
            self.transport = transport
            return transport

    async def load_manual_evidence(self, transport: AsyncSearch, query: str):
        if self.before_embedding is not None:
            await self.before_embedding()
        if self.embed_query is None:
            vector = await transport.embed(query)
        else:
            vector = await self.embed_query(query)
        return vector, await transport.search_manual(vector, 5)

    async def manual_evidence(self, transport: AsyncSearch, query: str):
        if not self.cache_ttl:
            return await self.load_manual_evidence(transport, query)
        lock = self.cache_locks.get(query)
        if lock is None:
            lock = asyncio.Lock()
            self.cache_locks[query] = lock
        async with lock:
            cached = self.manual_cache.get(query)
            if cached is not None:
                expires, vector, matches = cached
                if expires > time.monotonic():
                    self.manual_cache.move_to_end(query)
                    if self.observe is not None:
                        self.observe("retrieval_cache_hit", 0, 0)
                    return vector, matches
                del self.manual_cache[query]
            shared = self.shared_cache
            entry = None
            if shared is not None:
                verified = self.store.verified_collection
                shared.observe = self.observe
                entry = await shared.read(shared.key(query), verified[-1] if verified else None)
            if entry is None:
                vector, matches = await self.load_manual_evidence(transport, query)
                entry = (time.monotonic() + self.cache_ttl, vector, matches)
                if shared is not None:
                    await shared.write(shared.key(query), vector, matches)
            self.manual_cache[query] = entry
            if len(self.manual_cache) > 128:
                self.manual_cache.popitem(last=False)
            return entry[1], entry[2]

    async def __call__(self, query: str) -> dict:
        validate_query(query)
        transport = await self.start()
        queued = time.monotonic()
        try:
            async with self.slots:
                started = time.monotonic()
                if self.observe is not None:
                    self.observe("retrieval_wait", 0, started - queued)
                try:
                    transport.observe = self.observe
                    vector, manual_matches = await self.manual_evidence(transport, query)
                    # 用户文档别名可在线切换，每次都读取当前代际。
                    document_matches = await transport.search_documents(vector, 5)
                    matches = manual_matches + document_matches
                    return format_matches(bound_joint_evidence(matches))
                finally:
                    if self.observe is not None:
                        self.observe("retrieval_execute", 0, time.monotonic() - started)
        finally:
            if self.observe is not None:
                self.observe("retrieval", 0, time.monotonic() - queued)

    async def check_ready(self):
        transport = await self.start()
        await transport.check_ready()

    async def close(self):
        try:
            if self.transport is not None:
                await self.transport.session.close()
        finally:
            self.manual_cache.clear()
            if self.shared_cache is not None:
                await self.shared_cache.close()


def create_retriever() -> AsyncManualRetriever:
    embedding, store = configured_services()
    documents = configured_document_store(embedding, store)
    return AsyncManualRetriever(embedding, store, documents=documents)


def format_matches(matches):
    sources = []
    excerpts = []
    for match in matches:
        excerpt = f"[{len(sources) + 1}] {match['source']}\n{match['text']}"
        sources.append({key: match[key] for key in ("source", "chunk_id", "text", "score")})
        excerpts.append(excerpt)
    text = "未找到相关资料。"
    if excerpts:
        text = "检索证据：\n" + "\n\n".join(excerpts)
    return {"text": text, "sources": sources}
