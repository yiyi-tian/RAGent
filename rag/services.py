"""Embedding 和 Qdrant 的有界 HTTP 接口。"""

import base64
import hashlib
import http.client
from email.message import Message
import json
import math
import os
import re
import socket
import ssl
import struct
import threading
import time
from typing import Any, Literal, overload
import urllib.error
import urllib.parse
import urllib.request
import httpx2

from .context import ManualContext
from .runtime import RequestExpired, remaining_timeout

MAX_RESPONSE = 8 * 1024 * 1024
# TLS 配置初始化后只读共享，opener 则按线程持有，避免每次加载证书和构造处理器。
TLS_CONTEXT = ssl.create_default_context()
HTTP_STATE = threading.local()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_opener(url):
    local = urllib.parse.urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1")
    name = "local_opener" if local else "remote_opener"
    opener = getattr(HTTP_STATE, name, None)
    if opener is None:
        handlers: list[urllib.request.BaseHandler] = [
            NoRedirect(),
            urllib.request.HTTPSHandler(context=TLS_CONTEXT),
        ]
        if local:
            # 环回请求直接连接；外部请求仍遵守启动时的系统代理配置。
            handlers.append(urllib.request.ProxyHandler({}))
        opener = urllib.request.build_opener(*handlers)
        setattr(HTTP_STATE, name, opener)
    return opener


class ServiceError(Exception):
    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


def initialize_http_clients(clients, lock):
    """离线入库线程独占连接，创建者在线程退出后统一关闭。"""
    HTTP_STATE.clients = {}
    HTTP_STATE.direct_clients = {}
    HTTP_STATE.owner = clients
    HTTP_STATE.owner_lock = lock


def persistent_response(request, timeout):
    address = urllib.parse.urlsplit(request.full_url)
    local = address.hostname in ("127.0.0.1", "localhost", "::1")
    proxies = urllib.request.getproxies()
    proxy = proxies.get(address.scheme) or proxies.get("all")
    if local or not proxy or urllib.request.proxy_bypass(address.netloc):
        return direct_response(request, address, timeout, 2 if local else 30)
    origin = (address.scheme, address.hostname, address.port)
    client = HTTP_STATE.clients.get(origin)
    if client is None:
        client = httpx2.Client(
            verify=TLS_CONTEXT,
            trust_env=True,
            follow_redirects=False,
            limits=httpx2.Limits(
                max_connections=1,
                max_keepalive_connections=1,
                keepalive_expiry=30,
            ),
        )
        HTTP_STATE.clients[origin] = client
        with HTTP_STATE.owner_lock:
            HTTP_STATE.owner.append(client)
    with client.stream(
        request.method,
        request.full_url,
        content=request.data,
        headers=dict(request.header_items()),
        timeout=timeout,
    ) as response:
        if response.status_code >= 300:
            raise urllib.error.HTTPError(
                request.full_url, response.status_code, "HTTP status", Message(), None
            )
        chunks = []
        size = 0
        for chunk in response.iter_bytes():
            remaining_timeout(timeout)
            size += len(chunk)
            if size > MAX_RESPONSE:
                raise ServiceError("HTTP 响应超过大小限制")
            chunks.append(chunk)
        return b"".join(chunks)


