"""Redis 中只保存可跨节点共享的手册检索证据。"""

import asyncio
from collections import Counter
from collections.abc import Callable
import hashlib
import json
import logging
import math
import os
import time
from typing import Any
from urllib.parse import urlsplit

from redis.asyncio import Redis
from redis.exceptions import RedisError

from rag.runtime import RequestExpired, remaining_timeout
from rag.services import Qdrant

MAX_RECORD_BYTES = 512 * 1024
CacheEntry = tuple[float, list[float], list[dict[str, Any]]]


class SharedManualCache:
    def __init__(self, url: str, identity: tuple[str, ...], ttl: int, workers: int):
        self.client = Redis.from_url(url, max_connections=workers)
        self.identity = identity
        self.ttl = ttl
        self.counts: Counter[str] = Counter()
        self.observe: Callable[[str, float, float], None] | None = None

    @classmethod
    def configured(cls, store: Qdrant, ttl: int, workers: int):
        url = os.environ.get("RAGENT_RETRIEVAL_REDIS_URL", "").strip()
        if not ttl or not url:
            return None
        version = os.environ.get("RAGENT_RETRIEVAL_REDIS_INDEX_VERSION", "").strip()
        if not version:
            raise ValueError("启用 Redis 检索缓存须配置手册索引版本")
        try:
            address = urlsplit(url)
            if address.scheme not in ("redis", "rediss") or not address.hostname:
                raise ValueError
            identity = (
                store.url.rsplit("/", 1)[-1],
                version,
                store.model,
                store.embedding_identity,
                store.retrieval_strategy,
            )
            return cls(url, identity, ttl, workers)
        except (TypeError, ValueError):
            raise ValueError("Redis 检索缓存地址配置无效") from None

    def key(self, query: str) -> str:
        payload = json.dumps((*self.identity, query), ensure_ascii=False).encode()
        return "ragent:manual:v1:" + hashlib.sha256(payload).hexdigest()

    def record(self, event: str):
        self.counts[event] += 1
        if self.observe is not None:
            self.observe(f"retrieval_redis_{event}", 0, 0)

    def error(self, error: Exception):
        error_type = type(error).__name__
        self.record("error")
        if self.counts["error"] == 1:
            logging.getLogger(__name__).warning(
                "Redis 检索缓存操作失败，回退本地检索: %s", error_type
            )

    async def read(self, key: str, dimension: int | None) -> CacheEntry | None:
        timeout = remaining_timeout(0.1)
        started = time.monotonic()
        try:
            async with asyncio.timeout(timeout):
                # 同一事务读取内容及其剩余有效期，防止使用另一次写入的 TTL。
                async with self.client.pipeline() as pipe:
                    pipe.get(key)
                    pipe.pttl(key)
                    raw, remaining_ms = await pipe.execute()
            if raw is None or remaining_ms <= 0:
                self.record("miss")
                return None
            vector, matches = decode_entry(raw, dimension)
            expires = started + min(self.ttl, remaining_ms / 1000)
            if expires <= time.monotonic():
                self.record("miss")
                return None
        except (RedisError, OSError, ValueError, OverflowError, RecursionError) as error:
            self.error(error)
            return None
        self.record("hit")
        return expires, vector, matches

    async def write(self, key: str, vector: list[float], matches: list[dict[str, Any]]):
        try:
            timeout = remaining_timeout(0.1)
            evidence = [
                {field: item[field] for field in ("source", "chunk_id", "text", "score")}
                for item in matches
            ]
            payload = json.dumps([vector, evidence], ensure_ascii=False, allow_nan=False).encode()
            if len(payload) <= MAX_RECORD_BYTES:
                async with asyncio.timeout(timeout):
                    await self.client.set(key, payload, ex=self.ttl)
        except RequestExpired:
            return
        except (RedisError, OSError, ValueError) as error:
            self.error(error)

    async def close(self):
        await self.client.aclose()


def decode_entry(raw: bytes | str, dimension: int | None):
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("Redis 缓存记录过大")
    value = json.loads(raw)
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("Redis 缓存记录结构无效")
    vector, matches = value
    if (
        not isinstance(vector, list)
        or not 1 <= len(vector) <= 16384
        or (dimension is not None and len(vector) != dimension)
        or any(type(number) not in (int, float) or not math.isfinite(number) for number in vector)
        or not isinstance(matches, list)
        or len(matches) > 5
    ):
        raise ValueError("Redis 检索向量或证据无效")
    for item in matches:
        if (
            not isinstance(item, dict)
            or any(not isinstance(item.get(field), str) for field in ("source", "chunk_id", "text"))
            or type(item.get("score")) not in (int, float)
            or not math.isfinite(item["score"])
        ):
            raise ValueError("Redis 手册证据无效")
    return vector, matches
