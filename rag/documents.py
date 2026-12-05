"""将PDF和Markdown解析为带定位信息的文本块；不执行或下载文档内容。"""

from collections.abc import Callable
from contextlib import contextmanager, nullcontext
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import resource
import stat
import subprocess
import sys
import threading
import time
import uuid

VERSION = "document-v1"
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_TEXT_BYTES = 16 * 1024 * 1024
MAX_CHUNK_BYTES = 6000
SUFFIXES = {".pdf", ".md", ".markdown"}
NAMESPACE = uuid.UUID("fbdc9331-25ee-4d2e-8ce7-02990b33e712")


def split_text(text: str, prefix: str = "", overlap: int = 100, suffix: str = "") -> list[str]:
    """按Unicode字符分块，限额包含来源前缀；不在UTF-8字符中间截断。"""
    pieces = []
    start = 0
    while start < len(text):
        end = min(start + 1000, len(text))
        while end > start and len((prefix + text[start:end] + suffix).encode()) > MAX_CHUNK_BYTES:
            end -= 1
        if end <= start:
            raise ValueError("标题过长，无法构造有界分块")
        if end < len(text):
            boundary = text.rfind("\n", start + (end - start) // 2, end)
            if boundary >= 0:
                end = boundary + 1
        body = text[start:end].strip()
        if body:
            pieces.append(prefix + body + suffix)
        if end == len(text):
            break
        start = max(start + 1, end - overlap)
    return pieces


def parse_pdf(
    raw: bytes, *, progress: Callable[[str], None] | None = None
) -> tuple[list[dict], list[str]]:
    from io import BytesIO
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(raw))
    if reader.is_encrypted:
        raise ValueError("暂不支持加密PDF")
    page_count = len(reader.pages)
    if page_count > 1000:
        raise ValueError("PDF超过1000页")
    chunks = []
    warnings = []
    total = 0
    last_progress = time.monotonic()
    for number, page in enumerate(reader.pages, 1):
        text = (page.extract_text() or "").replace("\x00", "").strip()
        total += len(text.encode())
        if total > MAX_TEXT_BYTES:
            raise ValueError("提取正文超过16 MiB")
        if not text:
            warnings.append(f"第{number}页无可提取文字，图像内容未入库")
        else:
            for piece in split_text(text):
                chunks.append({"text": piece, "page": number})
        if progress is not None and (number == page_count or time.monotonic() - last_progress >= 2):
            percent = number * 100 // page_count
            progress(f"PDF 解析 {percent}%（{number}/{page_count} 页）")
            last_progress = time.monotonic()
    if not chunks:
        raise ValueError("PDF无可提取文字，扫描件需要OCR；本次未入库")
    return chunks, warnings


def markdown_block(text: str, prefix: str, kind: str, info: str) -> list[str]:
    if kind not in ("fence", "code_block", "table_open"):
        if len(text) <= 1000 and len((prefix + text).encode()) <= MAX_CHUNK_BYTES:
            return [prefix + text]
        return split_text(text, prefix)
    # 代码和表格优先按完整行切分；每段重复围栏或表头，不在边界引入重叠行。
    header = ""
    footer = ""
    lines = text.splitlines(keepends=True)
    if kind in ("fence", "code_block"):
        longest = 2
        for line in text.splitlines():
            stripped = line.strip()
            if stripped and set(stripped) == {"~"}:
                longest = max(longest, len(stripped))
        marker = "~" * (longest + 1)
        header = marker + info + "\n"
        footer = "\n" + marker
        if len(text) <= 1000 and len((prefix + header + text + footer).encode()) <= MAX_CHUNK_BYTES:
            return [prefix + header + text.rstrip() + footer]
    elif len(lines) >= 2:
        if len(text) <= 1000 and len((prefix + text).encode()) <= MAX_CHUNK_BYTES:
            return [prefix + text]
        header = "".join(lines[:2])
        lines = lines[2:]
    if len((prefix + header + footer).encode()) >= MAX_CHUNK_BYTES:
        raise ValueError("标题、表头或代码围栏过长，无法构造有界分块")
    result = []
    current = ""
    for line in lines:
        if current and (
            len(current + line) > 1000
            or len((prefix + header + current + line + footer).encode()) > MAX_CHUNK_BYTES
        ):
            result.append(prefix + header + current.rstrip() + footer)
            current = ""
        if len((prefix + header + line + footer).encode()) > MAX_CHUNK_BYTES:
            result.extend(split_text(line, prefix + header, overlap=0, suffix=footer))
        else:
            current += line
    if current:
        result.append(prefix + header + current.rstrip() + footer)
    return result


