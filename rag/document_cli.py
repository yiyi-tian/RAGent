"""离线文档导入入口；预览不调用Embedding，失败不发布不完整索引。"""

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys

from .document_import import preview, synchronize
from .document_store import configured_document_store
from .documents import scan_documents
from .manual_import import VectorCache, import_lock
from .services import ServiceError, configured_services


def main():
    parser = argparse.ArgumentParser(description="PDF/Markdown镜像入库与用量预览")
    commands = parser.add_subparsers(dest="command", required=True)
    importer = commands.add_parser("import", help="将源目录完整同步到独立文档库")
    importer.add_argument("--root", type=Path, required=True)
    importer.add_argument("--dry-run", action="store_true")
    importer.add_argument("--yes", action="store_true")
    importer.add_argument("--max-new-characters", type=int)
    importer.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "ragent/documents",
    )
    args = parser.parse_args()
    if args.max_new_characters is not None and args.max_new_characters < 0:
        parser.error("字符预算不能为负数")
    previous_umask = os.umask(0o077)
    try:
        embedding, manual = configured_services()
        store = configured_document_store(embedding, manual)
        lock_directory = (
            Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "ragent/document-locks"
        )
        with import_lock(lock_directory, store.url):
            with VectorCache(args.cache_dir, embedding.base_url, embedding.model) as cache:
                report = scan_documents(args.root, cache)
                if report["failures"]:
                    print(json.dumps(report["failures"], ensure_ascii=False), file=sys.stderr)
                    raise ValueError("文档解析失败，未调用Embedding、未修改Qdrant")
                previous = store.current()
                changes = preview(report, store.inventory(previous), cache)
                print(json.dumps(changes, ensure_ascii=False, indent=2), flush=True)
                if args.dry_run:
                    return 0
                if (
                    args.max_new_characters is not None
                    and changes["new_embedding_characters"] > args.max_new_characters
                ):
                    raise ValueError("预计新增向量字符数超过预算，未执行")
                if not args.yes:
                    approved = False
                    if sys.stdin.isatty():
                        answer = input("将同步全部变更（含删除），是否继续？[y/N] ")
                        approved = answer.strip().lower() in ("y", "yes", "是")
                    if not approved:
                        print("已取消，本次未修改索引。")
                        return 0
                result = synchronize(report, cache, embedding, store, previous, changes)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
    except (OSError, ValueError, ServiceError, sqlite3.Error) as error:
        print(f"文档入库失败：{error}", file=sys.stderr)
        return 1
    finally:
        os.umask(previous_umask)


if __name__ == "__main__":
    raise SystemExit(main())
