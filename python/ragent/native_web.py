"""DeepSeek服务端联网元数据与引用，不执行客户端Shell或解析搜索网页。"""

import json
from urllib.parse import urlsplit
from langchain_core.messages import AIMessage

NATIVE_WEB_TOOLS = ("deepseek_web_search", "deepseek_read_url")
WEB_CONTEXT_LIMIT = 32768


def web_context(value: object) -> dict:
    if (
        not isinstance(value, dict)
        or len(json.dumps(value, ensure_ascii=False).encode()) > WEB_CONTEXT_LIMIT
    ):
        raise ValueError("网页历史上下文非法或超过32 KiB")
    content = value.get("content")
    calls = value.get("server_tool_calls")
    if not isinstance(content, str) or "\x00" in content:
        raise ValueError("网页历史正文非法")
    if (
        not isinstance(calls, list)
        or not calls
        or not all(isinstance(call, dict) for call in calls)
    ):
        raise ValueError("网页历史缺少服务端工具记录")
    result = {"content": content, "server_tool_calls": calls}
    reasoning = value.get("reasoning_content")
    if reasoning is not None:
        if not isinstance(reasoning, str) or "\x00" in reasoning:
            raise ValueError("网页历史思考内容非法")
        result["reasoning_content"] = reasoning
    annotations = value.get("annotations")
    if annotations is not None:
        if not isinstance(annotations, list):
            raise ValueError("网页历史引用非法")
        result["annotations"] = annotations
    return result


def response_web_context(response: AIMessage) -> dict | None:
    calls = response.additional_kwargs.get("server_tool_calls")
    if not calls:
        return None
    value = {"content": response.content, "server_tool_calls": calls}
    for key in ("reasoning_content", "annotations"):
        if key in response.additional_kwargs:
            value[key] = response.additional_kwargs[key]
    # 签名不可裁剪；超出历史容量时仅保留普通回答，后续需要重新读取网页。
    if len(json.dumps(value, ensure_ascii=False).encode()) > WEB_CONTEXT_LIMIT:
        return None
    return web_context(value)


def answer_text(response: AIMessage) -> str:
    if not isinstance(response.content, str):
        raise ValueError("模型回答不是文本")
    text = response.content
    # 用户要求的纯JSON不能因补充引用而变成非法JSON；引用仍保留在原生元数据中。
    try:
        json.loads(text)
    except json.JSONDecodeError:
        pass
    except RecursionError:
        return text
    else:
        return text
    citations = []
    seen = set()
    for item in response.additional_kwargs.get("annotations", []):
        if not isinstance(item, dict) or item.get("type") != "url_citation":
            continue
        citation = item.get("url_citation")
        if not isinstance(citation, dict):
            continue
        url = citation.get("url")
        title = citation.get("title") or "网页来源"
        if not isinstance(url, str) or not isinstance(title, str):
            continue
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username:
            continue
        if any(ord(char) < 32 for char in url) or url in seen or url in text:
            continue
        seen.add(url)
        citations.append(f"- [{title}]({url})")
    if citations:
        text += "\n\n网页来源：\n" + "\n".join(citations)
    return text
