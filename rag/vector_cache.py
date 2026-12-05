"""用户文档导入复用的向量缓存和写入锁。"""

from contextlib import AbstractContextManager
import fcntl
import hashlib
import json
import math
import os
import threading
from pathlib import Path
import sqlite3
import struct
import sys

from .services import ServiceError


class VectorCache(AbstractContextManager):
    def __init__(self, directory: Path, endpoint: str, model: str):
        directory.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(directory / "cache.sqlite3", timeout=30)
        self.identity = json.dumps([endpoint.rstrip("/"), model])
        try:
            self.connection.execute("PRAGMA journal_mode=WAL")
            self.connection.execute("PRAGMA synchronous=NORMAL")
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS documents ("
                "cache_key TEXT PRIMARY KEY, chunks TEXT NOT NULL)"
            )
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS vectors ("
                "cache_key TEXT PRIMARY KEY, dimension INTEGER NOT NULL, vector BLOB NOT NULL)"
            )
        except sqlite3.Error:
            self.connection.close()
            raise

    def __exit__(self, exc_type, exc_value, traceback):
        self.connection.close()

    def get(self, key: str) -> list[dict] | None:
        """未命中返回None；解析失败的正文不进入缓存。"""
        row = self.connection.execute(
            "SELECT chunks FROM documents WHERE cache_key=?", (key,)
        ).fetchone()
        if row is None:
            return None
        chunks = json.loads(row[0])
        if not isinstance(chunks, list) or any(not isinstance(chunk, dict) for chunk in chunks):
            raise ValueError("文档分块缓存格式错误")
        return chunks

    def put(self, key: str, chunks: list[dict]):
        self.connection.execute(
            "INSERT OR REPLACE INTO documents VALUES (?, ?)",
            (key, json.dumps(chunks, ensure_ascii=False)),
        )
        self.connection.commit()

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
            notice = f"{label}遇到临时错误，{attempt}秒后重试（最多3次）：{error}"
            prefix = (
                "\r\x1b[2K"
                if sys.stderr.isatty() and os.environ.get("TERM") not in (None, "", "dumb")
                else ""
            )
            sys.stderr.write(f"{prefix}{notice}\n")
            sys.stderr.flush()
            if stopped.wait(attempt):
                raise
            attempt += 1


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
