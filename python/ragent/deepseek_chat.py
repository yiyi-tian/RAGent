"""DeepSeek 请求格式与 LangChain 消息的转换。"""

import json

from httpx2 import Response
from langchain_core.messages import AIMessage
from langchain_openai import ChatOpenAI
from openai.types.chat import ChatCompletion

from .errors import ModelError
from .native_web import NATIVE_WEB_TOOLS


class DeepSeekChat(ChatOpenAI):
    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        # 此适配器只接收LangChain生成的文本/工具JSON，不使用SDK的文件与日期转换。
        # 直接调用公开post接口，避免逐条消息反复遍历SDK的TypedDict联合类型。
        native_web = kwargs.pop("ragent_native_web", False)
        payload = self._get_request_payload(messages, stop=stop, **kwargs)
        if native_web:
            functions = payload.get("tools", [])
            tools = list(functions)
            for name in NATIVE_WEB_TOOLS:
                tools.append({"type": name})
            payload["tools"] = tools
            if functions:
                payload["reasoning_effort"] = "low"
        for message, encoded in zip(messages, payload["messages"]):
            if isinstance(message, AIMessage):
                for key in ("server_tool_calls", "reasoning_content"):
                    if key in message.additional_kwargs:
                        encoded[key] = message.additional_kwargs[key]
        extra = payload.pop("extra_body", {})
        response = await self.root_async_client.post(
            "/chat/completions",
            body={**payload, **extra},
            cast_to=Response,
        )
        data = json.loads(response.content)
        if isinstance(data, dict) and "error" in data:
            raise ModelError("UPSTREAM_UNAVAILABLE", "模型未能完成联网或生成响应")
        completion = ChatCompletion.model_validate(data)
        # 文本和工具响应已完成解析，直接转换消息，避免逐次排入默认线程池。
        result = self._create_chat_result(completion)
        for generation, choice in zip(result.generations, completion.choices):
            raw = choice.message.model_dump(exclude_none=True)
            for key in ("server_tool_calls", "annotations", "reasoning_content"):
                if key in raw:
                    generation.message.additional_kwargs[key] = raw[key]
        return result
