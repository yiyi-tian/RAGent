"""在单个任务内维护检索片段编号和最终引用。"""

import re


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


def cited_sources(text: str, sources: list[dict]) -> list[dict]:
    """按正文首次引用顺序返回对应片段，忽略当前任务中不存在的编号。"""
    references = dict.fromkeys(re.findall(r"\[证据([1-9][0-9]{0,8})\]", text))
    selected = []
    for reference in references:
        index = int(reference) - 1
        if index < len(sources):
            selected.append(sources[index])
    return selected
