"""文档镜像同步：复用向量缓存，完整校验新一代集合后切换别名。"""

import logging
from collections.abc import Callable
import math
import threading
import time

from .document_store import DocumentStore
from .documents import VERSION
from .vector_cache import VectorCache, embed_chunks
from .services import ServiceError

LOGGER = logging.getLogger(__name__)


def preview(report: dict, inventory: dict, cache: VectorCache) -> dict:
    documents = report["documents"]
    added = sorted(set(documents) - set(inventory))
    removed = sorted(set(inventory) - set(documents))
    changed = sorted(
        name
        for name in documents
        if name in inventory and documents[name]["revision"] != inventory[name]
    )
    missing = {}
    for name in added + changed:
        for chunk in documents[name]["chunks"]:
            key = cache.vector_key(chunk["text"])
            if not cache.has_vector(key):
                missing[key] = chunk["text"]
    return {
        "root": report["root"],
        "added": added,
        "changed": changed,
        "removed": removed,
        "unchanged": len(documents) - len(added) - len(changed),
        "documents": len(documents),
        "chunks": sum(
            document.get("chunk_count", len(document["chunks"])) for document in documents.values()
        ),
        "new_vectors": len(missing),
        "new_embedding_characters": sum(len(text) for text in missing.values()),
        "warnings": report["warnings"],
        "failures": report["failures"],
    }


def copy_unchanged(store, target, previous, unchanged, dimension, progress):
    copied = 0
    batch = []
    vectors = []
    for point in store.scroll(previous, vectors=True):
        payload = point["payload"]
        if payload["source_path"] not in unchanged:
            continue
        vector = point.get("vector")
        if (
            not isinstance(vector, list)
            or len(vector) != dimension
            or any(type(value) not in (int, float) or not math.isfinite(value) for value in vector)
        ):
            raise ServiceError("已有文档向量格式错误，本次未发布")
        batch.append(payload)
        vectors.append(vector)
        if len(batch) == 10:
            target.upsert(batch, vectors)
            copied += len(batch)
            progress(copied)
            batch = []
            vectors = []
    if batch:
        target.upsert(batch, vectors)
        copied += len(batch)
        progress(copied)
    return copied


def clean_older(store: DocumentStore, previous_info: dict | None) -> list[str]:
    if previous_info is None:
        return []
    older = previous_info["result"]["config"]["metadata"].get("ragent_document_previous")
    if not older:
        return []
    try:
        if not isinstance(older, str) or not older.startswith(store.alias + "_"):
            raise ServiceError("旧代次名称不属于文档库")
        aliases = store.control("GET", "/aliases")["result"]["aliases"]
        if any(item["collection_name"] == older for item in aliases):
            return []
        target = store.generation(older)
        store.validate(target)
        target._call("DELETE")
    except (ServiceError, KeyError, TypeError) as error:
        return [f"发布成功，但清理旧代次失败：{error}"]
    return []


def synchronize(
    report: dict,
    cache: VectorCache,
    embedding,
    store: DocumentStore,
    previous: str | None,
    changes: dict,
    *,
    progress: Callable[[int, int], None] | None = None,
) -> dict:
    if report["failures"]:
        raise ValueError("源目录扫描失败，本次未发布")
    if not (changes["added"] or changes["changed"] or changes["removed"]):
        return {**changes, "status": "unchanged", "generation": previous, "embedding_characters": 0}
    started = time.monotonic()
    name = store.new_name()
    target = store.generation(name)
    previous_store = store.generation(previous) if previous is not None else None
    previous_info = store.validate(previous_store) if previous_store is not None else None
    dimension = None
    if previous_info is not None:
        dimension = previous_info["result"]["config"]["params"]["vectors"]["size"]
    metadata = {
        "ragent_document_schema": VERSION,
        "ragent_document_alias": store.alias,
        "ragent_document_previous": previous,
    }
    new_names = changes["added"] + changes["changed"]
    characters = 0
    count = 0
    publishing = False
    stopped = threading.Event()

    def report_count(written: int) -> None:
        if progress is not None:
            progress(written, changes["chunks"])

    try:
        report_count(0)
        if dimension is not None:
            target.ensure_collection(dimension, create=True, metadata=metadata)
        for source in new_names:
            chunks = report["documents"][source]["chunks"]
            for offset in range(0, len(chunks), 10):
                batch = chunks[offset : offset + 10]
                vectors, used = embed_chunks(batch, cache, embedding, stopped, dimension)
                characters += used
                if dimension is None:
                    dimension = len(vectors[0])
                    target.ensure_collection(dimension, create=True, metadata=metadata)
                elif any(len(vector) != dimension for vector in vectors):
                    raise ServiceError("Embedding向量维度变化，本次未发布")
                payloads = []
                for chunk in batch:
                    payload = dict(chunk)
                    # 解析诊断留在本地缓存和报告中，不放大在线分页与检索响应。
                    payload.pop("warnings", None)
                    payloads.append(payload)
                target.upsert(payloads, vectors)
                count += len(batch)
                report_count(count)
        unchanged = set(report["documents"]) - set(new_names)
        if previous_store is not None and unchanged and dimension is not None:
            count += copy_unchanged(
                store, target, previous_store, unchanged, dimension,
                lambda copied: report_count(count + copied),
            )
        if dimension is None:
            raise ValueError("没有可发布的文档或已有向量配置")
        store.validate(target, dimension)
        response = target._call("POST", "/points/count", {"exact": True})
        try:
            actual_count = response["result"]["count"]
        except (KeyError, TypeError) as error:
            raise ServiceError("Qdrant未返回有效的文档点数，本次未发布") from error
        if (
            type(actual_count) is not int
            or actual_count != changes["chunks"]
            or count != changes["chunks"]
        ):
            raise ServiceError("新集合点数核对失败，本次未发布")
        # 切换请求超时可能发生在服务端已提交之后，不能据此删除新集合。
        publishing = True
        store.publish(name, previous)
    except BaseException:
        if not publishing:
            try:
                target._call("DELETE", allow_missing=True)
            except ServiceError as error:
                LOGGER.warning("清理未发布文档集合%s失败：%s", name, error)
        else:
            LOGGER.warning("文档发布结果须检查别名%s；保留新集合%s用于核对", store.alias, name)
        raise
    warnings = clean_older(store, previous_info)
    return {
        **changes,
        "status": "published",
        "generation": name,
        "previous": previous,
        "embedding_characters": characters,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "cleanup_warnings": warnings,
    }