def merge_paragraphs(chunks: list[dict]) -> list[dict]:
    merged = []
    for chunk in chunks:
        previous = merged[-1] if merged else None
        if previous is not None and (
            previous["block_type"] == chunk["block_type"] == "paragraph_open"
            and previous["section"] == chunk["section"]
            and previous["line_end"] < chunk["line_start"]
        ):
            prefix = chunk["section"] + "\n\n" if chunk["section"] else ""
            combined = previous["text"] + "\n\n" + chunk["text"].removeprefix(prefix)
            if len(combined) <= 1000 and len(combined.encode()) <= MAX_CHUNK_BYTES:
                previous["text"] = combined
                previous["line_end"] = chunk["line_end"]
                continue
        merged.append(dict(chunk))
    return merged


def parse_markdown(raw: bytes) -> tuple[list[dict], list[str]]:
    from markdown_it import MarkdownIt

    text = raw.decode("utf-8-sig")
    if "\x00" in text:
        raise ValueError("Markdown包含NUL字符")
    if len(text.encode()) > MAX_TEXT_BYTES:
        raise ValueError("Markdown正文超过16 MiB")
    lines = text.splitlines(keepends=True)
    tokens = MarkdownIt("commonmark", {"html": False}).enable("table").parse(text)
    headings = []
    chunks = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token.type == "heading_open":
            level = int(token.tag[1:])
            heading = tokens[index].content
            while headings and headings[-1][0] >= level:
                headings.pop()
            headings.append((level, heading))
            continue
        if token.level != 0 or token.map is None or token.type in ("heading_close", "inline"):
            continue
        start, end = token.map
        section = " > ".join(value for _, value in headings)
        prefix = section + "\n\n" if section else ""
        if len(prefix.encode()) > 2000:
            raise ValueError("Markdown标题路径超过2000字节")
        body = "".join(lines[start:end]).strip()
        if token.type in ("fence", "code_block"):
            body = token.content
            # 围栏使用解析后的代码正文重建，避免把代码内的标题误当成章节。
            pieces = markdown_block(body, prefix, token.type, token.info)
        else:
            pieces = markdown_block(body, prefix, token.type, "")
        for piece in pieces:
            if len(piece.encode()) > MAX_CHUNK_BYTES:
                raise ValueError("Markdown分块超过6000字节")
            if piece.strip():
                chunks.append(
                    {
                        "text": piece,
                        "section": section,
                        "line_start": start + 1,
                        "line_end": end,
                        "block_type": token.type,
                    }
                )
    if not chunks:
        raise ValueError("Markdown没有可索引的正文")
    return merge_paragraphs(chunks), []


@contextmanager
def progress_pipe(update: Callable[[str], None]):
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, encoding="utf-8") as reader:
        def forward() -> None:
            for line in reader:
                update(line.rstrip("\n"))

        worker = threading.Thread(target=forward)
        worker.start()
        try:
            yield write_fd
        finally:
            os.close(write_fd)
            worker.join()


def parse_isolated(
    raw: bytes, suffix: str, *, progress: Callable[[str], None] | None = None
) -> tuple[list[dict], list[str]]:
    arguments = [sys.executable, "-m", "rag.documents", suffix]
    # 页数经独立管道返回，保持 JSON 和解析器诊断的边界。
    channel = progress_pipe(progress) if progress is not None and suffix == ".pdf" else nullcontext()
    try:
        with channel as progress_fd:
            descriptors = () if progress_fd is None else (progress_fd,)
            if descriptors:
                arguments.append(str(descriptors[0]))
            result = subprocess.run(
                arguments,
                cwd=Path(__file__).resolve().parent.parent,
                input=raw,
                capture_output=True,
                pass_fds=descriptors,
                timeout=120,
                check=False,
            )
    except subprocess.TimeoutExpired as error:
        raise ValueError("文档解析超过120秒") from error
    if result.returncode != 0:
        detail = (result.stderr or b"").decode(errors="replace").strip()[-1000:]
        raise ValueError(f"解析进程失败（退出码{result.returncode}）：{detail}")
    data = json.loads(result.stdout)
    if "error" in data:
        raise ValueError(data["error"])
    return data["chunks"], data["warnings"]