def direct_response(request, address, timeout, keepalive_seconds):
    origin = (address.scheme, address.hostname, address.port)
    saved = HTTP_STATE.direct_clients.get(origin)
    if saved is None:
        if address.scheme == "https":
            client = http.client.HTTPSConnection(
                address.hostname, address.port, timeout=timeout, context=TLS_CONTEXT
            )
        else:
            client = http.client.HTTPConnection(address.hostname, address.port, timeout=timeout)
        with HTTP_STATE.owner_lock:
            HTTP_STATE.owner.append(client)
        HTTP_STATE.direct_clients[origin] = (client, 0)
    else:
        client, used = saved
        # Qdrant默认空闲连接时限较短，提前淘汰，不在失败后自动重试。
        if time.monotonic() - used >= keepalive_seconds:
            client.close()
        client.timeout = timeout
        if client.sock is not None:
            client.sock.settimeout(timeout)
    path = urllib.parse.urlunsplit(("", "", address.path or "/", address.query, ""))
    try:
        client.request(request.method, path, request.data, dict(request.header_items()))
        with client.getresponse() as response:
            if response.status >= 300:
                raise urllib.error.HTTPError(
                    request.full_url, response.status, "HTTP status", response.headers, None
                )
            chunks = []
            size = 0
            while size <= MAX_RESPONSE:
                remaining_timeout(timeout)
                chunk = response.read1(min(65536, MAX_RESPONSE + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            raw = b"".join(chunks)
            if size > MAX_RESPONSE:
                raise ServiceError("HTTP 响应超过大小限制")
        HTTP_STATE.direct_clients[origin] = (client, time.monotonic())
        return raw
    except BaseException:
        client.close()
        raise


def http_error_code(error: urllib.error.HTTPError, headers) -> str:
    """仅保留短错误标识，不输出服务错误正文或请求凭据。"""
    try:
        response = json.loads(error.read(4096))
    except (ValueError, OSError):
        return ""
    return provider_error_code(response, headers)


def provider_error_code(response, headers) -> str:
    if not isinstance(response, dict):
        return ""
    detail = response.get("error", response)
    if not isinstance(detail, dict):
        return ""
    code = detail.get("code")
    if not isinstance(code, str) or re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,79}", code) is None:
        return ""
    for name, value in (headers or {}).items():
        if name.lower() in ("authorization", "api-key"):
            secret = value.removeprefix("Bearer ")
            if secret and secret in code:
                return ""
    return code


def request_json(method, url, data=None, headers=None, timeout: float = 20, allow_missing=False):
    payload = (
        None if data is None else json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
    )
    request = urllib.request.Request(
        url,
        data=payload,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        timeout = remaining_timeout(timeout)
        if hasattr(HTTP_STATE, "clients"):
            raw = persistent_response(request, timeout)
        else:
            with http_opener(url).open(request, timeout=timeout) as response:
                chunks = []
                size = 0
                while size <= MAX_RESPONSE:
                    remaining_timeout(timeout)
                    chunk = response.read1(min(65536, MAX_RESPONSE + 1 - size))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    size += len(chunk)
                raw = b"".join(chunks)
        remaining_timeout(timeout)
    except RequestExpired:
        raise
    except httpx2.TimeoutException as error:
        raise ServiceError("HTTP 服务超时", retryable=True) from error
    except httpx2.TransportError as error:
        raise ServiceError("HTTP 服务不可用", retryable=True) from error
    except http.client.HTTPException as error:
        raise ServiceError("HTTP 服务响应非法或连接中断", retryable=True) from error
    except urllib.error.HTTPError as error:
        try:
            if allow_missing and error.code == 404:
                return None
            provider_code = http_error_code(error, headers)
            detail = f"，{provider_code}" if provider_code else ""
            if error.code in (401, 403):
                raise ServiceError(f"HTTP 服务认证或权限失败（{error.code}{detail}）") from error
            if error.code == 429:
                raise ServiceError(f"HTTP 服务限流（429{detail}）", retryable=True) from error
            raise ServiceError(
                f"HTTP 服务返回状态 {error.code}{detail}", retryable=500 <= error.code < 600
            ) from error
        finally:
            error.close()
    except (OSError, TimeoutError) as error:
        reason = getattr(error, "reason", error)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            raise ServiceError("HTTP 服务超时", retryable=True) from error
        raise ServiceError("HTTP 服务不可用", retryable=True) from error
    if len(raw) > MAX_RESPONSE:
        raise ServiceError("HTTP 响应超过大小限制")
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeError) as error:
        raise ServiceError("HTTP 服务返回非法 JSON") from error
    if not isinstance(result, dict):
        raise ServiceError("HTTP 服务响应必须是 JSON 对象")
    return result


def _url(value, name):
    parsed = urllib.parse.urlsplit(value)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"{name} 必须是无凭据的 HTTP 地址")
    return value.rstrip("/")


