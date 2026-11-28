"""增量同步英文手册；向量批次先落缓存，再写入独立的Qdrant集合。"""

from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import fcntl
import hashlib
import json
import math
import threading
from pathlib import Path
import sqlite3
import struct
import sys
import time

from .manual_scan import ManualCache
from .services import ServiceError, initialize_http_clients

IMPORT_VERSION = "english-man-import-v1"


class VectorCache(ManualCache):
    def __init__(self, directory: Path, endpoint: str, model: str):
        super().__init__(directory)
        self.directory = directory
        self.identity = json.dumps([endpoint.rstrip("/"), model])
        try:
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS vectors ("
                "cache_key TEXT PRIMARY KEY, dimension INTEGER NOT NULL, vector BLOB NOT NULL)"
            )
        except sqlite3.Error:
            self.connection.close()
            raise

    def vector_key(self, text: str) -> str:
        return hashlib.sha256((self.identity + "\n" + text).encode()).hexdigest()

    def has_vector(self, key: str) -> bool:
        row = self.connection.execute("SELECT 1 FROM vectors WHERE cache_key=?", (key,)).fetchone()
        return row is not None

    def vector(self, key: str) -> list[float] | None:
        """没有缓存返回None；模型和端点均属于缓存键，不跨模型复用。"""
        row = self.connection.execute(
            "SELECT dimension, vector FROM vectors WHERE cache_key=?", (key,)
        ).fetchone()
        if row is None:
            return None
        dimension, data = row
        if dimension <= 0 or len(data) != dimension * 4:
            raise ValueError("向量缓存维度或字节数错误")
        return list(struct.unpack(f"<{dimension}f", data))

    def save_vectors(self, keys: list[str], vectors: list[list[float]]):
        rows = []
        for key, vector in zip(keys, vectors, strict=True):
            if not vector or any(not math.isfinite(value) for value in vector):
                raise ValueError("不能缓存空向量或非有限数值")
            rows.append((key, len(vector), struct.pack(f"<{len(vector)}f", *vector)))
        self.connection.executemany("INSERT OR REPLACE INTO vectors VALUES (?, ?, ?)", rows)
        self.connection.commit()


def cached_chunks(cache: ManualCache, document: dict) -> list[dict]:
    chunks = cache.get(document["cache_key"])
    if chunks is None:
        raise ValueError(f"{document['source']}的分块缓存缺失，请重新扫描")
    return chunks


def estimate_vectors(report: dict, cache: VectorCache) -> dict:
    """只检查本地缓存，不连接Qdrant或Embedding；字符数不等于计费Token数。"""
    if not report["complete"]:
        raise ValueError("扫描未完整成功，不能入库，请先处理报告中的失败项")
    seen = set()
    missing_keys = set()
    missing = 0
    characters = 0
    upper_bound = 0
    for document in report["manuals"]:
        for chunk in cached_chunks(cache, document):
            key = cache.vector_key(chunk["text"])
            if key in seen:
                if key in missing_keys:
                    upper_bound += len(chunk["text"])
                continue
            seen.add(key)
            if not cache.has_vector(key):
                missing += 1
                characters += len(chunk["text"])
                upper_bound += len(chunk["text"])
                missing_keys.add(key)
    return {
        "manuals": report["documents"],
        "chunks": report["chunks"],
        "unique_texts": len(seen),
        "cached_vectors": len(seen) - missing,
        "new_vectors": missing,
        "new_embedding_characters": characters,
        "new_embedding_characters_upper_bound": upper_bound,
        "minimum_embedding_requests": (missing + 9) // 10,
    }


def document_identity(document: dict) -> str:
    return hashlib.sha256(document["source_path"].encode()).hexdigest()


