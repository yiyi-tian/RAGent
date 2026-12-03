"""验证模型尚未结束时，终端已收到正文。"""

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from pydantic import SecretStr

from ragent.__main__ import create_app
from ragent.errors import ModelError
from ragent.model import DeepSeekChat, DeepSeekModel
from ragent.streaming import EMIT_MODEL_TEXT


class StreamingModel:
    supports_answer_stream = True

    def __init__(self):
        self.release = asyncio.Event()
        self.fail_after_first = False

    async def ainvoke(self, messages: list[BaseMessage], allowed: list[str]) -> AIMessage:
        sink = EMIT_MODEL_TEXT.get()
        if sink is None:
            if "run_command" in allowed and not any(
                isinstance(message, ToolMessage) for message in messages
            ):
                return AIMessage(
                    content="",
                    tool_calls=[{"name": "run_command", "args": {"command": "pwd"}, "id": "pwd"}],
                )
            return AIMessage(content="等待定稿的草稿")
        await sink("第一段")
        await self.release.wait()
        if self.fail_after_first:
            raise ModelError("UPSTREAM_UNAVAILABLE", "模拟正文中断")
        await sink("第二段")
        await sink("第三段")
        return AIMessage(content="第一段第二段第三段")


class ModelStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_openai_stream_delivers_text_and_usage(self):
        async def handle(request):
            payload = await request.json()
            self.assertTrue(payload["stream"])
            self.assertEqual(payload["stream_options"], {"include_usage": True})
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            for content, reason in (("第一段", None), ("第二段", "stop")):
                record = {
                    "id": "fixture",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "fixture",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": content},
                            "finish_reason": reason,
                        }
                    ],
                }
                await response.write(f"data: {json.dumps(record)}\n\n".encode())
            record["choices"] = []
            record["usage"] = {"prompt_tokens": 6, "completion_tokens": 4, "total_tokens": 10}
            await response.write(f"data: {json.dumps(record)}\n\ndata: [DONE]\n\n".encode())
            return response

        app = web.Application()
        app.router.add_post("/chat/completions", handle)
        config = {
            "RAGENT_API_KEY": "fixture",
            "RAGENT_MODEL": "fixture",
            "RAGENT_BASE_URL": "https://fixture.invalid",
        }
        async with TestServer(app) as server:
            with patch.dict(os.environ, config):
                model = DeepSeekModel(concurrency=1)
            await model.close()
            model.client = DeepSeekChat(
                model="fixture",
                api_key=SecretStr("fixture"),
                base_url=str(server.make_url("/")),
                max_retries=0,
            )
            self.addAsyncCleanup(model.close)
            parts = []

            async def receive(text: str):
                parts.append(text)

            token = EMIT_MODEL_TEXT.set(receive)
            try:
                final = await model.ainvoke([HumanMessage(content="测试")], [])
            finally:
                EMIT_MODEL_TEXT.reset(token)
            self.assertEqual(parts, ["第一段", "第二段"])
            self.assertEqual(final.content, "第一段第二段")
            self.assertEqual(final.response_metadata.get("finish_reason"), "stop")
            self.assertIsNotNone(final.usage_metadata)
            assert final.usage_metadata is not None
            self.assertEqual(final.usage_metadata["total_tokens"], 10)


@unittest.skipUnless(os.environ.get("RAGENT_SERVER"), "需要 C 服务")
class StreamingTests(unittest.IsolatedAsyncioTestCase):
    async def stop_process(self, process: asyncio.subprocess.Process):
        if process.returncode is None:
            process.terminate()
            await asyncio.wait_for(process.wait(), 10)

    async def test_all_modes_display_before_completion(self):
        model = StreamingModel()
        async with TestServer(create_app(model=model, timeout=25, client_commands=True)) as app:
            with tempfile.TemporaryDirectory() as directory:
                config = Path(directory) / "server.json"
                config.write_text(json.dumps({"port": 0, "agent_url": str(app.make_url("/tasks"))}))
                binary = Path(os.environ["RAGENT_SERVER"])
                server = await asyncio.create_subprocess_exec(
                    str(binary),
                    "--config",
                    str(config),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                self.addAsyncCleanup(self.stop_process, server)
                assert server.stdout is not None
                listening = await asyncio.wait_for(server.stdout.readline(), 10)
                port = listening.decode().strip().rsplit(":", 1)[1]

                for mode, interrupt in (
                    ("chat", False),
                    ("rag", False),
                    ("cmd", False),
                    ("agent", False),
                    ("chat", True),
                ):
                    with self.subTest(mode=mode, interrupt=interrupt):
                        model.release.clear()
                        model.fail_after_first = interrupt
                        client = await asyncio.create_subprocess_exec(
                            str(binary.with_name("agent")),
                            "--port",
                            port,
                            "--mode",
                            mode,
                            "--query",
                            "测试流式输出",
                            cwd=directory,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        assert client.stdout is not None
                        try:
                            initial = await asyncio.wait_for(
                                client.stdout.readuntil("第一段".encode()), 10
                            )
                            self.assertIsNone(client.returncode)
                            self.assertNotIn("草稿".encode(), initial)
                            self.assertNotIn("第二段".encode(), initial)
                            model.release.set()
                            remaining, errors = await asyncio.wait_for(client.communicate(), 10)
                            if interrupt:
                                self.assertNotEqual(client.returncode, 0)
                                self.assertIn("流式回答中断", errors.decode())
                                self.assertNotIn("第二段".encode(), remaining)
                                continue
                            self.assertEqual(client.returncode, 0, errors.decode())
                            self.assertEqual(
                                (initial + remaining).decode().count("第一段第二段第三段"), 1
                            )
                            self.assertEqual((initial + remaining).decode().count("第一段"), 1)
                        finally:
                            model.release.set()
                            await self.stop_process(client)