class Embedding:
    def __init__(self, base_url, model, api_key, timeout: float = 20):
        self.base_url = _url(base_url, "Embedding 地址")
        address = urllib.parse.urlsplit(self.base_url)
        if address.scheme != "https" and address.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("非本机 Embedding 地址必须使用 HTTPS")
        if not model or not api_key:
            raise ValueError("必须配置 Embedding 模型名和 API Key")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout

    @staticmethod
    def validate_texts(texts):
        if not isinstance(texts, list) or not 1 <= len(texts) <= 10:
            raise ValueError("Embedding 每批须包含 1 至 10 条文本")
        if any(
            not isinstance(text, str) or not text.strip() or len(text.encode("utf-8")) > 8192
            for text in texts
        ):
            raise ValueError("Embedding 文本不能为空且 UTF-8 编码不得超过 8192 字节")

    def embed(self, texts):
        self.validate_texts(texts)
        response = request_json(
            "POST",
            self.base_url + "/embeddings",
            {"model": self.model, "input": texts, "encoding_format": "base64"},
            {"Authorization": "Bearer " + self.api_key},
            self.timeout,
        )
        if response is None:
            raise ServiceError("Embedding 服务未返回响应")
        return self.parse_vectors(response, len(texts))

    def parse_vectors(self, response, count):
        data = response.get("data")
        if not isinstance(data, list) or len(data) != count:
            raise ServiceError("Embedding 响应数量不匹配")
        vectors: list[list[float] | None] = [None] * count
        for item in data:
            if not isinstance(item, dict):
                raise ServiceError("Embedding 响应格式错误")
            index, vector = item.get("index"), item.get("embedding")
            if type(index) is not int or not 0 <= index < count or vectors[index] is not None:
                raise ServiceError("Embedding 响应索引错误")
            if isinstance(vector, str):
                try:
                    raw = base64.b64decode(vector, validate=True)
                    if not raw or len(raw) % 4:
                        raise ValueError("向量字节数不是float32的整数倍")
                    vector = list(struct.unpack(f"<{len(raw) // 4}f", raw))
                except (ValueError, struct.error) as error:
                    raise ServiceError("Embedding base64向量格式错误") from error
            # 百炼旧网关可能仍返回float数组，两者属于同一接口的合法响应格式。
            if (
                not isinstance(vector, list)
                or not vector
                or any(type(x) not in (int, float) or not math.isfinite(x) for x in vector)
            ):
                raise ServiceError("Embedding 向量非法")
            vectors[index] = vector
        if any(vector is None for vector in vectors):
            raise ServiceError("Embedding 响应缺少向量")
        ordered_vectors = [vector for vector in vectors if vector is not None]
        if len({len(vector) for vector in ordered_vectors}) != 1:
            raise ServiceError("Embedding 向量维度不一致")
        if self.model == "text-embedding-v4" and len(ordered_vectors[0]) != 1024:
            raise ServiceError("text-embedding-v4 返回维度不是默认的 1024")
        return ordered_vectors


