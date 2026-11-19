"""预构建知识库的版本清单、流式快照传输与恢复；不调用模型。"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener, urlopen

from .services import Qdrant, ServiceError, configured_services, http_opener, request_json

DEFAULT_MANIFEST = Path(__file__).resolve().parents[1] / "config/knowledge-base.json"


def save_json(path: Path, value: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    temporary.replace(path)


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def check_download_url(url: str):
    address = urlsplit(url)
    local = address.hostname in ("localhost", "127.0.0.1", "::1")
    if address.username or address.password or not address.hostname:
        raise ValueError("下载地址必须是不含凭据的 HTTPS URL")
    if address.scheme != "https" and not (local and address.scheme == "http"):
        raise ValueError("下载地址必须使用 HTTPS；仅环回测试允许 HTTP")


def read_manifest(source: str) -> dict:
    if urlsplit(source).scheme in ("http", "https"):
        check_download_url(source)
        with urlopen(source, timeout=60) as response:
            raw = response.read(1024 * 1024 + 1)
    else:
        with Path(source).open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("版本清单超过1 MiB")
    manifest = json.loads(raw)
    try:
        snapshot = manifest["snapshot"]
        valid = (
            manifest["schema"] == 1
            and isinstance(manifest["release"], str)
            and bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", manifest["release"]))
            and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,100}", manifest["collection"]))
            and bool(re.fullmatch(r"\d+\.\d+\.\d+", manifest["qdrant_version"]))
            and manifest["embedding"]
            == {
                "provider": "aliyun-bailian",
                "model": "text-embedding-v4",
                "dimension": 1024,
                "distance": "Cosine",
            }
            and type(manifest["points"]) is int
            and manifest["points"] > 0
            and isinstance(manifest["metadata"], dict)
            and manifest["metadata"]["ragent_manual_complete"] is True
            and bool(manifest["metadata"]["ragent_manual_snapshot"])
            and bool(re.fullmatch(r"[A-Za-z0-9_.-]+\.snapshot", snapshot["filename"]))
            and bool(re.fullmatch(r"[a-f0-9]{64}", snapshot["sha256"]))
            and type(snapshot["bytes"]) is int
            and snapshot["bytes"] > 0
        )
    except (KeyError, TypeError):
        valid = False
    if not valid:
        raise ValueError("知识库版本清单格式或模型不受支持")
    return manifest


def server_version(store: Qdrant) -> str:
    headers = {}
    if os.environ.get("RAGENT_QDRANT_API_KEY"):
        headers["api-key"] = os.environ["RAGENT_QDRANT_API_KEY"]
    info = request_json("GET", store.base_url + "/", None, headers, 20)
    if info is None or not isinstance(info.get("version"), str):
        raise ValueError("Qdrant未返回版本")
    return info["version"]


def check_version(source: str, target: str):
    original = tuple(int(part) for part in source.split("."))
    current = tuple(int(part) for part in target.split("."))
    if not (
        len(original) == len(current) == 3
        and current[0] == original[0]
        and (
            (current[1] == original[1] and current[2] >= original[2])
            or current[1] == original[1] + 1
        )
    ):
        raise ValueError(f"快照Qdrant {source}与当前{target}不兼容，请使用发布指定版本")


def validate_collection(store: Qdrant, manifest: dict, info: dict):
    config = info["result"]["config"]
    vectors = config["params"]["vectors"]
    metadata = config.get("metadata", {})
    if (
        vectors["size"] != manifest["embedding"]["dimension"]
        or vectors["distance"] != manifest["embedding"]["distance"]
        or metadata.get("ragent_embedding_model") != manifest["embedding"]["model"]
        or metadata.get("ragent_manual_complete") is not True
        or metadata.get("ragent_manual_snapshot") != manifest["metadata"]["ragent_manual_snapshot"]
    ):
        raise ValueError("已有集合不完整或版本不同；请使用新集合恢复，不自动覆盖")
    count = store._call("POST", "/points/count", {"exact": True})["result"]["count"]
    if count != manifest["points"]:
        raise ValueError("集合点数与发布清单不符；保留现场，请使用新集合重新恢复")


DOWNLOAD_CHUNK_BYTES = 64 * 1024 * 1024


def transfer_range(opener, request, stream, start: int, end: int, total: int):
    """只接受完整文件或准确的字节区间；中断时保留已写前缀供下次续传。"""
    with opener.open(request, timeout=120) as response:
        if response.status == 206:
            expected = f"bytes {start}-{end}/{total}"
            if response.headers.get("Content-Range") != expected:
                raise ValueError("快照分段响应的Content-Range不匹配")
            length = end - start + 1
        elif response.status == 200 and start == 0:
            # 小文件服务器可能不支持Range；首次请求仍允许完整响应。
            length = total
        else:
            raise ValueError("快照服务器不支持当前断点续传")
        declared = response.headers.get("Content-Length")
        if declared is not None and int(declared) != length:
            raise ValueError("快照分段响应长度不匹配")
        received = 0
        while chunk := response.read(1024 * 1024):
            received += len(chunk)
            if received > length:
                raise ValueError("快照分段数据超过声明大小")
            stream.write(chunk)
        stream.flush()
        if received != length:
            raise OSError("快照传输中断；已保留断点，重新运行即可续传")


def download(url: str, destination: Path, size: int, digest: str, headers=None):
    check_download_url(url)
    destination.parent.mkdir(parents=True, exist_ok=True)
    started = last = time.monotonic()
    temporary = destination.with_suffix(destination.suffix + ".part")
    # 不同集合可能复用同一个快照缓存，按目标文件串行下载，避免破坏断点。
    with destination.with_suffix(destination.suffix + ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if destination.is_file() and destination.stat().st_size == size:
            if not digest or file_hash(destination) == digest:
                return 0.0
        opener = http_opener(url) if headers else build_opener()
        try:
            with temporary.open("ab") as stream:
                offset = stream.tell()
                if offset > size:
                    raise ValueError("快照断点大小超过版本清单")
                if offset:
                    print(f"从{offset / size:.1%}继续下载快照", file=sys.stderr, flush=True)
                while offset < size:
                    end = min(offset + DOWNLOAD_CHUNK_BYTES, size) - 1
                    request = Request(
                        url, headers={**(headers or {}), "Range": f"bytes={offset}-{end}"}
                    )
                    transfer_range(opener, request, stream, offset, end, size)
                    offset = stream.tell()
                    if time.monotonic() - last >= 10:
                        print(f"下载快照 {offset / size:.1%}", file=sys.stderr, flush=True)
                        last = time.monotonic()
            if digest and file_hash(temporary) != digest:
                raise ValueError("快照SHA256校验失败，已清除损坏断点")
            temporary.replace(destination)
        except ValueError:
            temporary.unlink(missing_ok=True)
            raise
    return round(time.monotonic() - started, 3)


def upload(store: Qdrant, path: Path, digest: str):
    boundary = "ragent-snapshot-upload"
    prefix = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="snapshot"; '
        'filename="knowledge.snapshot"\r\nContent-Type: application/octet-stream\r\n\r\n'
    ).encode()
    suffix = f"\r\n--{boundary}--\r\n".encode()

    def body():
        yield prefix
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                yield chunk
        yield suffix

    headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(len(prefix) + path.stat().st_size + len(suffix)),
    }
    if os.environ.get("RAGENT_QDRANT_API_KEY"):
        headers["api-key"] = os.environ["RAGENT_QDRANT_API_KEY"]
    request = Request(
        store.url + "/snapshots/upload?wait=true&priority=snapshot&checksum=" + digest,
        data=body(),
        headers=headers,
        method="POST",
    )
    with http_opener(store.url).open(request, timeout=1800) as response:
        result = json.loads(response.read(1024 * 1024))
    if result.get("result") is not True:
        raise ValueError("Qdrant未确认快照恢复完成")


@contextmanager
def restore_lock(directory: Path, store: Qdrant):
    directory.mkdir(parents=True, exist_ok=True)
    identity = hashlib.sha256(store.url.encode()).hexdigest()
    with (directory / (identity + ".lock")).open("w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def restore(store: Qdrant, source: str, snapshot_source: str = "", cache: Path | None = None):
    started = time.monotonic()
    manifest = read_manifest(source)
    if store.model != manifest["embedding"]["model"]:
        raise ValueError("当前Embedding模型与快照不一致")
    cache = cache or Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / (
        "ragent/knowledge"
    )
    with restore_lock(cache, store):
        check_version(manifest["qdrant_version"], server_version(store))
        info = store._call("GET", allow_missing=True)
        if info is not None:
            validate_collection(store, manifest, info)
            store.ensure_collection(manifest["embedding"]["dimension"])
            return {"status": "reused", "collection": store.url.rsplit("/", 1)[-1]}
        snapshot = manifest["snapshot"]
        path = cache / snapshot["filename"]
        location = snapshot_source
        if not location and urlsplit(source).scheme not in ("http", "https"):
            local = Path(source).resolve().parent / snapshot["filename"]
            if local.is_file():
                location = str(local)
        if not location:
            location = snapshot.get("url")
        download_seconds = 0.0
        if location and urlsplit(location).scheme not in ("http", "https"):
            path = Path(location).expanduser().resolve()
        elif not path.is_file():
            if not location:
                raise ValueError(
                    "知识库快照尚未发布：请设置RAGENT_KNOWLEDGE_SNAPSHOT为下载URL或本地文件"
                )
            download_seconds = download(location, path, snapshot["bytes"], snapshot["sha256"])
        if path.stat().st_size != snapshot["bytes"] or file_hash(path) != snapshot["sha256"]:
            raise ValueError("本地快照大小或SHA256不符；请移除损坏缓存后重试")
        reference = manifest.get("reference_restore_seconds")
        if isinstance(reference, (int, float)) and reference > 0:
            print(f"源机器恢复参考用时{reference:.1f}秒，实际取决于磁盘和网络。", file=sys.stderr)
        print("快照已校验，正在恢复到新集合；不会调用Embedding。", file=sys.stderr, flush=True)
        recovery_started = time.monotonic()
        upload(store, path, snapshot["sha256"])
        info = store._call("GET")
        validate_collection(store, manifest, info)
        # 不同百炼业务空间地址不同；仅对已校验发布快照绑定当前查询端点。
        metadata = {
            **info["result"]["config"]["metadata"],
            "ragent_embedding_endpoint_sha256": store.embedding_identity,
            "ragent_knowledge_release": manifest["release"],
        }
        store._call("PATCH", data={"metadata": metadata})
        store.ensure_collection(manifest["embedding"]["dimension"])
        result = {
            "status": "restored",
            "collection": store.url.rsplit("/", 1)[-1],
            "release": manifest["release"],
            "points": manifest["points"],
            "download_seconds": download_seconds,
            "restore_seconds": round(time.monotonic() - recovery_started, 3),
            "total_seconds": round(time.monotonic() - started, 3),
        }
        save_json(cache / (snapshot["sha256"] + ".restored.json"), result)
        return result


def export(store: Qdrant, directory: Path, release: str, snapshot_name: str = ""):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", release):
        raise ValueError("发布版本名称格式错误")
    directory.mkdir(parents=True, exist_ok=True)
    manifest_path = directory / "manifest.json"
    if manifest_path.exists():
        raise ValueError("输出目录已有发布清单，请使用新目录，避免覆盖发布资料")
    info = store._call("GET")
    config = info["result"]["config"]
    dimension = config["params"]["vectors"]["size"]
    store.ensure_collection(dimension)
    metadata = config["metadata"]
    if metadata.get("ragent_manual_complete") is not True:
        raise ValueError("只导出完整入库的手册集合")
    if store.model != "text-embedding-v4" or dimension != 1024:
        raise ValueError("发布工具当前仅支持百炼text-embedding-v4的1024维知识库")
    print("正在创建Qdrant集合快照，请勿同时更新知识库。", file=sys.stderr, flush=True)
    if snapshot_name:
        snapshots = store._call("GET", "/snapshots")["result"]
        created = next((item for item in snapshots if item["name"] == snapshot_name), None)
        if created is None:
            raise ValueError("指定的服务端快照不存在")
    else:
        created = store._call("POST", "/snapshots?wait=true", timeout=1800)["result"]
    filename = release + ".snapshot"
    path = directory / filename
    headers = {}
    if os.environ.get("RAGENT_QDRANT_API_KEY"):
        headers["api-key"] = os.environ["RAGENT_QDRANT_API_KEY"]
    download(
        store.url + "/snapshots/" + quote(created["name"], safe=""),
        path,
        created["size"],
        created.get("checksum", ""),
        headers,
    )
    manifest = {
        "schema": 1,
        "release": release,
        "collection": store.url.rsplit("/", 1)[-1],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "qdrant_version": server_version(store),
        "embedding": {
            "provider": "aliyun-bailian",
            "model": store.model,
            "dimension": dimension,
            "distance": "Cosine",
        },
        "chunking": ["paragraph-v2", "entry-v3"],
        "points": store._call("POST", "/points/count", {"exact": True})["result"]["count"],
        "metadata": metadata,
        "snapshot": {
            "filename": filename,
            "bytes": path.stat().st_size,
            "sha256": file_hash(path),
            "url": None,
        },
        "sources": "部署源机器的默认英文man1至man9；保留软件包版本及来源元数据",
        "license_review": "pending；核对来源与许可后方可公开分发",
    }
    save_json(manifest_path, manifest)
    (directory / "SHA256SUMS").write_text(f'{manifest["snapshot"]["sha256"]}  {filename}\n')
    return {"manifest": str(manifest_path), "snapshot": str(path), "bytes": path.stat().st_size}


def export_sources(report_path: Path, directory: Path, overrides_path: Path | None = None):
    """配套保存扫描来源和已有版权文本；缺失项仍须人工核对。"""
    manifest_path = directory / "manifest.json"
    manifest = read_manifest(str(manifest_path))
    report = json.loads(report_path.read_text())
    if (
        report.get("complete") is not True
        or report.get("snapshot_sha256") != manifest["metadata"]["ragent_manual_snapshot"]
    ):
        raise ValueError("来源报告不完整或不属于本次快照正文版本")
    overrides = json.loads(overrides_path.read_text()) if overrides_path else {}
    if not isinstance(overrides, dict):
        raise ValueError("许可补充清单必须按软件包命名")
    licenses = directory / "licenses"
    licenses.mkdir(exist_ok=True)
    records = []
    unresolved = 0
    for document in report["manuals"]:
        record = {}
        for key in (
            "source",
            "source_path",
            "source_sha256",
            "aliases",
            "package",
            "package_version",
            "license_file",
            "metadata_warnings",
        ):
            record[key] = document[key]
        license_path = document["license_file"]
        override = overrides.get(document["package"])
        if not license_path and override:
            if override["package_version"] != document["package_version"]:
                raise ValueError("上游许可补充与扫描的软件包版本不匹配")
            license_path = override["license_file"]
            record["license_origin"] = override["license_url"]
            record["upstream_source"] = override["source_url"]
            notice = Path(override["notice_file"]).read_bytes()
            notice_name = hashlib.sha256(notice).hexdigest() + ".notice.txt"
            (licenses / notice_name).write_bytes(notice)
            record["bundled_notice"] = "licenses/" + notice_name
        record["bundled_license"] = None
        if license_path and Path(license_path).is_file():
            content = Path(license_path).read_bytes()
            name = hashlib.sha256(content).hexdigest() + ".txt"
            if not (licenses / name).exists():
                (licenses / name).write_bytes(content)
            record["bundled_license"] = "licenses/" + name
        else:
            unresolved += 1
        records.append(record)
    save_json(
        directory / "sources.json",
        {
            "manuals": records,
            "unresolved_license_documents": unresolved,
            "review_status": "pending；归档已有版权说明不等于已完成人工分发许可核对",
        },
    )
    manifest["source_inventory"] = "sources.json"
    manifest["unresolved_license_documents"] = unresolved
    save_json(manifest_path, manifest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    exporting = commands.add_parser("export", help="导出本机知识库快照，不上传")
    exporting.add_argument("--output", type=Path, required=True)
    exporting.add_argument("--release", required=True)
    exporting.add_argument("--source-report", type=Path, help="配套归档匹配的扫描报告及版权文本")
    exporting.add_argument("--snapshot-name", default="", help="复用已创建的服务端快照")
    exporting.add_argument("--license-overrides", type=Path, help="按软件包版本补充上游许可")
    restoring = commands.add_parser("restore", help="恢复发布快照，已有匹配集合直接复用")
    restoring.add_argument(
        "--manifest", default=os.environ.get("RAGENT_KNOWLEDGE_MANIFEST") or str(DEFAULT_MANIFEST)
    )
    restoring.add_argument("--snapshot", default=os.environ.get("RAGENT_KNOWLEDGE_SNAPSHOT", ""))
    args = parser.parse_args()
    try:
        _, store = configured_services()
        if args.command == "export":
            result = export(store, args.output, args.release, args.snapshot_name)
            if args.source_report:
                export_sources(args.source_report, args.output, args.license_overrides)
        else:
            result = restore(store, args.manifest, args.snapshot)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ServiceError, ValueError, OSError, KeyError, TypeError) as error:
        # 下载错误不回显可能带有签名参数的URL。
        if isinstance(error, HTTPError):
            message = f"快照服务返回HTTP {error.code}"
            error.close()
        elif isinstance(error, URLError):
            message = f"快照服务连接失败：{error.reason}"
        else:
            message = str(error)
        print(f"知识库操作失败：{message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
