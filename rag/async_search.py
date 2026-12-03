"""在线检索的异步 HTTP 路径，复用离线客户端的协议校验和证据排序。"""

from collections.abc import Callable
import json
import os
import time
from typing import Any, Literal, overload

import aiohttp
from aiohttp.helpers import get_env_proxy_for_url
from yarl import URL

from .chunking import VERSION, distinct_matches
from .context import ManualContext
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
        store: Qdrant,
        documents: DocumentStore | None,
    ):
        self.session = session
        self.embedding = embedding
        self.store = store
        self.documents = documents
        addresses = {embedding.base_url, store.base_url}
        if documents is not None:
            addresses.add(documents.base_url)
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

    def verify_collection(self, info, dimension):
        store = self.store
        store._validate_collection(info, dimension)
        store.verified_collection = (store.url, store.model, store.embedding_identity, dimension)

    async def prepare_index(self):
        store = self.store
        if store.retrieval_strategy != "context":
            return
        info = await self.qdrant(store, "GET")
        try:
            config = info["result"]["config"]
            dimension = config["params"]["vectors"]["size"]
        except (KeyError, TypeError) as error:
            raise ServiceError("Qdrant 索引缺少向量配置") from error
        self.verify_collection(info, dimension)
        metadata = config.get("metadata", {})
        if metadata.get("ragent_manual_scope"):
            if metadata.get("ragent_manual_complete") is not True:
                raise ServiceError("英文手册集合尚未完成同步")
            store.lazy_context = True
            return
        chunks = []
        offset = None
        while True:
            request: dict[str, Any] = {"limit": 128, "with_payload": True, "with_vector": False}
            if offset is not None:
                request["offset"] = offset
            response = await self.qdrant(store, "POST", "/points/scroll", request)
            try:
                page = response["result"]
                chunks.extend(store._point_payload(point) for point in page["points"])
                next_offset = page["next_page_offset"]
            except (KeyError, TypeError, ValueError) as error:
                raise ServiceError("Qdrant 索引载荷格式错误") from error
            if next_offset is None:
                break
            if next_offset == offset:
                raise ServiceError("Qdrant 索引分页异常")
            offset = next_offset
        store.search_index = ManualContext(chunks)

    async def check_ready(self):
        store = self.store
        store.validate_ready(await self.qdrant(store, "GET", timeout=2))
        documents = self.documents
        if documents is not None:
            info = await self.qdrant(documents, "GET", missing=True, timeout=2)
            if info is not None:
                documents.validate(documents, info=info)

    async def search_manual(self, vector, limit):
        store = self.store
        identity = (store.url, store.model, store.embedding_identity, len(vector))
        if store.verified_collection != identity:
            info = await self.qdrant(store, "GET", missing=True)
            if info is None:
                raise ServiceError("Qdrant 集合不存在，请先导入")
            self.verify_collection(info, len(vector))

        index = store.search_index
        if store.lazy_context or (index is not None and index.multigrain):
            response = await self.qdrant(
                store, "POST", "/points/query/batch", store.batch_request(vector, max(20, limit))
            )
            coarse, fine = store.parse_batch(response)
            if index is not None:
                return index.select_multigrain(coarse, fine, limit)
            chunks = {chunk["chunk_id"]: chunk for chunk in coarse + fine}
            frontier = list(chunks.values())
            for _ in range(2):
                expected = store.context_targets(frontier, chunks)
                if not expected:
                    break
                response = await self.qdrant(
                    store,
                    "POST",
                    "/points",
                    {"ids": list(expected), "with_payload": True, "with_vector": False},
                )
                frontier = store.merge_context(response, expected, chunks)
            return ManualContext(list(chunks.values())).select_multigrain(
                coarse, fine, limit, fine_weight=1.5
            )

        request = store.search_request(vector, max(20 if index is not None else 10, limit))
        matches = store.parse_search(await self.qdrant(store, "POST", "/points/query", request))
        if index is not None:
            return index.select(matches, limit)
        if matches and matches[0].get("chunking_version") in (VERSION, "entry-v3"):
            return distinct_matches(matches, limit)
        return matches[:limit]

    async def search_documents(self, vector, limit):
        documents = self.documents
        if documents is None:
            return []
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
            return []
        store = documents.generation(name)
        documents.validate(store, len(vector), info=await self.qdrant(store, "GET"))
        request = store.search_request(vector, max(10, limit))
        matches = store.parse_search(await self.qdrant(store, "POST", "/points/query", request))
        # 文档库独立按余弦分数过滤，不与手册检索分数混排。
        relevant = [match for match in matches if match["score"] >= 0.45]
        return documents.select_matches(relevant, limit)
