"""本机客户端文档管理，复用离线同步的原子发布和向量缓存。"""

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import urlsplit
import uuid

from .document_import import preview, synchronize
from .document_store import (
    DEFAULT_DOCUMENT_COLLECTION,
    configured_document_store,
    document_collection,
)
from .documents import load_document, scan_documents
from .manual_import import VectorCache, import_lock
from .services import ServiceError, configured_services, request_json


def check_agent(config_path: Path, host: str, port: int, identity: str):
    config = json.loads(config_path.read_text())
    address = urlsplit(config["agent_url"])
    if (
        config.get("port") != port
        or address.scheme != "http"
        or address.hostname not in ("127.0.0.1", "localhost")
        or address.path not in ("/agent", "/tasks")
        or address.username is not None
        or address.query
        or address.fragment
    ):
        raise ValueError("仅支持与客户端同机且由当前配置启动的 Agent")
    health = request_json("GET", f"http://{address.netloc}/health", timeout=5)
    front = request_json("GET", f"http://{host}:{port}/health", timeout=5)
    front_info = front.get("model_info") if front is not None else None
    if (
        health is None
        or health.get("documents_identity") != identity
        or not isinstance(front_info, dict)
        or front_info.get("documents_identity") != identity
    ):
        raise ValueError("运行中的 Agent 未使用此文档库，请核对配置并重启服务")


def inventory(store, generation):
    entries = {}
    if generation is None:
        return entries
    collection = store.generation(generation)
    store.validate(collection)
    for point in store.scroll(collection, vectors=False):
        item = point["payload"]
        key = item["source_path"]
        entry = entries.setdefault(
            key,
            {
                "document_id": item["document_id"],
                "path": item.get("managed_path", key),
                "managed": "managed_path" in item,
                "revision": item["document_revision"],
                "chunk_count": 0,
                "chunks": [],
            },
        )
        if (
            entry["revision"] != item["document_revision"]
            or entry["document_id"] != item["document_id"]
        ):
            raise ServiceError("文档清单含有混合版本或编号")
        entry["chunk_count"] += 1
    return entries


def resolve_document(entries, identifier):
    if not re.fullmatch(r"doc-[0-9a-f-]{36}", identifier):
        raise ValueError("编号无效，请使用 /docs list 显示的完整编号")
    keys = [key for key, entry in entries.items() if f"doc-{entry['document_id']}" == identifier]
    if len(keys) != 1:
        raise ValueError("文档不存在或编号不唯一，请重新运行 /docs list")
    return keys[0]


def display_path(path: str) -> str:
    return "".join(
        character if character.isprintable() else repr(character)[1:-1] for character in path
    )


def list_documents(alias, entries):
    print(f"文档库 {alias}")
    if not entries:
        print("暂未导入文档。")
    for entry in sorted(entries.values(), key=lambda item: item["path"]):
        path = display_path(entry["path"])
        print(f"doc-{entry['document_id']}  {entry['chunk_count']} 片段  {path}")


def selected_path(value):
    path = Path(value).expanduser()
    if path.is_symlink():
        raise ValueError("不导入符号链接")
    return path.resolve(strict=True)


def add_document(document, path, key, identifier):
    # 对已有文档保留存储键和编号；路径改变时仍需发布新的定位信息。
    revision = hashlib.sha256((document["revision"] + "\n" + str(path)).encode()).hexdigest()
    for index, chunk in enumerate(document["chunks"]):
        location = chunk["source"].partition("，")[2]
        if "page" in chunk:
            location = f"第{chunk['page']}页"
        elif "line_start" in chunk:
            location = f"{chunk['section'] or '正文'}，行{chunk['line_start']}–{chunk['line_end']}"
        chunk.update(
            source=f"{path.name}，{location}",
            source_path=key,
            managed_path=str(path),
            document_id=identifier,
            document_revision=revision,
            chunk_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{key}\n{revision}\n{index}")),
        )
    return {"chunks": document["chunks"], "revision": revision}


def ensure_new_path(entries, path, relative, ignored=None):
    for key, entry in entries.items():
        if key == ignored:
            continue
        if entry["path"] == str(path) or (not entry["managed"] and key == relative):
            raise ValueError(
                f"{display_path(str(path))} 已有导入记录，请使用 /docs update doc-{entry['document_id']}"
            )


