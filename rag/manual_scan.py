"""扫描本机英文手册并缓存离线分块；不连接向量库或云端服务。"""

import bz2
from bisect import bisect_right
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
import gzip
import hashlib
import json
import lzma
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import zlib

from .chunking import manual_chunks
from .corpus import MAN_ROOT, render_manual
from .entries import entry_chunks

# 分块或渲染规则变化时同步提升版本，避免复用不兼容缓存。
CACHE_VERSION = "english-man-scan-v2"
COMPRESSION = (".gz", ".bz2", ".xz", ".lzma", ".zst", ".Z")
MANUAL_NAME = re.compile(r"(.+)\.([1-9][A-Za-z0-9]*)$")


def cache_directory() -> Path:
    root = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return root / "ragent" / "manuals"


class ManualCache(AbstractContextManager):
    """单个构建进程持有连接；每本手册提交一次，中断后可复用已完成结果。"""

    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(directory / "cache.sqlite3", timeout=30)
        try:
            self.connection.execute("PRAGMA journal_mode=WAL")
            # 离线缓存可以重建，避免为每本手册同步刷盘；事务仍保持原子性。
            self.connection.execute("PRAGMA synchronous=NORMAL")
            self.connection.executescript(
                "CREATE TABLE IF NOT EXISTS documents ("
                "cache_key TEXT PRIMARY KEY, chunks TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS timings ("
                "kind TEXT NOT NULL, identity TEXT NOT NULL, elapsed REAL NOT NULL, "
                "completed_at REAL NOT NULL, PRIMARY KEY(kind, identity));"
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
            raise ValueError("本机手册分块缓存格式错误")
        return chunks

    def put(self, key: str, chunks: list[dict]):
        self.connection.execute(
            "INSERT OR REPLACE INTO documents VALUES (?, ?)",
            (key, json.dumps(chunks, ensure_ascii=False)),
        )
        self.connection.commit()

    def elapsed(self, kind: str, identity: str) -> float | None:
        row = self.connection.execute(
            "SELECT elapsed FROM timings WHERE kind=? AND identity=?", (kind, identity)
        ).fetchone()
        return None if row is None else float(row[0])

    def record(self, kind: str, identity: str, elapsed: float):
        self.connection.execute(
            "INSERT OR REPLACE INTO timings VALUES (?, ?, ?, ?)",
            (kind, identity, elapsed, time.time()),
        )
        self.connection.commit()


def manual_identity(path: Path) -> tuple[str, str]:
    name = path.name
    for suffix in COMPRESSION:
        if name.endswith(suffix):
            name = name[: -len(suffix)]
            break
    match = MANUAL_NAME.fullmatch(name)
    if match is None or path.parent.name not in ("man", "man" + match[2][0]):
        raise ValueError("文件名或目录不属于第1至9节手册")
    return match[1], match[2]


def source_text(path: Path) -> str:
    opener = {".gz": gzip.open, ".bz2": bz2.open, ".xz": lzma.open, ".lzma": lzma.open}
    if path.suffix in opener:
        with opener[path.suffix](path, "rb") as stream:
            data = stream.read(64 * 1024 * 1024 + 1)
    elif path.suffix in (".zst", ".Z"):
        program = "zstd" if path.suffix == ".zst" else "gzip"
        result = subprocess.run(
            [program, "-cd", "--", str(path)], capture_output=True, check=True, timeout=15
        )
        data = result.stdout
    else:
        with path.open("rb") as stream:
            data = stream.read(64 * 1024 * 1024 + 1)
    if len(data) > 64 * 1024 * 1024:
        raise ValueError("单页解压后超过64 MiB，未处理")
    return data.decode("utf-8", errors="surrogateescape")


def compressed_path(path: Path) -> Path:
    """兼容发行包中指向未压缩名称的链接，不修改系统手册。"""
    seen = set()
    for _ in range(64):
        resolved = path.resolve(strict=False)
        if resolved.exists():
            return resolved
        if resolved in seen:
            raise ValueError("压缩手册引用形成循环")
        seen.add(resolved)
        base = resolved
        for suffix in COMPRESSION:
            if str(base).endswith(suffix):
                base = Path(str(base)[: -len(suffix)])
                break
        candidates = [base]
        candidates.extend(Path(str(base) + suffix) for suffix in COMPRESSION)
        for candidate in candidates:
            if candidate.exists():
                return candidate.resolve(strict=True)
        # 目标如cpp-13.1.gz缺失时，cpp-13.1本身仍可能是另一条未压缩链接。
        if base.is_symlink():
            path = base
            continue
        raise FileNotFoundError(f"手册及对应压缩正文不存在：{resolved}")
    raise ValueError("压缩手册引用超过64层")


def english_path(path: Path, root: Path) -> Path:
    path = compressed_path(path)
    _, section = manual_identity(path)
    if path.is_relative_to(root):
        relative = path.relative_to(root)
        if len(relative.parts) != 2 or path.parent.name != "man" + section[0]:
            raise ValueError("引用目标位于翻译或非手册目录")
    elif path.parent.name != "man" and path.parent.parent.name != "man":
        raise ValueError("外部引用目标不属于默认语言man目录")
    return path


def resolve_manual(path: Path, root: Path) -> tuple[Path, str]:
    seen = set()
    for _ in range(64):
        path = english_path(path, root)
        if path in seen:
            raise ValueError("手册引用形成循环")
        seen.add(path)
        text = source_text(path)
        lines = []
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith(('.\\"', "'\\\"", '\\"')):
                lines.append(line)
        # 只有完整转发页作为别名；正文中的.so交由man解析，另行登记依赖。
        if len(lines) != 1 or not lines[0].startswith(".so "):
            return path, text
        target = lines[0][4:].strip()
        path = reference_target(path, target, root)
    raise ValueError("手册引用超过64层")


def reference_target(path: Path, target: str, root: Path) -> Path:
    first = Path(target).parts[0] if Path(target).parts else ""
    section_path = first in {f"man{number}" for number in range(1, 10)}
    base = path.parent if path.parent.name == "man" else path.parent.parent
    bases = [base] if base == root else [base, root]
    candidates = []
    for directory in bases if section_path else [path.parent]:
        candidate = directory / target
        candidates.append(candidate)
        for suffix in COMPRESSION:
            candidates.append(Path(str(candidate) + suffix))
    for item in candidates:
        if item.exists() or item.is_symlink():
            return english_path(item, root)
    raise ValueError(f"引用目标不存在：{target}")


def source_digest(path: Path, text: str, root: Path, active: set[Path]) -> str:
    if path in active or len(active) >= 64:
        raise ValueError("手册正文引用形成循环或超过64层")
    active = active | {path}
    dependencies = []
    for line in text.splitlines():
        match = re.fullmatch(r"\.so\s+(\S+)\s*", line.strip())
        if match is not None:
            target = reference_target(path, match[1], root)
            digest = source_digest(target, source_text(target), root, active)
            dependencies.append((str(target), digest))
    body_hash = hashlib.sha256(text.encode("utf-8", errors="surrogateescape")).hexdigest()
    return hashlib.sha256(json.dumps([body_hash, dependencies]).encode()).hexdigest()


def package_catalog(root: Path, external: list[str] | None = None) -> tuple[dict, str]:
    paths = [str(root / "man[1-9]" / "*")]
    if external:
        paths.extend(external)
    try:
        owners = subprocess.run(
            ["dpkg-query", "-S", *paths],
            capture_output=True,
            text=True,
            timeout=30,
        )
        versions = subprocess.run(
            ["dpkg-query", "-W", "-f=${binary:Package}\t${Version}\n"],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return {}, f"软件包来源查询不可用：{error}"
    version_map = {}
    for line in versions.stdout.splitlines():
        if "\t" in line:
            name, version = line.split("\t", 1)
            version_map[name] = version
    catalog = {}
    for line in owners.stdout.splitlines():
        if ": " not in line:
            continue
        package, filename = line.rsplit(": ", 1)
        package = package.split(", ")[0]
        copyright_path = Path("/usr/share/doc") / package.split(":")[0] / "copyright"
        catalog[filename] = {
            "package": package,
            "package_version": version_map.get(package, ""),
            "license_file": str(copyright_path) if copyright_path.is_file() else "",
        }
    return catalog, owners.stderr.strip() if owners.returncode else ""


def link_neighbors(chunks: list[dict]):
    """相邻关系遵守正文顺序，不能越过其他章节连接重复出现的同名标题。"""
    groups = defaultdict(list)
    for chunk in chunks:
        chunk.pop("previous_chunk_id", None)
        chunk.pop("next_chunk_id", None)
        groups[(chunk["chunking_version"], chunk.get("entry_start"))].append(chunk)
    for group in groups.values():
        for index, chunk in enumerate(group):
            if index and group[index - 1]["section"] == chunk["section"]:
                chunk["previous_chunk_id"] = group[index - 1]["chunk_id"]
            if index + 1 < len(group) and group[index + 1]["section"] == chunk["section"]:
                chunk["next_chunk_id"] = group[index + 1]["chunk_id"]


def linked_chunks(manual: dict) -> list[dict]:
    chunks = manual_chunks(manual) + entry_chunks(manual)
    link_neighbors(chunks)
    heads = {}
    coarse = []
    for chunk in chunks:
        if chunk["chunking_version"] == "paragraph-v2":
            coarse.append(chunk)
        else:
            heads.setdefault(chunk["entry_start"], chunk["chunk_id"])
    coarse.sort(key=lambda chunk: chunk["start"])
    ends = [chunk["end"] for chunk in coarse]
    for chunk in chunks:
        for key in ("manual_name", "man_section", "aliases", "source_path", "metadata_warnings"):
            chunk[key] = manual[key]
        if chunk["chunking_version"] != "entry-v3":
            continue
        chunk["entry_head_chunk_id"] = heads[chunk["entry_start"]]
        best = None
        overlap = 0
        for index in range(bisect_right(ends, chunk["start"]), len(coarse)):
            parent = coarse[index]
            if parent["start"] >= chunk["end"]:
                break
            size = min(parent["end"], chunk["end"]) - max(parent["start"], chunk["start"])
            if size > overlap:
                best, overlap = parent, size
        if best is not None:
            chunk["parent_chunk_id"] = best["chunk_id"]
    return chunks


def prepare_document(document: dict) -> tuple[list[dict], str]:
    try:
        manual = {**document, "text": render_manual(Path(document["source_path"]))}
        if not manual["text"].strip():
            return [], "手册正文为空"
        chunks = linked_chunks(manual)
        return (chunks, "") if chunks else ([], "手册未产生有效分块")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return [], str(error)


def discover_manuals(root: Path, started: float, progress=None) -> dict:
    resolved_sources = {}
    source_fingerprints = {}
    entries = []
    documents = {}
    missing_sections = []
    directory_errors = []
    for number in range(1, 10):
        folder = root / f"man{number}"
        if not folder.exists():
            missing_sections.append(str(number))
            continue
        try:
            paths = sorted(folder.iterdir())
        except OSError as error:
            directory_errors.append({"path": str(folder), "error": str(error)})
            continue
        for path in paths:
            item = {"path": str(path), "directory_section": str(number)}
            entries.append(item)
            try:
                name, section = manual_identity(path)
                item["source"] = f"{name}({section})"
                physical_path = english_path(path, root)
                if physical_path in resolved_sources:
                    resolved, digest = resolved_sources[physical_path]
                else:
                    resolved, text = resolve_manual(physical_path, root)
                    digest = source_fingerprints.get(resolved)
                    if digest is None:
                        digest = source_digest(resolved, text, root, set())
                        source_fingerprints[resolved] = digest
                    resolved_sources[physical_path] = (resolved, digest)
                canonical_name, canonical_section = manual_identity(resolved)
                # 不同章节的同名内容保留独立身份；同节相同正文只存一份。
                identity = f"{canonical_section}:{digest}"
                item["document_id"] = identity
                item["status"] = "alias" if identity in documents else "document"
                if identity not in documents:
                    documents[identity] = {
                        "source": f"{canonical_name}({canonical_section})",
                        "manual_name": canonical_name,
                        "man_section": canonical_section,
                        "language": "en",
                        "source_path": str(resolved),
                        "aliases": [],
                        "source_sha256": digest,
                    }
                aliases = documents[identity]["aliases"]
                if item["source"] not in aliases:
                    aliases.append(item["source"])
            except (
                OSError,
                ValueError,
                RuntimeError,
                EOFError,
                lzma.LZMAError,
                zlib.error,
                subprocess.SubprocessError,
            ) as error:
                item.update(status="failed", error=str(error))
            item["kind"] = item["status"]
            if progress is not None and len(entries) % 250 == 0:
                progress("discover", len(entries), 0, time.monotonic() - started)
    external = []
    for document in documents.values():
        if not Path(document["source_path"]).is_relative_to(root):
            external.append(document["source_path"])
    catalog, catalog_warning = package_catalog(root, external)
    for document in documents.values():
        metadata = catalog.get(document["source_path"], {})
        warnings = []
        for key in ("package", "package_version", "license_file"):
            document[key] = metadata.get(key, "")
            if not document[key]:
                warnings.append(f"缺少{key}")
        document["metadata_warnings"] = warnings
    return {
        "items": entries,
        "manuals": documents,
        "missing_sections": missing_sections,
        "directory_errors": directory_errors,
        "catalog_warning": catalog_warning,
    }


def cache_documents(
    documents: dict, cache: ManualCache, workers: int, started: float, progress=None
):
    """缓存每本正文的分块，并把统计和失败原因写回发现清单。"""
    pending = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for document_id, document in documents.items():
            key = hashlib.sha256(
                json.dumps([CACHE_VERSION, document], sort_keys=True).encode()
            ).hexdigest()
            pending.append((document_id, document, key))
        processed = 0
        for offset in range(0, len(pending), workers):
            batch = pending[offset : offset + workers]
            futures = []
            for identity, document, key in batch:
                cached = cache.get(key)
                if cached is None:
                    legacy_key = hashlib.sha256(
                        json.dumps(["english-man-scan-v1", document], sort_keys=True).encode()
                    ).hexdigest()
                    cached = cache.get(legacy_key)
                    if cached is not None:
                        # 仅关联规则变化，正文和分块不变，无需重新渲染或付费向量化。
                        link_neighbors(cached)
                        cache.put(key, cached)
                future = None if cached is not None else pool.submit(prepare_document, document)
                futures.append((identity, key, cached, future))
            for identity, key, cached, future in futures:
                reused = cached is not None
                if cached is not None:
                    chunks, error = cached, ""
                else:
                    assert future is not None
                    chunks, error = future.result()
                    if not error:
                        cache.put(key, chunks)
                document = documents[identity]
                document["cache_key"] = key
                document["cached"] = reused
                document["status"] = "failed" if error else "ready"
                document["error"] = error
                document["chunks"] = len(chunks)
                document["embedding_characters"] = sum(len(chunk["text"]) for chunk in chunks)
                document["payload_bytes"] = len(json.dumps(chunks, ensure_ascii=False).encode())
                document["max_embedding_characters"] = max(
                    (len(chunk["text"]) for chunk in chunks), default=0
                )
                processed += 1
                if progress is not None and (processed % 25 == 0 or processed == len(pending)):
                    progress("render", processed, len(pending), time.monotonic() - started)


def scan_manuals(root: Path, directory: Path, workers: int = 4, progress=None) -> dict:
    """返回离线清单；progress接收stage、done、total、elapsed，不连接外部服务。"""
    if not 1 <= workers <= 16:
        raise ValueError("扫描工作线程须为1至16")
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("手册根路径必须是目录")
    started = time.monotonic()
    inventory = discover_manuals(root, started, progress)
    entries = inventory["items"]
    documents = inventory["manuals"]
    directory_errors = inventory["directory_errors"]
    fingerprint = hashlib.sha256(json.dumps(documents, sort_keys=True).encode()).hexdigest()
    with ManualCache(directory) as cache:
        cache_documents(documents, cache, workers, started, progress)
        for item in entries:
            if "document_id" in item and documents[item["document_id"]]["status"] == "failed":
                item["status"] = "failed"
                item["error"] = documents[item["document_id"]]["error"]
        statuses = Counter(item["status"] for item in entries)
        total_chunks = sum(document["chunks"] for document in documents.values())
        characters = sum(document["embedding_characters"] for document in documents.values())
        elapsed = time.monotonic() - started
        complete = not directory_errors and not statuses["failed"] and bool(documents)
        previous = cache.elapsed("scan", fingerprint)
        if complete:
            cache.record("scan", fingerprint, elapsed)
    sections = {}
    for number in range(1, 10):
        sections[str(number)] = dict(
            Counter(item["status"] for item in entries if item["directory_section"] == str(number))
        )
    return {
        "schema": CACHE_VERSION,
        "root": str(root),
        "snapshot_sha256": fingerprint,
        "complete": complete,
        "elapsed_seconds": round(elapsed, 3),
        "previous_scan_seconds": previous,
        "entries": len(entries),
        "documents": len(documents),
        "ready_documents": sum(document["status"] == "ready" for document in documents.values()),
        "failed_documents": sum(document["status"] == "failed" for document in documents.values()),
        "aliases": sum(item["kind"] == "alias" for item in entries),
        "failed": statuses["failed"],
        "chunks": total_chunks,
        "embedding_characters": characters,
        "max_embedding_characters": max(
            (document["max_embedding_characters"] for document in documents.values()), default=0
        ),
        "embedding_requests_estimate": (total_chunks + 9) // 10,
        "embedding_batch_size": 10,
        "embedding_cache_hits": 0,
        "estimated_payload_bytes": sum(
            document["payload_bytes"] for document in documents.values()
        ),
        "estimated_vector_bytes_float32": total_chunks * 1024 * 4,
        "vector_dimension_assumption": 1024,
        "cached_documents": sum(bool(document["cached"]) for document in documents.values()),
        "metadata_warning_documents": sum(
            bool(document["metadata_warnings"]) for document in documents.values()
        ),
        "missing_sections": inventory["missing_sections"],
        "directory_errors": directory_errors,
        "catalog_warning": inventory["catalog_warning"],
        "sections": sections,
        "items": entries,
        "manuals": list(documents.values()),
    }