def load_document(
    path: Path, relative: str, cache, *, progress: Callable[[str], None] | None = None
) -> dict:
    if path.suffix.lower() not in SUFFIXES:
        raise ValueError("仅支持 PDF 和 Markdown")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        status = os.fstat(stream.fileno())
        if not stat.S_ISREG(status.st_mode) or status.st_size > MAX_FILE_BYTES:
            raise ValueError("只支持不超过50 MiB的普通文件")
        raw = stream.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError("文件超过50 MiB")
    digest = hashlib.sha256(raw).hexdigest()
    parser = "pypdf" if path.suffix.lower() == ".pdf" else "markdown-it-py"
    parser_version = parser + "-" + version(parser)
    revision = hashlib.sha256(
        (VERSION + parser_version + path.suffix.lower() + digest).encode()
    ).hexdigest()
    key = hashlib.sha256((relative + revision).encode()).hexdigest()
    chunks = cache.get(key)
    if chunks is None:
        parsed, notes = parse_isolated(raw, path.suffix.lower(), progress=progress)
        chunks = []
        for index, part in enumerate(parsed):
            location = (
                f"第{part['page']}页"
                if "page" in part
                else (f"{part['section'] or '正文'}，" f"行{part['line_start']}–{part['line_end']}")
            )
            chunks.append(
                {
                    **part,
                    "source": f"{relative}，{location}",
                    "source_path": relative,
                    "document_id": str(uuid.uuid5(NAMESPACE, relative)),
                    "document_revision": revision,
                    "document_sha256": digest,
                    "document_type": ("pdf" if path.suffix.lower() == ".pdf" else "markdown"),
                    "chunking_version": VERSION,
                    "parser_version": parser_version,
                    "chunk_id": str(uuid.uuid5(NAMESPACE, f"{relative}\n{revision}\n{index}")),
                    "warnings": notes if index == 0 else [],
                }
            )
        cache.put(key, chunks)
    if not chunks:
        raise ValueError("文档分块缓存为空，请删除对应文档缓存后重试")
    return {"revision": revision, "chunks": chunks}


def scan_documents(root: Path, cache, *, progress: Callable[[str], None] | None = None) -> dict:
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("--root必须是已存在的目录")
    documents = {}
    failures = []
    warnings = []

    def walk_error(error):
        failures.append({"source": str(error.filename), "message": str(error)[:1000]})

    for directory, folders, files in os.walk(root, followlinks=False, onerror=walk_error):
        for folder in folders:
            if (Path(directory) / folder).is_symlink():
                failures.append(
                    {
                        "source": str((Path(directory) / folder).relative_to(root)),
                        "message": "不导入符号链接目录",
                    }
                )
        folders[:] = sorted(name for name in folders if not (Path(directory) / name).is_symlink())
        for name in sorted(files):
            path = Path(directory) / name
            if path.suffix.lower() not in SUFFIXES:
                continue
            relative = path.relative_to(root).as_posix()
            try:
                document = load_document(path, relative, cache, progress=progress)
                documents[relative] = document
                for note in document["chunks"][0]["warnings"]:
                    warnings.append({"source": relative, "message": note})
            except (OSError, ValueError) as error:
                failures.append({"source": relative, "message": str(error)[:1000]})
    return {"root": str(root), "documents": documents, "failures": failures, "warnings": warnings}


def main():
    # 子进程只负责解析；总量和墙钟限制由父进程再次约束。
    resource.setrlimit(resource.RLIMIT_AS, (1024**3, 1024**3))
    resource.setrlimit(resource.RLIMIT_CPU, (120, 120))
    try:
        raw = sys.stdin.buffer.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            raise ValueError("文件超过50 MiB")
        suffix = sys.argv[1]
        if suffix == ".pdf":
            if len(sys.argv) > 2:
                with os.fdopen(int(sys.argv[2]), "w") as stream:
                    chunks, warnings = parse_pdf(
                        raw, progress=lambda text: print(text, file=stream, flush=True)
                    )
            else:
                chunks, warnings = parse_pdf(raw)
        else:
            chunks, warnings = parse_markdown(raw)
        print(json.dumps({"chunks": chunks, "warnings": warnings}, ensure_ascii=False))
    except Exception as error:
        # 解析隔离进程须返回原始错误原因；不把失败文档当成空文档发布。
        print(json.dumps({"error": f"{type(error).__name__}: {str(error)[:1000]}"}))


if __name__ == "__main__":
    main()
