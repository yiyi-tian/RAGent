"""原生联网元数据、引用、工具续行和模式隔离，不调用付费接口。"""

import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from openai import DefaultAsyncHttpxClient, DefaultHttpxClient
from pydantic import SecretStr

from ragent.agent import answer
from ragent.errors import ModelError
from ragent.history import history_messages
from ragent.model import DeepSeekChat, DeepSeekModel
from ragent.native_web import (
    NATIVE_WEB_TOOLS,
    WEB_CONTEXT_LIMIT,
    answer_text,
    response_web_context,
    web_context,
)
from ragent.tasks import advance_task, new_task

SERVER_CALLS = [
    {
        "index": 0,
        "calls": [
            {
                "id": "read-1",
                "type": "deepseek_read_url",
                "kind": "read_link",
                "action": {"type": "open_page", "url": "https://example.com/"},
                "status": "completed",
                "signature": "opaque-signature",
            }
        ],
    }
]
ANNOTATIONS = [
    {
        "type": "url_citation",
        "url_citation": {
            "url": "https://example.com/",
            "title": "Example Domain",
            "start_index": 0,
            "end_index": 5,
        },
    }
]


class NativeWebTests(unittest.IsolatedAsyncioTestCase):
    async def test_sdk_keeps_native_fields_and_replays_signature(self):
        requests = []

        async def handle(request):
            requests.append(await request.json())
            return web.json_response(
                {
                    "id": "fixture",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "fixture",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": "页面标题",
                                "server_tool_calls": SERVER_CALLS,
                                "annotations": ANNOTATIONS,
                                "reasoning_content": "private reasoning",
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                }
            )

        app = web.Application()
        app.router.add_post("/chat/completions", handle)
        async with TestServer(app) as server:
            chat = DeepSeekChat(
                model="fixture",
                base_url=str(server.make_url("/")),
                api_key=SecretStr("fixture"),
                max_retries=0,
                http_async_client=DefaultAsyncHttpxClient(),
                http_client=DefaultHttpxClient(),
            )
            try:
                first = await chat.ainvoke(
                    [HumanMessage(content="读取链接")], ragent_native_web=True
                )
                self.assertEqual(first.additional_kwargs["server_tool_calls"], SERVER_CALLS)
                self.assertEqual(first.additional_kwargs["annotations"], ANNOTATIONS)
                self.assertIn("[Example Domain](https://example.com/)", answer_text(first))
                self.assertEqual(first.content, "页面标题")
                await chat.ainvoke(
                    [HumanMessage(content="读取链接"), first, HumanMessage(content="继续解释")],
                    ragent_native_web=True,
                )
            finally:
                await chat.root_async_client.close()
                chat.root_client.close()
        self.assertEqual([tool["type"] for tool in requests[0]["tools"]], list(NATIVE_WEB_TOOLS))
        self.assertEqual(requests[1]["messages"][1]["server_tool_calls"], SERVER_CALLS)
        self.assertEqual(requests[1]["messages"][1]["reasoning_content"], "private reasoning")

    async def test_native_and_function_tools_use_required_thinking_mode(self):
        with patch.dict(
            os.environ,
            {
                "RAGENT_API_KEY": "fixture",
                "RAGENT_MODEL": "deepseek-flash",
                "RAGENT_BASE_URL": "https://fixture.invalid",
            },
        ):
            model = DeepSeekModel(1)
        await model.close()
        runnable = SimpleNamespace(ainvoke=AsyncMock(return_value=AIMessage(content="完成")))
        client = SimpleNamespace(
            ainvoke=AsyncMock(return_value=AIMessage(content="完成")),
            bind_tools=Mock(return_value=runnable),
        )
        with patch.object(model, "client", client):
            await model.ainvoke([HumanMessage(content="聊天搜索")], list(NATIVE_WEB_TOOLS))
            self.assertEqual(
                client.ainvoke.call_args.kwargs["extra_body"]["thinking"]["type"], "disabled"
            )
            await model.ainvoke(
                [HumanMessage(content="搜索后下载")], ["run_command", *NATIVE_WEB_TOOLS]
            )
            self.assertEqual(
                runnable.ainvoke.call_args.kwargs["extra_body"]["thinking"]["type"], "enabled"
            )
            self.assertEqual(len(client.bind_tools.call_args.args[0]), 1)
            await model.ainvoke([HumanMessage(content="收尾")], [])
            self.assertNotIn("ragent_native_web", client.ainvoke.call_args.kwargs)

    async def test_command_continuation_preserves_native_context_and_original_id(self):
        class Model:
            def __init__(self):
                self.calls = 0

            async def ainvoke(self, messages, allowed):
                self.calls += 1
                if self.calls == 1:
                    self_outer.assertIn("deepseek_web_search", allowed)
                    return AIMessage(
                        content="",
                        additional_kwargs={"server_tool_calls": SERVER_CALLS},
                        tool_calls=[
                            {"name": "run_command", "args": {"command": "pwd"}, "id": "local-1"}
                        ],
                    )
                prior = next(message for message in messages if isinstance(message, AIMessage))
                self_outer.assertEqual(prior.additional_kwargs["server_tool_calls"], SERVER_CALLS)
                self_outer.assertIsInstance(messages[-1], ToolMessage)
                self_outer.assertEqual(messages[-1].tool_call_id, "local-1")
                return AIMessage(content="目录已确认。")

        self_outer = self
        model = Model()
        proposal = await advance_task(
            new_task("查看目录", "agent", {"name": "p", "cwd": "."}), model
        )
        self.assertEqual(proposal["commands"][0]["command"], "pwd")
        result = await advance_task(
            proposal["state"],
            model,
            results=[
                {
                    "id": "local-1",
                    "status": "success",
                    "effect": "none",
                    "text": "/workspace",
                    "execution": "completed",
                    "exit_code": 0,
                }
            ],
        )
        self.assertEqual(result["web_context"]["server_tool_calls"], SERVER_CALLS)
        self.assertEqual(result["web_context"]["content"], "目录已确认。")
        self.assertEqual(model.calls, 2)

    def test_history_keeps_native_context_separate_from_displayed_answer(self):
        context = {
            "content": "页面原文回答",
            "server_tool_calls": SERVER_CALLS,
            "annotations": ANNOTATIONS,
        }
        messages = history_messages(
            [
                {"role": "user", "content": "读取页面"},
                {"role": "assistant", "content": "面向用户的回答和引用", "web_context": context},
            ]
        )
        self.assertEqual(messages[1].content, "页面原文回答")
        self.assertEqual(messages[1].additional_kwargs["server_tool_calls"], SERVER_CALLS)
        with self.assertRaises(ValueError):
            web_context({"content": "x", "server_tool_calls": None})
        oversized = AIMessage(
            content="x" * WEB_CONTEXT_LIMIT, additional_kwargs={"server_tool_calls": SERVER_CALLS}
        )
        self.assertIsNone(response_web_context(oversized))

    async def test_last_model_call_disables_all_tools_including_native_web(self):
        class Model:
            def __init__(self):
                self.calls = []

            async def ainvoke(self, messages, allowed):
                self.calls.append(list(allowed))
                return AIMessage(content="未执行任何新操作。")

        with patch.dict(os.environ, {"RAGENT_MAX_MODEL_CALLS": "1"}):
            state = new_task("搜索", "agent", {"name": "p", "cwd": "."})
        model = Model()
        result = await advance_task(state, model)
        self.assertEqual(model.calls, [[]])
        self.assertEqual(result["kind"], "final")

    def test_native_usage_is_not_misreported_as_context_window_occupancy(self):
        from ragent.telemetry import ModelUsage

        usage = ModelUsage()
        usage.record(
            AIMessage(
                content="回答",
                additional_kwargs={"server_tool_calls": SERVER_CALLS},
                usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
            )
        )
        self.assertEqual(usage.input_tokens, 100)
        self.assertTrue(usage.complete)
        self.assertIsNone(usage.last_input_tokens)

    async def test_chat_keeps_native_web_with_one_api_call_budget(self):
        class Model:
            def __init__(self):
                self.allowed = []

            async def ainvoke(self, messages, allowed):
                self.allowed.append(list(allowed))
                return AIMessage(content="联网对话回答")

        model = Model()
        result = await answer("联网查询", "chat", model=model, rounds=1)
        self.assertEqual(model.allowed, [list(NATIVE_WEB_TOOLS)])
        self.assertEqual(result["text"], "联网对话回答")

    def test_invalid_call_budget_is_rejected(self):
        from ragent.limits import model_call_limit

        for value in ("0", "17", "invalid"):
            with patch.dict(os.environ, {"RAGENT_MAX_MODEL_CALLS": value}):
                with self.assertRaises(ValueError):
                    model_call_limit()

    def test_rag_history_does_not_restore_native_web_pages(self):
        context = {"content": "网页完整回答", "server_tool_calls": SERVER_CALLS}
        history = [
            {"role": "user", "content": "读取页面"},
            {"role": "assistant", "content": "普通回答摘要", "web_context": context},
        ]
        messages = history_messages(history, restore_web=False)
        self.assertEqual(messages[1].content, "普通回答摘要")
        self.assertEqual(messages[1].additional_kwargs, {})

    def test_native_citations_do_not_break_json_answers(self):
        text = '{"title":"Example Domain"}'
        response = AIMessage(content=text, additional_kwargs={"annotations": ANNOTATIONS})
        self.assertEqual(answer_text(response), text)
        self.assertEqual(json.loads(answer_text(response)), {"title": "Example Domain"})