def remote_inventory(store) -> dict:
    """仅读取同步标识和数量；不加载正文、向量或全量分块ID。"""
    inventory = defaultdict(Counter)
    offset = None
    while True:
        request = {
            "limit": 512,
            "with_payload": ["manual_document", "manual_revision"],
            "with_vector": False,
        }
        if offset is not None:
            request["offset"] = offset
        response = store._call("POST", "/points/scroll", request)
        try:
            page = response["result"]
            for point in page["points"]:
                payload = point["payload"]
                identity = payload.get("manual_document")
                revision = payload.get("manual_revision")
                if not isinstance(identity, str) or not isinstance(revision, str):
                    raise ServiceError("目标集合含有非英文手册同步数据，拒绝混入")
                inventory[identity][revision] += 1
            next_offset = page["next_page_offset"]
        except (KeyError, TypeError, AttributeError) as error:
            raise ServiceError("Qdrant同步清单响应格式错误") from error
        if next_offset is None:
            return dict(inventory)
        if next_offset == offset:
            raise ServiceError("Qdrant同步清单分页异常")
        offset = next_offset


def embed_chunks(
    chunks: list[dict],
    cache: VectorCache,
    embedding,
    stopped,
    expected_dimension: int | None = None,
) -> tuple[list[list[float]], int]:
    keys = [cache.vector_key(chunk["text"]) for chunk in chunks]
    vectors = {}
    missing = {}
    for chunk, key in zip(chunks, keys, strict=True):
        vector = cache.vector(key)
        if vector is None:
            missing.setdefault(key, chunk["text"])
        else:
            vectors[key] = vector
    if missing:
        received = retry_import_request(
            lambda: embedding.embed(list(missing.values())),
            stopped,
            f"Embedding {chunks[0]['source']}批次（起始分块{chunks[0]['chunk_id']}）",
        )
        if expected_dimension is not None and any(
            len(vector) != expected_dimension for vector in received
        ):
            raise ServiceError("Embedding返回维度与已有集合不匹配，未缓存该批向量")
        cache.save_vectors(list(missing), received)
        vectors.update(zip(missing, received, strict=True))
    return [vectors[key] for key in keys], sum(len(text) for text in missing.values())


def retry_import_request(operation, stopped: threading.Event, label: str):
    """仅离线幂等操作使用；临时传输错误最多三次，权限和数据错误不重试。"""
    attempt = 1
    while True:
        try:
            return operation()
        except ServiceError as error:
            if not error.retryable or attempt >= 3 or stopped.is_set():
                raise ServiceError(f"{label}失败：{error}", retryable=error.retryable) from error
            print(f"{label}遇到临时错误，{attempt}秒后重试（最多3次）：{error}", file=sys.stderr)
            if stopped.wait(attempt):
                raise
            attempt += 1


def sync_document(
    document: dict, cache: VectorCache, embedding, store, metadata, stopped, cleanup: bool
) -> int:
    identity = document_identity(document)
    revision = document["cache_key"]
    chunks = cached_chunks(cache, document)
    characters = 0
    for offset in range(0, len(chunks), 10):
        if stopped.is_set():
            return characters
        batch = []
        for chunk in chunks[offset : offset + 10]:
            batch.append({**chunk, "manual_document": identity, "manual_revision": revision})
        vectors, count = embed_chunks(batch, cache, embedding, stopped)
        characters += count
        store.ensure_collection(len(vectors[0]), create=True, metadata=metadata)
        retry_import_request(lambda: store.upsert(batch, vectors), stopped, "Qdrant批次写入")
    # 整本写入成功后再清理旧版本，中途失败保留原有正文。
    if not cleanup:
        return characters
    store._call(
        "POST",
        "/points/delete?wait=true",
        {
            "filter": {
                "must": [{"key": "manual_document", "match": {"value": identity}}],
                "must_not": [{"key": "manual_revision", "match": {"value": revision}}],
            }
        },
    )
    return characters


