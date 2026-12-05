"""共享用户文档的检索证据。"""

import asyncio
import hashlib
import json
import math
import os
import re
from urllib.parse import urlsplit

from redis.asyncio import Redis
from redis.exceptions import RedisError

from rag.runtime import RequestExpired, remaining_timeout
from rag.document_store import DocumentStore

MAX_RECORD_BYTES = 256 * 1024


class RedisEvidenceCache:
    def __init__(self, url: str, identity: tuple[str, ...], ttl: int, workers: int):
        self.client = Redis.from_url(url, max_connections=workers, protocol=2)
        self.identity = identity
        self.ttl = ttl

    @classmethod
    def configured(cls, documents: DocumentStore, workers: int):
        url = os.environ.get("RAGENT_RETRIEVAL_REDIS_URL", "").strip()
        if not url:
            return None
        version = os.environ.get("RAGENT_RETRIEVAL_REDIS_INDEX_VERSION", "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", version):
            raise ValueError("启用 Redis 检索缓存须配置有效的知识库版本")
        try:
            ttl = int(os.environ.get("RAGENT_RETRIEVAL_CACHE_TTL_SECONDS", "60"))
        except ValueError:
            raise ValueError("Redis 检索缓存 TTL 须为整数") from None
        if not 1 <= ttl <= 86400:
            raise ValueError("Redis 检索缓存 TTL 须在 1 至 86400 秒之间")
        try:
            address = urlsplit(url)
            if address.scheme not in ("redis", "rediss") or not address.hostname:
                raise ValueError
            identity = (documents.alias, version, documents.model, documents.embedding_identity)
            return cls(url, identity, ttl, workers)
        except (TypeError, ValueError):
            raise ValueError("Redis 检索缓存地址无效") from None

    def key(self, query: str) -> str:
        payload = json.dumps((*self.identity, query), ensure_ascii=False).encode()
        # 检索、排序或证据格式变化时更新前缀。
        return "ragent:documents:v1:" + hashlib.sha256(payload).hexdigest()

    async def read(self, key: str) -> tuple[dict | None, str]:
        timeout = remaining_timeout(0.1)
        try:
            async with asyncio.timeout(timeout):
                raw = await self.client.get(key)
            if raw is None:
                return None, "miss"
            return decode_evidence(raw), "hit"
        except (RedisError, OSError, ValueError, OverflowError, RecursionError):
            return None, "error"

    async def write(self, key: str, result: dict) -> bool:
        try:
            timeout = remaining_timeout(0.1)
            payload = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
            if len(payload) > MAX_RECORD_BYTES:
                return False
            async with asyncio.timeout(timeout):
                await self.client.set(key, payload, ex=self.ttl)
        except (RequestExpired, RedisError, OSError, ValueError):
            return False
        return True

    async def close(self):
        await self.client.aclose()


def decode_evidence(raw: bytes) -> dict:
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError("缓存记录过大")
    result = json.loads(raw)
    if (
        not isinstance(result, dict)
        or not isinstance(result.get("text"), str)
        or not isinstance(result.get("sources"), list)
        or not 1 <= len(result["sources"]) <= 5
        or result.get("no_match") is not False
        or "empty" in result
    ):
        raise ValueError("缓存记录结构无效")
    for source in result["sources"]:
        if (
            not isinstance(source, dict)
            or any(not isinstance(source.get(key), str) for key in ("source", "chunk_id", "text"))
            or any(
                key in source and not isinstance(source[key], str)
                for key in ("document_id", "citation_location")
            )
            or type(source.get("score")) not in (int, float)
            or not math.isfinite(source["score"])
        ):
            raise ValueError("缓存证据结构无效")
    return result
