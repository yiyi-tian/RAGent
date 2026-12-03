"""在线请求的正文增量传输。"""

import json
from collections.abc import Awaitable, Callable
from contextvars import ContextVar

from aiohttp import web
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage

from .errors import ModelError
from .native_web import answer_text

MEDIA_TYPE = "application/x-ndjson"
TextSink = Callable[[str], Awaitable[None]]
SINK: ContextVar[TextSink | None] = ContextVar("answer_sink", default=None)
EMIT_MODEL_TEXT: ContextVar[TextSink | None] = ContextVar("model_text_sink", default=None)


async def invoke_answer(model, messages: list[BaseMessage], draft: AIMessage | None = None):
    sink = SINK.get()
    if draft is not None:
        messages = [
            *messages,
            draft,
            SystemMessage(content="根据已有草稿和事实直接给出最终正文，保留事实和来源。"),
        ]
    if sink is None:
        return await model.ainvoke(messages, [])
    emitted = []

    async def emit(text: str):
        await sink(text)
        emitted.append(text)

    token = EMIT_MODEL_TEXT.set(emit)
    try:
        response = await model.ainvoke(messages, [])
    finally:
        EMIT_MODEL_TEXT.reset(token)
    if draft is not None:
        annotations = draft.additional_kwargs.get("annotations")
        if annotations:
            response.additional_kwargs.setdefault("annotations", annotations)
    rendered = answer_text(response)
    prefix = "".join(emitted)
    if not rendered.startswith(prefix):
        raise ModelError("UPSTREAM_UNAVAILABLE", "流式正文与最终回答不一致")
    await sink(rendered[len(prefix) :])
    return response


@web.middleware
async def stream_response(request, handler):
    if request.path not in ("/agent", "/tasks") or request.headers.get("Accept") != MEDIA_TYPE:
        return await handler(request)
    response = web.StreamResponse(headers={"Content-Type": MEDIA_TYPE, "Cache-Control": "no-store"})
    sent_bytes = 0

    async def emit(text: str):
        nonlocal sent_bytes
        if not text:
            return
        data = (json.dumps({"delta": text}, ensure_ascii=False) + "\n").encode()
        sent_bytes += len(data)
        if sent_bytes > 1024 * 1024:
            raise ValueError("流式正文超过传输上限")
        if not response.prepared:
            await response.prepare(request)
        await response.write(data)

    token = SINK.set(emit)
    try:
        final = await handler(request)
    finally:
        SINK.reset(token)
    if not response.prepared:
        return final
    await response.write(final.body + b"\n")
    await response.write_eof()
    return response
