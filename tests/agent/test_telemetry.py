"""模型用量来自接口响应，按HTTP处理隔离，不按文本长度伪造Token。"""

import asyncio
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from langchain_core.messages import AIMessage

from ragent.__main__ import create_app
from ragent.errors import ModelError
from ragent.telemetry import ModelUsage, context_window_tokens


class UsageModel:
    model_name = "test-model"
    context_window_tokens = 128000

    async def ainvoke(self, messages, allowed):
        incoming = int(str(messages[-1].content))
        await asyncio.sleep(0.01)
        return AIMessage(
            content="完成",
            usage_metadata={
                "input_tokens": incoming,
                "output_tokens": 7,
                "total_tokens": incoming + 7,
            },
        )


class TelemetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_exposes_configuration_without_model_call(self):
        class ConfigurationModel(UsageModel):
            async def ainvoke(self, messages, allowed):
                raise AssertionError("读取配置不得调用模型")

        async with TestClient(TestServer(create_app(model=ConfigurationModel()))) as client:
            response = await client.get("/health")
            self.assertEqual(response.status, 200)
            data = await response.json()
        self.assertTrue(data["alive"])
        self.assertEqual(
            data["model_info"],
            {"model": "test-model", "context_window_tokens": 128000},
        )
        self.assertNotIn("telemetry", data)

    async def test_concurrent_requests_have_independent_usage(self):
        async with TestClient(TestServer(create_app(model=UsageModel()))) as client:

            async def request(number):
                response = await client.post(
                    "/agent",
                    json={
                        "request_id": str(number),
                        "mode": "chat",
                        "query": str(number),
                    },
                )
                self.assertEqual(response.status, 200)
                return (await response.json())["telemetry"]

            results = await asyncio.gather(request(10), request(20))
        self.assertEqual([result["input_tokens"] for result in results], [10, 20])
        for result in results:
            self.assertEqual(result["model"], "test-model")
            self.assertEqual(result["context_window_tokens"], 128000)
            self.assertEqual(result["calls"], 1)
            self.assertEqual(result["output_tokens"], 7)
            self.assertEqual(result["last_input_tokens"], result["input_tokens"])
            self.assertTrue(result["complete"])

    async def test_failed_call_reports_unknown_usage(self):
        class FailedModel:
            async def ainvoke(self, messages, allowed):
                raise ModelError("UPSTREAM_TIMEOUT", "测试超时")

        async with TestClient(TestServer(create_app(model=FailedModel()))) as client:
            response = await client.post(
                "/agent",
                json={
                    "request_id": "1",
                    "mode": "chat",
                    "query": "测试",
                },
            )
            data = await response.json()
        self.assertEqual(response.status, 502)
        self.assertEqual(data["telemetry"]["calls"], 1)
        self.assertFalse(data["telemetry"]["complete"])
        self.assertIsNone(data["telemetry"]["last_input_tokens"])

    def test_missing_usage_keeps_known_counts_but_marks_partial(self):
        usage = ModelUsage()
        usage.record(
            AIMessage(
                content="a",
                usage_metadata={
                    "input_tokens": 12,
                    "output_tokens": 4,
                    "total_tokens": 16,
                },
            )
        )
        usage.record(AIMessage(content="未报告用量"))
        self.assertEqual((usage.input_tokens, usage.output_tokens), (12, 4))
        self.assertFalse(usage.complete)
        self.assertIsNone(usage.last_input_tokens)

    def test_context_window_is_explicit_and_zero_means_unknown(self):
        with patch.dict("os.environ", {"RAGENT_CONTEXT_WINDOW_TOKENS": "0"}):
            self.assertEqual(context_window_tokens(), 0)
        with patch.dict("os.environ", {"RAGENT_CONTEXT_WINDOW_TOKENS": "128000"}):
            self.assertEqual(context_window_tokens(), 128000)
        for value in ("-1", "invalid", str(2**63)):
            with patch.dict("os.environ", {"RAGENT_CONTEXT_WINDOW_TOKENS": value}):
                with self.assertRaises(ValueError):
                    context_window_tokens()