class Qdrant:
    def __init__(
        self, base_url, collection, model, embedding_url, timeout: float = 20, strategy="vector"
    ):
        self.base_url = _url(base_url, "Qdrant 地址")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", collection):
            raise ValueError("集合名称格式错误")
        if strategy not in ("vector", "context"):
            raise ValueError("检索策略必须为 vector 或 context")
        self.retrieval_strategy = strategy
        self.search_index: ManualContext | None = None
        self.lazy_context = False
        self.index_lock = threading.Lock()
        self.verified_collection = None
        self.url = self.base_url + "/collections/" + collection
        self.model = model
        self.embedding_identity = hashlib.sha256(
            _url(embedding_url, "Embedding 地址").encode()
        ).hexdigest()
        self.timeout = timeout

    @overload
    def _call(
        self, method, path="", data=None, *, allow_missing: Literal[True], timeout=None
    ) -> dict[str, Any] | None: ...

    @overload
    def _call(
        self, method, path="", data=None, allow_missing: Literal[False] = False, timeout=None
    ) -> dict[str, Any]: ...

    def _call(self, method, path="", data=None, allow_missing=False, timeout=None):
        """仅 allow_missing=True 时允许集合不存在并返回 None；其他失败抛出 ServiceError。"""
        headers = {}
        if os.environ.get("RAGENT_QDRANT_API_KEY"):
            headers["api-key"] = os.environ["RAGENT_QDRANT_API_KEY"]
        result = request_json(
            method,
            self.url + path,
            data,
            headers,
            self.timeout if timeout is None else timeout,
            allow_missing,
        )
        if result is not None and result.get("status") != "ok":
            raise ServiceError("Qdrant 返回错误状态")
        return result

    def ensure_collection(self, dimension, create=False, metadata=None):
        identity = (self.url, self.model, self.embedding_identity, dimension)
        if self.verified_collection == identity:
            return
        info = self._call("GET", allow_missing=True)
        if info is None:
            if not create:
                raise ServiceError("Qdrant 集合不存在，请先导入")
            self._call(
                "PUT",
                data={
                    "vectors": {"size": dimension, "distance": "Cosine"},
                    "metadata": {
                        "ragent_embedding_model": self.model,
                        "ragent_embedding_endpoint_sha256": self.embedding_identity,
                        **(metadata or {}),
                    },
                },
            )
            info = self._call("GET")
            if info is None:
                raise ServiceError("Qdrant 创建后未返回集合信息")
        self._validate_collection(info, dimension)
        self.verified_collection = identity

    def _validate_collection(self, info, dimension):
        try:
            config = info["result"]["config"]
            vectors = config["params"]["vectors"]
            metadata = config["metadata"]
            if (
                type(vectors["size"]) is not int
                or vectors["size"] <= 0
                or vectors["size"] != dimension
                or vectors["distance"].lower() != "cosine"
                or metadata["ragent_embedding_model"] != self.model
                or metadata["ragent_embedding_endpoint_sha256"] != self.embedding_identity
            ):
                raise ServiceError("Qdrant 集合模型或维度不匹配")
        except (KeyError, TypeError, AttributeError) as error:
            raise ServiceError("Qdrant 集合缺少可信的模型或维度信息") from error

    def check_ready(self):
        self.validate_ready(self._call("GET", timeout=2))

    def validate_ready(self, info):
        try:
            dimension = info["result"]["config"]["params"]["vectors"]["size"]
        except (KeyError, TypeError) as error:
            raise ServiceError("集合未返回有效的向量配置") from error
        expected = dimension if self.verified_collection is None else self.verified_collection[-1]
        if self.model == "text-embedding-v4":
            expected = 1024
        self._validate_collection(info, expected)
        metadata = info["result"]["config"].get("metadata", {})
        if (
            metadata.get("ragent_manual_scope")
            and metadata.get("ragent_manual_complete") is not True
        ):
            raise ServiceError("英文手册集合尚未完成同步")
        if (
            self.retrieval_strategy == "context"
            and not self.lazy_context
            and self.search_index is None
        ):
            raise ServiceError("检索索引尚未加载")

    def verify_sources(self, chunks):
        by_id = {chunk["chunk_id"]: chunk for chunk in chunks}
        expected = {}
        for chunk in chunks:
            expected.setdefault(chunk["source"], set()).add(chunk["chunk_id"])
        for source, ids in expected.items():
            offset = None
            while True:
                request = {
                    "filter": {"must": [{"key": "source", "match": {"value": source}}]},
                    "limit": 128,
                    "with_payload": True,
                    "with_vector": False,
                }
                if offset is not None:
                    request["offset"] = offset
                result = self._call("POST", "/points/scroll", request)
                if result is None:
                    raise ServiceError("Qdrant 未返回来源检查结果")
                try:
                    page = result["result"]
                    existing_ids = {str(point["id"]) for point in page["points"]}
                    next_offset = page["next_page_offset"]
                except (KeyError, TypeError) as error:
                    raise ServiceError("Qdrant 来源检查响应格式错误") from error
                if not existing_ids.issubset(ids):
                    raise ServiceError(f"{source} 手册内容或版本已变化，请使用新集合")
                for point in page["points"]:
                    try:
                        actual = point["payload"]
                        wanted = by_id[str(point["id"])]
                        keys = ("language", "package", "package_version", "license_file")
                        if any(actual.get(key) != wanted.get(key) for key in keys):
                            raise ServiceError(f"{source} 来源版本已变化，请使用新集合")
                    except (KeyError, TypeError, AttributeError) as error:
                        raise ServiceError("Qdrant 来源元数据格式错误") from error
                if next_offset is None:
                    break
                if next_offset == offset:
                    raise ServiceError("Qdrant 来源检查分页异常")
                offset = next_offset

    def upsert(self, chunks, vectors):
        points = [
            {"id": chunk["chunk_id"], "vector": vector, "payload": chunk}
            for chunk, vector in zip(chunks, vectors, strict=True)
        ]
        self._call("PUT", "/points?wait=true", {"points": points})

    @staticmethod
    def _point_payload(point):
        payload = point["payload"]
        if not isinstance(payload, dict) or any(
            not isinstance(payload.get(key), str) for key in ("source", "chunk_id", "text")
        ):
            raise ValueError
        if payload.get("chunking_version") in ("paragraph-v2", "entry-v3"):
            start, end = payload.get("start"), payload.get("end")
            body, digest = payload.get("body"), payload.get("document_sha256")
            if (
                type(start) is not int
                or type(end) is not int
                or start < 0
                or end <= start
                or not isinstance(body, str)
                or len(body) != end - start
                or not isinstance(payload.get("section"), str)
                or not isinstance(digest, str)
                or re.fullmatch(r"[a-f0-9]{64}", digest) is None
            ):
                raise ValueError
        if payload.get("chunking_version") == "entry-v3":
            left, right = payload.get("entry_start"), payload.get("entry_end")
            if (
                type(left) is not int
                or type(right) is not int
                or not 0 <= left <= payload["start"] < payload["end"] <= right
                or not isinstance(payload.get("entry"), str)
                or not payload["entry"].strip()
            ):
                raise ValueError
        for key in ("previous_chunk_id", "next_chunk_id", "parent_chunk_id", "entry_head_chunk_id"):
            if key in payload and (not isinstance(payload[key], str) or not payload[key]):
                raise ValueError
        return payload

    def prepare_search(self):
        if (
            self.retrieval_strategy != "context"
            or self.search_index is not None
            or self.lazy_context
        ):
            return
        with self.index_lock:
            if self.search_index is not None or self.lazy_context:
                return
            info = self._call("GET")
            try:
                dimension = info["result"]["config"]["params"]["vectors"]["size"]
            except (KeyError, TypeError) as error:
                raise ServiceError("Qdrant 索引缺少向量配置") from error
            self.ensure_collection(dimension)
            metadata = info["result"]["config"].get("metadata", {})
            if metadata.get("ragent_manual_scope"):
                if metadata.get("ragent_manual_complete") is not True:
                    raise ServiceError("英文手册集合尚未完成同步")
                self.lazy_context = True
                return
            chunks = []
            offset = None
            while True:
                request = {"limit": 128, "with_payload": True, "with_vector": False}
                if offset is not None:
                    request["offset"] = offset
                response = self._call("POST", "/points/scroll", request)
                try:
                    page = response["result"]
                    for point in page["points"]:
                        chunks.append(self._point_payload(point))
                    next_offset = page["next_page_offset"]
                except (KeyError, TypeError, ValueError) as error:
                    raise ServiceError("Qdrant 索引载荷格式错误") from error
                if next_offset is None:
                    break
                if next_offset == offset:
                    raise ServiceError("Qdrant 索引分页异常")
                offset = next_offset
            self.search_index = ManualContext(chunks)

    def search_context(self, vector, limit):
        """全量库按命中关联取上下文；每次最多读取两层关联，不持有全库正文。"""
        coarse, fine = self.search_multigrain(vector, max(20, limit))
        chunks = {chunk["chunk_id"]: chunk for chunk in coarse + fine}
        frontier = list(chunks.values())
        for _ in range(2):
            expected = self.context_targets(frontier, chunks)
            if not expected:
                break
            response = self._call(
                "POST",
                "/points",
                {"ids": list(expected), "with_payload": True, "with_vector": False},
            )
            frontier = self.merge_context(response, expected, chunks)
        index = ManualContext(list(chunks.values()))
        # 扩库后细粒度首条也可能没有粗粒度候选，不能被半权重压出最终证据。
        return index.select_multigrain(coarse, fine, limit, fine_weight=1.5)

    @staticmethod
    def context_targets(frontier, chunks):
        expected = {}
        for chunk in frontier:
            keys = ["parent_chunk_id", "entry_head_chunk_id"]
            if chunk["chunking_version"] == "paragraph-v2":
                keys.extend(("previous_chunk_id", "next_chunk_id"))
            for key in keys:
                identity = chunk.get(key)
                if identity is not None and identity not in chunks:
                    expected[identity] = (chunk["source"], chunk["document_sha256"])
        return expected

    def merge_context(self, response, expected, chunks):
        frontier = []
        try:
            for point in response["result"]:
                payload = self._point_payload(point)
                identity = str(point["id"])
                if payload["chunk_id"] != identity or expected[identity] != (
                    payload["source"],
                    payload["document_sha256"],
                ):
                    raise ValueError
                chunks[identity] = payload
                frontier.append(payload)
            if any(identity not in chunks for identity in expected):
                raise ValueError
        except (KeyError, TypeError, ValueError) as error:
            raise ServiceError("Qdrant关联上下文缺失或跨越正文边界") from error
        return frontier

    def search(self, vector, limit, chunking_version=None):
        result = self._call(
            "POST", "/points/query", self.search_request(vector, limit, chunking_version)
        )
        return self.parse_search(result)

    @staticmethod
    def search_request(vector, limit, chunking_version=None):
        request = {"query": vector, "limit": limit, "with_payload": True}
        if chunking_version is not None:
            request["filter"] = {
                "must": [{"key": "chunking_version", "match": {"value": chunking_version}}]
            }
        return request

    def parse_search(self, result):
        if result is None:
            raise ServiceError("Qdrant 未返回检索结果")
        try:
            return self._matches(result["result"]["points"])
        except (KeyError, TypeError, ValueError) as error:
            raise ServiceError("Qdrant 检索响应格式错误") from error

    def search_multigrain(self, vector, limit):
        response = self._call("POST", "/points/query/batch", self.batch_request(vector, limit))
        return self.parse_batch(response)

    def batch_request(self, vector, limit):
        searches = []
        for version in ("paragraph-v2", "entry-v3"):
            searches.append(
                {
                    "query": vector,
                    "limit": limit,
                    # 正文已在启动时校验并加载，在线仅需实时命中ID和分数。
                    "with_payload": self.search_index is None,
                    "filter": {"must": [{"key": "chunking_version", "match": {"value": version}}]},
                }
            )
        return {"searches": searches}

    def parse_batch(self, response):
        index = self.search_index
        try:
            result = response["result"]
            if not isinstance(result, list) or len(result) != 2:
                raise ValueError
            return (
                self._matches(result[0]["points"], index),
                self._matches(result[1]["points"], index),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise ServiceError("Qdrant 批量检索响应格式错误") from error

    def _matches(self, points, index: ManualContext | None = None):
        if not isinstance(points, list):
            raise ValueError
        matches = []
        for point in points:
            if index is not None:
                payload = index.chunks[str(point["id"])]
            else:
                payload = self._point_payload(point)
            score = point["score"]
            if type(score) not in (int, float) or not math.isfinite(score):
                raise ValueError
            matches.append({**payload, "score": score})
        return matches


def configured_services():
    """从环境变量创建 Embedding 与 Qdrant 客户端，不读取或记录密钥文件。"""
    base_url = os.environ.get("RAGENT_EMBEDDING_BASE_URL", "")
    model = os.environ.get("RAGENT_EMBEDDING_MODEL", "text-embedding-v4")
    key = os.environ.get("RAGENT_EMBEDDING_API_KEY", "")
    embedding = Embedding(base_url, model, key)
    store = Qdrant(
        os.environ.get("RAGENT_QDRANT_URL", "http://127.0.0.1:6333"),
        os.environ.get("RAGENT_QDRANT_COLLECTION", "linux_manual_en_v1"),
        model,
        base_url,
        strategy=os.environ.get("RAGENT_RETRIEVAL_STRATEGY", "context"),
    )
    return embedding, store
