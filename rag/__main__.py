"""命令行入口：导入手册并执行独立检索。"""

import argparse
import json
from pathlib import Path
import hashlib
import sqlite3
import sys
import tempfile
import time

from .corpus import DEFAULT_CHUNKING, DEFAULT_MANUALS, prepare_manual
from .manual_scan import MAN_ROOT, ManualCache, cache_directory, scan_manuals
from .manual_import import VectorCache, estimate_vectors, import_inventory, import_lock
from .search import search_linux_manual
from .services import ServiceError, configured_services


def import_manuals(names, embedding, store, chunking=DEFAULT_CHUNKING):
    info = store._call("GET", allow_missing=True)
    if info is not None:
        try:
            metadata = info["result"]["config"].get("metadata", {})
        except (KeyError, TypeError, AttributeError) as error:
            raise ServiceError("Qdrant集合配置格式错误") from error
        if not isinstance(metadata, dict):
            raise ServiceError("Qdrant集合元数据格式错误")
        if metadata.get("ragent_manual_scope"):
            raise ValueError("全量英文集合请使用import --all；少量手册实验须指定独立集合")
    chunks = []
    for name in names:
        chunks.extend(prepare_manual(name, chunking=chunking))
    if not chunks:
        raise ValueError("没有可导入的手册")
    for offset in range(0, len(chunks), 10):
        batch = chunks[offset : offset + 10]
        vectors = embedding.embed([chunk["text"] for chunk in batch])
        store.ensure_collection(len(vectors[0]), create=True)
        if offset == 0:
            store.verify_sources(chunks)
        store.upsert(batch, vectors)
    sources = {}
    for chunk in chunks:
        sources.setdefault(
            chunk["source"],
            {
                key: chunk[key]
                for key in ("source", "language", "package", "package_version", "license_file")
            },
        )
    return {"manuals": len(sources), "chunks": len(chunks), "sources": list(sources.values())}


def save_report(report: dict, output: Path):
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".manual-report-") as folder:
        temporary = Path(folder) / output.name
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        temporary.replace(output)


def import_english(args, embedding, store):
    if args.manuals or args.chunking != DEFAULT_CHUNKING:
        raise ValueError("--all不能与指定手册或其他分块规则组合")
    started = time.monotonic()
    print("扫描本机英文手册；首次构建可能耗时较长，已完成的缓存可复用。", file=sys.stderr)
    report = scan_manuals(args.root, args.cache_dir, args.workers)
    save_report(report, args.cache_dir / "scan-report.json")
    print(
        f"英文手册扫描完成，用时{report['elapsed_seconds']:.1f}秒；检查向量缓存。", file=sys.stderr
    )
    with import_lock(args.cache_dir, store.url):
        with VectorCache(args.cache_dir, embedding.base_url, embedding.model) as cache:
            estimate = estimate_vectors(report, cache)
            if args.dry_run:
                return {**estimate, "dry_run": True, "scan_complete": report["complete"]}
            print(json.dumps(estimate, ensure_ascii=False, indent=2), file=sys.stderr)
            if (
                args.max_new_characters is not None
                and estimate["new_embedding_characters_upper_bound"] > args.max_new_characters
            ):
                raise ValueError("待向量化字符数超过--max-new-characters上限，未调用付费接口")
            if estimate["new_vectors"] and not args.yes:
                if not sys.stdin.isatty():
                    raise ValueError("全量入库会产生API用量；请交互确认或显式使用--yes")
                answer = input("将上述新文本发送至Embedding服务并产生用量，是否继续？[y/N] ")
                if answer.strip().lower() not in ("y", "yes", "是"):
                    raise ValueError("已取消入库，未调用付费接口")
            previous = cache.elapsed("full-import", store.url)
            if previous is not None:
                print(f"上次该集合入库用时{previous:.1f}秒，仅供参考。", file=sys.stderr)

            def progress(done, total, elapsed):
                if done % 25 == 0 or done == total:
                    print(
                        f"入库进度：{done}/{total}，实际已用{elapsed:.1f}秒。",
                        file=sys.stderr,
                    )

            result = import_inventory(
                report, cache, embedding, store, progress, args.embedding_workers
            )
            result["total_elapsed_seconds"] = round(time.monotonic() - started, 3)
            print(f"知识库入库完成，用时{result['elapsed_seconds']:.1f}秒。", file=sys.stderr)
            return result


