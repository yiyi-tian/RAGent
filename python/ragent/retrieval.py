"""用户文档在线检索。"""

import asyncio
from collections.abc import Awaitable, Callable
import logging
import os
from pathlib import Path
import time

import aiohttp

from rag.async_search import AsyncSearch
from rag.document_store import DocumentStore
from rag.search import EMPTY_KNOWLEDGE, validate_query
from rag.services import Embedding, ServiceError, configured_services
from .retrieval_cache import RedisEvidenceCache


class AsyncDocumentRetriever:
    """每个服务进程复用 HTTP 连接；每次请求读取当前文档代际。"""

    def __init__(self, embedding: Embedding, documents: DocumentStore, workers: int | None = None):
        if workers is None:
            workers = int(os.environ.get("RAGENT_RETRIEVAL_WORKERS", "8"))
        if not 1 <= workers <= 64:
            raise ValueError("检索并发须在 1 至 64 之间")
        self.embedding = embedding
        self.documents = documents
        self.workers = workers
        self.slots = asyncio.Semaphore(workers)
        self.transport: AsyncSearch | None = None
        self.cache = RedisEvidenceCache.configured(documents, workers)
        self.cache_generation: str | None = None
        self.observe: Callable[[str, float, float], None] | None = None
        self.before_embedding: Callable[[], Awaitable[None]] | None = None

    async def start(self) -> AsyncSearch:
        if self.transport is None:
            session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=self.workers),
                headers={"Accept-Encoding": "identity"},
                auto_decompress=False,
            )
            self.transport = AsyncSearch(session, self.embedding, self.documents)
            if self.cache is not None:
                try:
                    current = await self.transport.current()
                except (ServiceError, TimeoutError):
                    logging.getLogger(__name__).warning("无法确认启动代际，本进程停用 Redis 检索缓存")
                else:
                    if current is not None:
                        self.cache_generation = current[0].url
        return self.transport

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
                    current = await transport.current()
                    generation = current[0].url if current is not None else None
                    if self.cache_generation is not None and generation != self.cache_generation:
                        # 即使切回原集合，本进程也不再共享旧版本的证据。
                        self.cache_generation = None
                        logging.getLogger(__name__).info("文档代际已变更，本进程停用 Redis 检索缓存")
                    if current is None:
                        return {"text": EMPTY_KNOWLEDGE, "sources": [], "empty": True}
                    cache_key = None
                    if self.cache is not None and self.cache_generation == generation:
                        cache_key = self.cache.key(query)
                        cache_started = time.monotonic()
                        cached, event = await self.cache.read(cache_key)
                        if self.observe is not None:
                            elapsed = time.monotonic() - cache_started
                            self.observe(f"retrieval_redis_{event}", 0, elapsed)
                        if cached is not None and self.cache_generation == generation:
                            return cached
                    if self.before_embedding is not None:
                        await self.before_embedding()
                    vector = await transport.embed(query)
                    result = format_matches(await transport.search_documents(current, vector, 5))
                    if (
                        self.cache is not None
                        and cache_key is not None
                        and self.cache_generation == generation
                        and result["sources"]
                    ):
                        cache_started = time.monotonic()
                        written = await self.cache.write(cache_key, result)
                        if self.observe is not None:
                            event = "write" if written else "write_error"
                            elapsed = time.monotonic() - cache_started
                            self.observe(f"retrieval_redis_{event}", 0, elapsed)
                    return result
                finally:
                    if self.observe is not None:
                        self.observe("retrieval_execute", 0, time.monotonic() - started)
        finally:
            if self.observe is not None:
                self.observe("retrieval", 0, time.monotonic() - queued)

    async def check_ready(self):
        transport = await self.start()
        await transport.current()

    async def close(self):
        try:
            if self.transport is not None:
                await self.transport.session.close()
        finally:
            if self.cache is not None:
                await self.cache.close()


def create_retriever() -> AsyncDocumentRetriever:
    embedding, documents = configured_services()
    return AsyncDocumentRetriever(embedding, documents)


def format_matches(matches):
    sources = []
    excerpts = []
    for match in matches:
        excerpt = f"[{len(sources) + 1}] {match['source']}\n{match['text']}"
        source = {key: match[key] for key in ("source", "chunk_id", "text", "score")}
        if "document_id" in match:
            source["document_id"] = match["document_id"]
        if "source_path" in match:
            name = Path(match.get("managed_path", match["source_path"])).name
            if match.get("document_type") == "pdf":
                source["citation_location"] = f"{name}，第{match['page']}页"
            elif match.get("section"):
                source["citation_location"] = f"{name}，{match['section']}"
            elif match.get("document_type") == "markdown":
                source["citation_location"] = f"{name}，行{match['line_start']}–{match['line_end']}"
        sources.append(source)
        excerpts.append(excerpt)
    text = "未找到相关资料。"
    if excerpts:
        text = "检索证据：\n" + "\n\n".join(excerpts)
    return {"text": text, "sources": sources, "no_match": not sources}
