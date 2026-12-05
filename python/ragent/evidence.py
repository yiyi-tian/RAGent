"""在单个任务内维护检索片段编号和最终引用。"""

import re

REFERENCE = re.compile(
    r"\[证据([1-9][0-9]{0,8})(?:†L[0-9]+(?:-L[0-9]+)?)?\]"
    r"|【证据([1-9][0-9]{0,8})(?:†L[0-9]+(?:-L[0-9]+)?)?】"
)
UNBOUND_LINE_REFERENCE = re.compile(
    r"\[[0-9]+†L[0-9]+(?:-L[0-9]+)?\]|【[0-9]+†L[0-9]+(?:-L[0-9]+)?】"
)
CLOSING_FENCE_REFERENCE = re.compile(r"(?m)^([ \t]*(?:`{3,}|~{3,}))[ \t]*(?=\[证据|【证据)")


def register_evidence(sources: list[dict], result: dict) -> str:
    """复用相同片段的编号，并返回供模型阅读的检索证据。"""
    if not result["sources"]:
        return result["text"]
    numbers = {source["chunk_id"]: index for index, source in enumerate(sources, start=1)}
    excerpts = []
    seen = set()
    for source in result["sources"]:
        chunk_id = source["chunk_id"]
        if chunk_id in seen:
            continue
        seen.add(chunk_id)
        if chunk_id not in numbers:
            sources.append(source)
            numbers[chunk_id] = len(sources)
        excerpts.append(f"[证据{numbers[chunk_id]}] {source['source']}\n{source['text']}")
    return "检索证据：\n" + "\n\n".join(excerpts)


def render_citations(text: str, sources: list[dict]) -> tuple[str, list[dict]]:
    """按首次引用顺序编号。同一文档的同一页或章节共用编号。"""
    text = UNBOUND_LINE_REFERENCE.sub("", text)
    if not sources:
        return REFERENCE.sub("", text), []
    # Markdown 的闭合围栏行不能带引用，保留围栏并将编号移到下一行。
    text = CLOSING_FENCE_REFERENCE.sub(r"\1\n", text)
    numbers = {}
    selected = []
    previous_end = -1
    previous_number = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal previous_end, previous_number
        index = int(match[1] or match[2]) - 1
        if index >= len(sources):
            return ""
        source = sources[index]
        location = source.get("citation_location", source["source"])
        key = (source.get("document_id", source["chunk_id"]), location)
        if key not in numbers:
            numbers[key] = len(selected) + 1
            selected.append(
                {
                    "source": location,
                    "chunk_id": source["chunk_id"],
                    "text": source["text"],
                    "score": source["score"],
                }
            )
        number = numbers[key]
        repeated = previous_end == match.start() and previous_number == number
        previous_end = match.end()
        previous_number = number
        return "" if repeated else f"[{number}]"

    return REFERENCE.sub(replace, text), selected
