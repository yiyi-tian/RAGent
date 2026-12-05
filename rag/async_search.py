"""在线检索的异步 HTTP 路径，复用离线客户端的协议校验和证据排序。"""

from collections.abc import Callable
import json
import os
import time
from typing import Any, Literal, overload

import aiohttp
from aiohttp.helpers import get_env_proxy_for_url
from yarl import URL

from .document_store import DocumentStore
from .runtime import remaining_timeout
from .services import (
    MAX_RESPONSE,
    TLS_CONTEXT,
    Embedding,
    Qdrant,
    ServiceError,
    provider_error_code,
)


class AsyncSearch:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        embedding: Embedding,
        documents: DocumentStore,
    ):
        self.session = session
        self.embedding = embedding
        self.documents = documents
        addresses = {embedding.base_url, documents.base_url}
        self.proxies = {address: self.proxy(address) for address in addresses}
        self.observe: Callable[[str, float, float], None] | None = None

    @staticmethod
    def proxy(address):
        url = URL(address)
        if url.host in ("127.0.0.1", "localhost", "::1"):
            return None, None
        try:
            return get_env_proxy_for_url(url)
        except LookupError:
            return None, None

    @overload
    async def request(
        self, method, address, suffix, data, headers, timeout, allow_missing: Literal[True]
    ) -> dict[str, Any] | None: ...

    @overload
    async def request(
        self, method, address, suffix, data, headers, timeout, allow_missing: Literal[False] = False
    ) -> dict[str, Any]: ...

    async def request(self, method, address, suffix, data, headers, timeout, allow_missing=False):
        budget = remaining_timeout(timeout)
        proxy, proxy_auth = self.proxies[address]
        payload = None if data is None else json.dumps(data, ensure_ascii=False, allow_nan=False)
        try:
            async with self.session.request(
                method,
                address + suffix,
                data=payload,
                headers={"Content-Type": "application/json", **headers},
                timeout=aiohttp.ClientTimeout(total=budget),
                allow_redirects=False,
                proxy=proxy,
                proxy_auth=proxy_auth,
                ssl=TLS_CONTEXT,
            ) as response:
                if allow_missing and response.status == 404:
                    return None
                if not 200 <= response.status < 300:
                    try:
                        detail = json.loads(await response.content.read(4096))
                    except ValueError:
                        detail = None
                    code = provider_error_code(detail, headers)
                    suffix = f"，{code}" if code else ""
                    raise ServiceError(
                        f"HTTP 服务返回状态 {response.status}{suffix}",
                        retryable=response.status == 429 or response.status >= 500,
                    )
                raw = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    if len(raw) + len(chunk) > MAX_RESPONSE:
                        raise ServiceError("HTTP 响应超过大小限制")
                    raw.extend(chunk)
        except TimeoutError as error:
            remaining_timeout(timeout)
            raise ServiceError("HTTP 服务超时", retryable=True) from error
        except aiohttp.ClientError as error:
            raise ServiceError("HTTP 服务不可用", retryable=True) from error
        remaining_timeout(timeout)
        try:
            result = json.loads(raw)
        except ValueError as error:
            raise ServiceError("HTTP 服务返回非法 JSON") from error
        if not isinstance(result, dict):
            raise ServiceError("HTTP 服务响应必须是 JSON 对象")
        return result

    async def embed(self, query: str) -> list[float]:
        texts = [query]
        self.embedding.validate_texts(texts)
        started = time.monotonic()
        try:
            response = await self.request(
                "POST",
                self.embedding.base_url,
                "/embeddings",
                {"model": self.embedding.model, "input": texts, "encoding_format": "base64"},
                {"Authorization": "Bearer " + self.embedding.api_key},
                self.embedding.timeout,
            )
            return self.embedding.parse_vectors(response, len(texts))[0]
        finally:
            if self.observe is not None:
                self.observe("embedding", 0, time.monotonic() - started)

    @overload
    async def qdrant(
        self, store: Qdrant, method, path="", data=None, *, missing: Literal[True], timeout=None
    ) -> dict[str, Any] | None: ...

    @overload
    async def qdrant(
        self,
        store: Qdrant,
        method,
        path="",
        data=None,
        *,
        missing: Literal[False] = False,
        timeout=None,
    ) -> dict[str, Any]: ...

    async def qdrant(self, store, method, path="", data=None, *, missing=False, timeout=None):
        headers = {}
        key = os.environ.get("RAGENT_QDRANT_API_KEY")
        if key:
            headers["api-key"] = key
        suffix = store.url.removeprefix(store.base_url) + path
        started = time.monotonic()
        try:
            result = await self.request(
                method, store.base_url, suffix, data, headers, timeout or store.timeout, missing
            )
        finally:
            if self.observe is not None:
                stage = "qdrant_verify" if method == "GET" else "qdrant_query"
                self.observe(stage, 0, time.monotonic() - started)
        if result is not None and result.get("status") != "ok":
            raise ServiceError("Qdrant 返回错误状态")
        return result

    async def current(self) -> tuple[Qdrant, dict] | None:
        documents = self.documents
        key = os.environ.get("RAGENT_QDRANT_API_KEY")
        headers = {"api-key": key} if key else {}
        aliases = await self.request(
            "GET", documents.base_url, "/aliases", None, headers, documents.timeout
        )
        if aliases.get("status") != "ok":
            raise ServiceError("Qdrant文档管理接口返回无效响应")
        name = documents.find_generation(aliases)
        if name is None:
            if await self.qdrant(documents, "GET", missing=True) is not None:
                raise ServiceError("文档逻辑名称已被普通集合占用，不能原子发布")
            return None
        store = documents.generation(name)
        info = documents.validate(store, info=await self.qdrant(store, "GET"))
        if info["result"].get("points_count") == 0:
            return None
        return store, info

    async def search_documents(
        self, current: tuple[Qdrant, dict], vector: list[float], limit: int
    ):
        store, info = current
        self.documents.validate(store, len(vector), info=info)
        request = store.search_request(vector, max(10, limit))
        matches = store.parse_search(await self.qdrant(store, "POST", "/points/query", request))
        # 排除与问题相关度过低的候选。
        relevant = [match for match in matches if match["score"] >= 0.45]
        return self.documents.select_matches(relevant, limit)
