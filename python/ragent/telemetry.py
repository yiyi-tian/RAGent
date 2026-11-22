"""每次HTTP处理独立统计模型用量；不会跨客户端共享计数。"""

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
import json
import os
from typing import TYPE_CHECKING

from aiohttp import web
from langchain_core.messages import AIMessage, BaseMessage

if TYPE_CHECKING:
    from .model import Model


def context_window_tokens() -> int:
    value = int(os.environ.get("RAGENT_CONTEXT_WINDOW_TOKENS", "0"))
    if not 0 <= value <= 2**63 - 1:
        raise ValueError("RAGENT_CONTEXT_WINDOW_TOKENS须为非负整数，0表示未知")
    return value


@dataclass
class ModelUsage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    complete: bool = True
    last_input_tokens: int | None = None

    def record(self, response: AIMessage | None):
        self.calls += 1
        self.last_input_tokens = None
        if response is None:
            self.complete = False
            return
        usage = response.usage_metadata
        if usage is None:
            self.complete = False
            return
        incoming = usage.get("input_tokens")
        outgoing = usage.get("output_tokens")
        if (
            type(incoming) is not int
            or type(outgoing) is not int
            or not 0 <= incoming <= 2**63 - 1
            or not 0 <= outgoing <= 2**63 - 1
        ):
            self.complete = False
            return
        self.input_tokens += incoming
        self.output_tokens += outgoing
        # 原生联网可能汇总多步推理用量；不能将计费输入总量冒充单步上下文占用。
        if not response.additional_kwargs.get("server_tool_calls"):
            self.last_input_tokens = incoming


CURRENT_USAGE: ContextVar[ModelUsage | None] = ContextVar("model_usage", default=None)


class TrackedModel:
    def __init__(self, model: "Model"):
        self.model = model

    async def ainvoke(self, messages: list[BaseMessage], allowed: list[str]) -> AIMessage:
        usage = CURRENT_USAGE.get()
        try:
            response = await self.model.ainvoke(messages, allowed)
        except (Exception, asyncio.CancelledError):
            # 失败调用也可能计费，但未收到有效用量时不能伪报为零。
            if usage is not None:
                usage.record(None)
            raise
        if usage is not None:
            usage.record(response if isinstance(response, AIMessage) else None)
        return response


def model_metadata(model) -> dict:
    return {
        "model": getattr(model, "model_name", "mock" if model is None else "unknown"),
        "context_window_tokens": getattr(model, "context_window_tokens", 0),
    }


def telemetry_middleware(model):
    @web.middleware
    async def collect(request, handler):
        if request.path not in ("/agent", "/tasks"):
            return await handler(request)
        usage = ModelUsage()
        token = CURRENT_USAGE.set(usage)
        try:
            response = await handler(request)
        finally:
            CURRENT_USAGE.reset(token)
        if isinstance(response, web.Response) and isinstance(response.body, bytes):
            body = json.loads(response.body)
            body["telemetry"] = {
                **model_metadata(model),
                "calls": usage.calls,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "complete": usage.complete,
                "last_input_tokens": usage.last_input_tokens,
            }
            response.text = json.dumps(body, ensure_ascii=False)
        return response

    return collect