def import_inventory(
    report: dict, cache: VectorCache, embedding, store, progress=None, workers: int = 4
) -> dict:
    """调用者持有构建锁；至多workers本正文并行，每批付费向量先落盘。"""
    started = time.monotonic()
    if not report["complete"] or not 1 <= workers <= 16:
        raise ValueError("须使用完整扫描清单，入库并发须为1至16")
    scope = hashlib.sha256((IMPORT_VERSION + report["root"]).encode()).hexdigest()
    info = store._call("GET", allow_missing=True)
    inventory = {}
    metadata = {
        "ragent_embedding_model": store.model,
        "ragent_embedding_endpoint_sha256": store.embedding_identity,
        "ragent_manual_scope": scope,
        "ragent_manual_complete": False,
    }
    if info is not None:
        try:
            config = info["result"]["config"]
            dimension = config["params"]["vectors"]["size"]
        except (KeyError, TypeError) as error:
            raise ServiceError("Qdrant同步集合配置格式错误") from error
        if config.get("metadata", {}).get("ragent_knowledge_release"):
            raise ValueError("发布知识库不可直接同步本机手册，请指定独立的自建集合")
        store.ensure_collection(dimension)
        if config.get("metadata", {}).get("ragent_manual_scope") != scope:
            raise ValueError("目标集合不属于本次英文手册同步，请使用独立的新集合")
        inventory = remote_inventory(store)
        metadata = {**config["metadata"], **metadata}
        store._call("PATCH", data={"metadata": metadata})
    active = set()
    changed = []
    reused = 0
    for document in report["manuals"]:
        identity = document_identity(document)
        active.add(identity)
        if inventory.get(identity) == {document["cache_key"]: document["chunks"]}:
            reused += 1
        else:
            changed.append(document)
    characters = 0
    stopped = threading.Event()
    completed = reused
    if changed:
        remaining = changed
        if info is None:
            # 仅新集合需要串行建立；续跑时直接并行，避免大手册阻塞其他正文。
            characters += sync_document(
                changed[0], cache, embedding, store, metadata, stopped, False
            )
            completed += 1
            remaining = changed[1:]
        for field in ("manual_document", "manual_revision", "chunking_version"):
            store._call("PUT", "/index?wait=true", {"field_name": field, "field_schema": "keyword"})
        clients = []
        clients_lock = threading.Lock()

        def synchronize(document):
            # SQLite连接归工作线程所有，不能把主线程连接传入线程池。
            with VectorCache(cache.directory, embedding.base_url, embedding.model) as local_cache:
                return sync_document(
                    document,
                    local_cache,
                    embedding,
                    store,
                    metadata,
                    stopped,
                    document_identity(document) in inventory,
                )

        try:
            with ThreadPoolExecutor(
                max_workers=workers,
                initializer=initialize_http_clients,
                initargs=(clients, clients_lock),
            ) as pool:
                pending = set()
                documents = iter(remaining)
                try:
                    while True:
                        while len(pending) < workers:
                            document = next(documents, None)
                            if document is None:
                                break
                            pending.add(pool.submit(synchronize, document))
                        if not pending:
                            break
                        done, pending = wait(pending, return_when=FIRST_COMPLETED)
                        for future in done:
                            characters += future.result()
                            completed += 1
                            if progress is not None:
                                progress(completed, len(active), time.monotonic() - started)
                finally:
                    # 失败时正在进行的批次仍先保存向量，下一个批次前停止。
                    stopped.set()
                    for future in pending:
                        future.cancel()
        finally:
            for client in clients:
                client.close()
    for identity in inventory.keys() - active:
        store._call(
            "POST",
            "/points/delete?wait=true",
            {"filter": {"must": [{"key": "manual_document", "match": {"value": identity}}]}},
        )
    count = store._call("POST", "/points/count", {"exact": True})["result"]["count"]
    if count != report["chunks"]:
        raise ServiceError(f"入库数量不符：期望{report['chunks']}，实际{count}，未标记完成")
    store._call(
        "PATCH",
        data={
            "metadata": {
                **metadata,
                "ragent_manual_complete": True,
                "ragent_manual_snapshot": report["snapshot_sha256"],
            }
        },
    )
    elapsed = time.monotonic() - started
    cache.record("full-import", store.url, elapsed)
    return {
        "manuals": len(active),
        "chunks": count,
        "updated_manuals": len(changed),
        "unchanged_manuals": reused,
        "removed_manuals": len(inventory.keys() - active),
        "new_embedding_characters": characters,
        "elapsed_seconds": round(elapsed, 3),
    }


def import_lock(directory: Path, collection_url: str):
    """返回持锁文件，调用方用with释放；同缓存、同集合只允许一个构建进程。"""
    directory.mkdir(parents=True, exist_ok=True)
    identity = hashlib.sha256(collection_url.encode()).hexdigest()
    stream = (directory / f"import-{identity}.lock").open("a")
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        stream.close()
        raise ValueError("该集合已有入库进程，请等待完成后重试") from None
    return stream