def main():
    parser = argparse.ArgumentParser(description="Linux 手册入库与检索")
    subparsers = parser.add_subparsers(dest="command", required=True)
    importer = subparsers.add_parser("import", help="导入发行版手册")
    importer.add_argument("manuals", nargs="*")
    importer.add_argument("--all", action="store_true", help="增量同步本机全部英文手册")
    importer.add_argument("--root", type=Path, default=MAN_ROOT)
    importer.add_argument("--workers", type=int, default=4)
    importer.add_argument("--embedding-workers", type=int, default=4)
    importer.add_argument("--dry-run", action="store_true", help="仅估算新增向量，不调用外部服务")
    importer.add_argument("--yes", action="store_true", help="确认本次Embedding用量")
    importer.add_argument("--max-new-characters", type=int, help="新增向量文本的字符数上限")
    importer.add_argument(
        "--chunking",
        choices=("v1", "paragraph-v2", "entry-v3", "multi-v4"),
        default=DEFAULT_CHUNKING,
    )
    importer.add_argument("--cache-dir", type=Path, default=cache_directory())
    scanner = subparsers.add_parser("scan", help="离线扫描全部本机英文手册，不调用API")
    scanner.add_argument("--root", type=Path, default=MAN_ROOT)
    scanner.add_argument("--cache-dir", type=Path, default=cache_directory())
    scanner.add_argument("--workers", type=int, default=4)
    scanner.add_argument("--output", type=Path)
    search = subparsers.add_parser("search", help="语义检索手册")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=5)
    args = parser.parse_args()
    exit_code = 0
    try:
        if args.command == "scan":
            previous_done = 0
            previous_elapsed: float | None = None

            def progress(stage, done, total, elapsed):
                nonlocal previous_done, previous_elapsed
                if stage == "discover":
                    print(f"手册发现及引用检查：{done}项，已用{elapsed:.1f}秒。", file=sys.stderr)
                    return
                if previous_elapsed is None:
                    previous_done = done
                    previous_elapsed = elapsed
                    print(f"离线扫描进度：{done}/{total}，已用{elapsed:.1f}秒。", file=sys.stderr)
                    return
                # 使用最近一段速度，避免大量缓存命中导致剩余解析时间被低估。
                remaining = (elapsed - previous_elapsed) * (total - done) / (done - previous_done)
                previous_done = done
                previous_elapsed = elapsed
                print(
                    f"离线扫描进度：{done}/{total}，已用{elapsed:.1f}秒，"
                    f"按最近处理速度预计剩余{remaining:.1f}秒。",
                    file=sys.stderr,
                )

            print("首次全量扫描可能耗时较长，不调用Embedding或模型API。", file=sys.stderr)
            report = scan_manuals(args.root, args.cache_dir, args.workers, progress)
            exit_code = 0 if report["complete"] else 2
            output = args.output or args.cache_dir / "scan-report.json"
            save_report(report, output)
            result = {
                key: value for key, value in report.items() if key not in ("items", "manuals")
            }
            result["report"] = str(output)
        else:
            embedding, store = configured_services()
            if args.command == "import":
                if args.all:
                    result = import_english(args, embedding, store)
                    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
                    return 0
                if args.dry_run or args.yes or args.max_new_characters is not None:
                    raise ValueError("--dry-run、--yes和字符上限须与--all组合")
                if not args.manuals:
                    args.manuals = list(DEFAULT_MANUALS)
                identity = hashlib.sha256(
                    json.dumps(
                        [
                            args.manuals,
                            args.chunking,
                            embedding.model,
                            embedding.base_url,
                            store.url,
                        ]
                    ).encode()
                ).hexdigest()
                with ManualCache(args.cache_dir) as cache:
                    previous = cache.elapsed("import", identity)
                    if previous is None:
                        print("首次知识库构建可能耗时较长，完成后记录实际耗时。", file=sys.stderr)
                    else:
                        print(
                            f"本次预计耗时约{previous:.1f}秒（上次同配置构建用时，仅供参考）。",
                            file=sys.stderr,
                        )
                    started = time.monotonic()
                    result = import_manuals(args.manuals, embedding, store, args.chunking)
                    elapsed = time.monotonic() - started
                    cache.record("import", identity, elapsed)
                    result["elapsed_seconds"] = round(elapsed, 3)
                    print(f"知识库构建完成，实际用时{elapsed:.1f}秒。", file=sys.stderr)
            else:
                result = search_linux_manual(args.query, embedding, store, args.limit)
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        if exit_code == 2:
            print("离线扫描存在未处理项，详见报告；未调用任何付费接口。", file=sys.stderr)
            return exit_code
    except KeyboardInterrupt:
        message = "扫描已中断，已完成的分块缓存保留。"
        if args.command != "scan":
            message = "操作已中断，已写入的数据保留，未记录为成功完成。"
        print(message, file=sys.stderr)
        return 130
    except (ServiceError, ValueError, OSError, sqlite3.Error) as error:
        print(f"RAG 失败：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