def prepare_changes(verb, argument, entries, cache):
    report = {
        "root": str(Path.cwd()),
        "documents": dict(entries),
        "warnings": [],
        "failures": [],
    }
    documents = report["documents"]
    if verb == "remove":
        key = resolve_document(entries, argument)
        del documents[key]
    elif verb == "update":
        parts = argument.split(maxsplit=1)
        if len(parts) != 2:
            raise ValueError("用法 /docs update <编号> <新版文件>")
        key = resolve_document(entries, parts[0])
        path = selected_path(parts[1])
        if not path.is_file():
            raise ValueError("更新只接受一个 PDF 或 Markdown 文件")
        ensure_new_path(entries, path, path.name, key)
        document = load_document(path, path.name, cache)
        documents[key] = add_document(document, path, key, entries[key]["document_id"])
    else:
        path = selected_path(argument)
        if path.is_dir():
            scanned = scan_documents(path, cache)
            if scanned["failures"]:
                failed = display_path(scanned["failures"][0]["source"])
                raise ValueError(f"目录中有文档无法解析，本次未导入：{failed}")
            candidates = scanned["documents"]
        elif path.is_file():
            candidates = {path.name: load_document(path, path.name, cache)}
        else:
            raise ValueError("仅支持普通文件或目录")
        if not candidates:
            raise ValueError("没有找到 PDF 或 Markdown 文档")
        for relative, document in candidates.items():
            file = path / relative if path.is_dir() else path
            ensure_new_path(entries, file, relative)
            identifier = str(uuid.uuid4())
            key = "docs/" + identifier
            documents[key] = add_document(document, file, key, identifier)
    return report


def manage(config_path, host, port, verb, argument):
    if not ipaddress.ip_address(host).is_loopback:
        raise ValueError("/docs 仅支持同机部署，请在服务端所在主机运行客户端")
    alias = document_collection()
    if alias == DEFAULT_DOCUMENT_COLLECTION:
        raise ValueError("请为 RAGENT_DOCUMENTS_COLLECTION 配置非默认名称后重启 Agent")
    embedding, manual = configured_services()
    store = configured_document_store(embedding, manual)
    check_agent(config_path, host, port, store.identity())
    cache_home = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "ragent"
    with import_lock(cache_home / "document-locks", store.url):
        previous = store.current()
        entries = inventory(store, previous)
        if verb == "list":
            list_documents(alias, entries)
            return
        with VectorCache(cache_home / "documents", embedding.base_url, embedding.model) as cache:
            report = prepare_changes(verb, argument, entries, cache)
            changes = preview(
                report, {key: entry["revision"] for key, entry in entries.items()}, cache
            )
            if not any(changes[key] for key in ("added", "changed", "removed")):
                print("文档内容和路径均无变化。")
                return
            print(f"文档库 {alias}")
            for action, label in (("added", "新增"), ("changed", "替换"), ("removed", "移除")):
                for key in changes[action]:
                    entry = entries[key] if action == "removed" else report["documents"][key]
                    chunk = entry["chunks"][0] if entry["chunks"] else entry
                    path = display_path(chunk.get("managed_path", entry.get("path", key)))
                    count = entry.get("chunk_count", len(entry["chunks"]))
                    print(f"{label} doc-{chunk['document_id']}  {count} 片段  {path}")
                    if action != "removed":
                        for warning in chunk.get("warnings", []):
                            print(f"解析提示 {display_path(warning)}")
            print(f"预计新增向量化 {changes['new_embedding_characters']} 字符")
            if not sys.stdin.isatty() or input("是否执行？[y/N] ").strip().lower() not in {
                "y",
                "yes",
                "是",
            }:
                print("已取消，文档库未修改。")
                return
            check_agent(config_path, host, port, store.identity())
            print("正在更新文档索引…", flush=True)
            result = synchronize(report, cache, embedding, store, previous, changes)
            for warning in result.get("cleanup_warnings", []):
                print(display_path(warning), file=sys.stderr)
            print("文档库已更新，可立即检索。")


def main():
    if len(sys.argv) != 5:
        print("文档管理入口参数无效", file=sys.stderr)
        return 2
    _, config_path, host, port, command = sys.argv
    parts = command.split(maxsplit=1)
    if not parts or parts[0] not in {"list", "import", "update", "remove"}:
        print("文档指令无效，请输入 /docs help", file=sys.stderr)
        return 2
    verb = parts[0]
    argument = parts[1] if len(parts) == 2 else ""
    if (verb == "list") == bool(argument):
        print("参数无效，请输入 /docs help", file=sys.stderr)
        return 2
    os.umask(0o077)
    try:
        manage(Path(config_path), host, int(port), verb, argument)
    except KeyboardInterrupt:
        print("\n文档操作已中断，请用 /docs list 核对。")
        return 130
    except (EOFError, OSError, ValueError, KeyError, ServiceError, sqlite3.Error) as error:
        print(f"文档操作失败：{display_path(str(error))}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
