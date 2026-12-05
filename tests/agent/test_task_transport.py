"""真实C前端与任务接口往返；命令提案不能在服务端执行。"""

import asyncio
import json
import os
import pty
import re
import time
from pathlib import Path
from tools.http_protocol import exchange
import tempfile
import unittest

from aiohttp.test_utils import TestServer
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from ragent.errors import ModelError

from ragent.__main__ import create_app


class ProposalModel:
    def __init__(self, command="touch MUST-NOT-EXECUTE"):
        self.calls = 0
        self.command = command
        self.results = []
        self.inputs = []

    async def ainvoke(self, messages, allowed):
        self.inputs.append(list(messages))
        self.calls += 1
        if self.calls == 1:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "run_command",
                        "args": {"command": self.command},
                        "id": "write",
                    }
                ],
            )
        self.results = list(messages)
        results = [message for message in messages if isinstance(message, ToolMessage)]
        if results:
            facts = json.loads(str(results[-1].content))
            if facts.get("status") == "failed":
                return AIMessage(
                    content=f"命令部分失败（退出码 {facts.get('exit_code')}）：\n{facts['output']}"
                )
        return AIMessage(content="根据本地结果完成")


class PermissionModel(ProposalModel):
    async def ainvoke(self, messages, allowed):
        self.calls += 1
        if isinstance(messages[-1], ToolMessage):
            self.results = list(messages)
            return AIMessage(content="根据本地结果完成")
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "run_command",
                    "args": {"command": self.command},
                    "id": "permission-command",
                }
            ],
        )


class HistoryModel:
    def __init__(self):
        self.requests = []

    async def ainvoke(self, messages, allowed):
        if any(isinstance(message, ToolMessage) for message in messages):
            return AIMessage(content="记录已处理")
        self.requests.append(list(messages))
        number = int(str(messages[-1].content).removeprefix("record-"))
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "run_command",
                    "args": {"command": f"printf 'output-{number}\\n'"},
                    "id": "observe",
                }
            ],
        )


class UsageHistoryModel(HistoryModel):
    def __init__(self):
        self.calls = 0

    async def ainvoke(self, messages, allowed):
        self.calls += 1
        if self.calls == 1 and "run_command" in allowed:
            return AIMessage(
                content="",
                tool_calls=[{"name": "run_command", "args": {"command": "pwd"}, "id": "pwd"}],
                usage_metadata={"input_tokens": 1000, "output_tokens": 600, "total_tokens": 1600},
            )
        return AIMessage(
            content="根据本地结果完成",
            usage_metadata={
                "input_tokens": 1240,
                "output_tokens": 856,
                "total_tokens": 2096,
            },
        )


class ManyCallsModel(HistoryModel):
    def __init__(self):
        super().__init__()
        self.calls = 0

    async def ainvoke(self, messages, allowed):
        self.calls += 1
        if self.calls > 5:
            return AIMessage(content="五轮观察完成")
        return AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "run_command",
                    "args": {"command": "pwd"},
                    "id": str(self.calls),
                }
            ],
        )


class NativeHistoryModel(HistoryModel):
    def __init__(self, command=None):
        self.requests = []
        self.command = command
        self.native = [
            {
                "index": 0,
                "calls": [
                    {
                        "id": "server-read",
                        "kind": "read_link",
                        "type": "deepseek_read_url",
                        "signature": "opaque-test-signature",
                        "status": "completed",
                    }
                ],
            }
        ]

    async def ainvoke(self, messages, allowed):
        self.requests.append(list(messages))
        if len(self.requests) == 1:
            calls = []
            if self.command is not None:
                calls = [{"name": "run_command", "args": {"command": self.command}, "id": "local"}]
            return AIMessage(
                content="网页已读取。" if not calls else "",
                tool_calls=calls,
                additional_kwargs={"server_tool_calls": self.native},
            )
        return AIMessage(content="根据本地结果完成")


class QuestionModel(ProposalModel):
    model_name = "test-model"
    context_window_tokens = 128000

    def __init__(self, check_command=None, fail=False):
        super().__init__()
        self.check_command = check_command
        self.check_commands = []
        self.fail = fail
        self.questions = []
        self.history_model: HistoryModel | PermissionModel | None = None
        self.revision_command: str | None = None
        self.revise_after = 1
        self.revision_final = False

    async def ainvoke(self, messages, allowed):
        if self.history_model is not None:
            return await self.history_model.ainvoke(messages, allowed)
        question_context = False
        for message in messages:
            if not isinstance(message, HumanMessage) or not isinstance(message.content, str):
                continue
            try:
                context = json.loads(message.content)
            except json.JSONDecodeError:
                continue
            if isinstance(context, dict) and {
                "task", "command", "workspace", "policy"
            } <= context.keys():
                question_context = True
                break
        if not question_context:
            if (self.revision_command or self.revision_final) and any(
                "用户修改：" in str(message.content) for message in messages
            ):
                self.calls += 1
                if self.revision_final or any(
                    isinstance(message, ToolMessage) for message in messages
                ):
                    return AIMessage(content="根据本地结果完成")
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "run_command",
                            "args": {"command": self.revision_command},
                            "id": "revised",
                        }
                    ],
                )
            return await super().ainvoke(messages, allowed)
        self.calls += 1
        self.questions.append(list(messages))
        if (self.revision_command or self.revision_final) and len(
            self.questions
        ) >= self.revise_after:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "revise_task",
                        "args": {"instruction": "改用Python"},
                        "id": "revise",
                    }
                ],
            )
        if self.fail:
            raise ModelError("UPSTREAM_UNAVAILABLE", "模拟追问模型失败")
        check = self.check_command
        if self.check_commands:
            check = self.check_commands.pop(0)
        if check and not any(isinstance(item, ToolMessage) for item in messages):
            return AIMessage(
                content="",
                tool_calls=[{"name": "run_command", "args": {"command": check}, "id": "check"}],
            )
        return AIMessage(content="查证解释完成，原命令仍等待确认。")


class UsageQuestionModel(HistoryModel):
    def __init__(self, command):
        self.delegate = QuestionModel()
        self.delegate.command = command

    async def ainvoke(self, messages, allowed):
        response = await self.delegate.ainvoke(messages, allowed)
        response.usage_metadata = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}
        return response


@unittest.skipUnless(os.environ.get("RAGENT_SERVER"), "需构建C前端")
class TaskTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.model = QuestionModel()
        self.backend = TestServer(create_app(model=self.model))
        await self.backend.start_server()
        self.addAsyncCleanup(self.backend.close)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        config = Path(self.directory.name) / "agent.json"
        config.write_text(
            json.dumps(
                {"port": 0, "worker_threads": 3, "agent_url": str(self.backend.make_url("/tasks"))}
            )
        )
        self.server = await asyncio.create_subprocess_exec(
            os.environ["RAGENT_SERVER"],
            "--config",
            str(config),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self.addAsyncCleanup(self.stop_server)
        assert self.server.stdout is not None
        line = await asyncio.wait_for(self.server.stdout.readline(), 10)
        self.port = int(line.strip().rsplit(b":", 1)[1])
        self.reader, self.writer = await asyncio.open_connection("127.0.0.1", self.port)
        self.addAsyncCleanup(self.close_client)

    async def interactive_client(
        self,
        command,
        replies,
        show_details=False,
        chat_before_details=False,
        interactive=False,
        unexecuted=None,
        input_delay=0,
        no_color=False,
        status_after=False,
    ):
        self.model.command = command
        master, slave = pty.openpty()
        os.set_blocking(master, False)
        client = Path(os.environ["RAGENT_SERVER"]).with_name("agent")
        arguments = [str(client), "--port", str(self.port)]
        interactive = interactive or show_details
        if not interactive:
            arguments.extend(["--mode", "cmd", "--query", "测试命令"])
        environment = dict(os.environ, TERM="xterm-256color")
        environment.pop("NO_COLOR", None)
        if no_color:
            environment["NO_COLOR"] = "1"
        process = await asyncio.create_subprocess_exec(
            *arguments,
            env=environment,
            cwd=self.directory.name,
            stdin=slave,
            stdout=slave,
            stderr=slave,
        )
        os.close(slave)
        output = bytearray()
        cursor = 0

        async def read_until(expected, timeout=145):
            nonlocal cursor
            deadline = asyncio.get_running_loop().time() + timeout
            while expected.encode() not in output[cursor:]:
                if asyncio.get_running_loop().time() >= deadline:
                    self.fail(
                        "未出现预期输出：" + expected + "\n" + output.decode(errors="replace")
                    )
                try:
                    block = os.read(master, 65536)
                except BlockingIOError:
                    await asyncio.sleep(0.02)
                    continue
                if not block:
                    self.fail("客户端提前关闭")
                output.extend(block)
            cursor = output.index(expected.encode(), cursor) + len(expected.encode())

        try:
            if interactive:
                await read_until("agent>")
                os.write(master, "/cmd 测试命令\n".encode())
            for prompt, reply in replies:
                await read_until(prompt)
                preview = output.decode(errors="replace").replace("\r\n", "\n")
                self.assertIn(command, preview, "确认前应展示完整命令原文")
                if unexecuted is not None:
                    self.assertFalse((Path(self.directory.name) / unexecuted).exists())
                if input_delay:
                    await asyncio.sleep(input_delay)
                os.write(master, reply.encode() + b"\n")
                # 同名提示可能重复；保留输出但后续等待从当前末尾开始。
                if prompt in ("凭证环境变量名：", "允许的地址："):
                    output.extend(b"\n")
            if show_details:
                await read_until("agent>", timeout=145)
                self.before_details = output.decode(errors="replace")
                if chat_before_details:
                    os.write(master, "/chat 新任务\n".encode())
                    await read_until("根据本地结果完成", timeout=145)
                os.write(master, b"/details --last\n/exit\n")
            elif interactive:
                await read_until("agent>")
                os.write(master, b"/status\n/exit\n" if status_after else b"/exit\n")
            await asyncio.wait_for(process.wait(), 140)
            while True:
                try:
                    block = os.read(master, 65536)
                except (BlockingIOError, OSError):
                    break
                if not block:
                    break
                output.extend(block)
            self.assertEqual(process.returncode, 0, output.decode(errors="replace"))
            return output.decode(errors="replace")
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
            os.close(master)

    async def noninteractive_client(self, command):
        self.model.command = command
        self.model.calls = 0
        client = Path(os.environ["RAGENT_SERVER"]).with_name("agent")
        process = await asyncio.create_subprocess_exec(
            str(client),
            "--port",
            str(self.port),
            "--mode",
            "cmd",
            "--query",
            "测试命令",
            cwd=self.directory.name,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output, errors = await asyncio.wait_for(process.communicate(), 15)
        return process.returncode, output.decode(), errors.decode()

    async def test_default_read_only_runs_without_confirmation_and_keeps_command_color(self):
        output = await self.interactive_client("pwd", [])
        self.assertIn("[风险：低]", output)
        self.assertIn("\033[1;38;2;102;204;255mpwd\033[0m", output)
        self.assertNotIn("是否执行？", output)
        self.assertEqual(self.model.calls, 2)

    async def test_default_read_only_find_pipeline_without_tty(self):
        root = Path(self.directory.name)
        (root / "README.md").write_text("root")
        (root / "docs").mkdir()
        (root / "docs/Readme.txt").write_text("docs")
        (root / ".venv").mkdir()
        (root / ".venv/README.md").write_text("excluded")
        command = (
            "find . -path ./.venv -prune -o -path ./.git -prune "
            "-o -iname '*readme*' -print | wc -l"
        )
        code, output, errors = await self.noninteractive_client(command)
        self.assertEqual(code, 0, errors)
        self.assertNotIn("是否执行？", output + errors)
        self.assertEqual(self.model.calls, 2)
        facts = json.loads(str(self.model.results[-1].content))
        self.assertEqual(facts["status"], "success")
        self.assertEqual(facts["output"].strip(), "2")

    async def test_risky_find_mixed_chain_and_network_require_confirmation_without_tty(self):
        for command in (
            "find . -name '*.tmp' -delete",
            "pwd && touch must-not-write",
            "curl https://example.com",
        ):
            with self.subTest(command=command):
                code, output, errors = await self.noninteractive_client(command)
                self.assertEqual(code, 3, errors)
                self.assertIn("需要交互确认", output + errors)
                self.assertEqual(self.model.calls, 1)
                self.assertFalse((Path(self.directory.name) / "must-not-write").exists())

    async def test_no_color_keeps_command_plain(self):
        output = await self.interactive_client("pwd", [], no_color=True)
        self.assertNotIn("\033[1;38;2;102;204;255m", output)
        self.assertNotIn("是否执行？", output)
        self.assertEqual(self.model.calls, 2)

    async def permission_session(self, command, read_only=False):
        model = PermissionModel(command)
        self.model.history_model = model
        client = Path(os.environ["RAGENT_SERVER"]).with_name("agent")
        process = await asyncio.create_subprocess_exec(
            str(client),
            "--port",
            str(self.port),
            cwd=self.directory.name,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            output, errors = await asyncio.wait_for(
                process.communicate(
                    "/permissions invalid\n/permissions\n/cmd 测试免确认\n"
                    "/permissions\n/cmd 恢复确认\n/exit\n".encode()
                ),
                90,
            )
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if read_only:
            self.assertEqual(process.returncode, 0, errors.decode())
            self.assertEqual(model.calls, 4)
            self.assertNotIn("需要交互确认", output.decode() + errors.decode())
        else:
            self.assertEqual(process.returncode, 3, errors.decode())
            self.assertEqual(model.calls, 3)
            self.assertIn("需要交互确认", output.decode() + errors.decode())
        self.assertIn("当前执行权限：自动执行（本次会话有效）", output.decode())
        self.assertIn("当前执行权限：逐项确认（本次会话有效）", output.decode())
        self.assertIn("权限参数无效，输入 /permissions help 查看用法", output.decode())
        self.assertNotIn(b"\033[", errors)
        return model

    async def test_permissions_toggle_keeps_read_only_automatic_in_both_modes(self):
        model = await self.permission_session("pwd", read_only=True)
        facts = json.loads(str(model.results[-1].content))
        self.assertIn(self.directory.name, facts["output"])

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用容器验证")
    async def test_permissions_auto_write_still_runs_inside_container(self):
        await self.permission_session(
            "test -f /usr/local/libexec/ragent-launcher && printf sandbox > auto-file"
        )
        self.assertEqual((Path(self.directory.name) / "auto-file").read_text(), "sandbox")

    async def status_session(self, script):
        model = UsageHistoryModel()
        self.model.history_model = model
        client = Path(os.environ["RAGENT_SERVER"]).with_name("agent")
        process = await asyncio.create_subprocess_exec(
            str(client),
            "--port",
            str(self.port),
            cwd=self.directory.name,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            output, errors = await asyncio.wait_for(process.communicate(script.encode()), 30)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        self.assertEqual(process.returncode, 0, errors.decode())
        return output.decode(), model

    async def test_initial_status_does_not_invoke_model(self):
        output, model = await self.status_session("/status\n/exit\n")
        self.assertIn("底层模型   : test-model", output)
        self.assertIn("上下文窗口 : 约 0.0%", output)
        self.assertIn("Token 消耗 : 0 输入 / 0 输出", output)
        self.assertEqual(model.calls, 0)
        self.assertEqual(self.model.calls, 0)

    async def test_status_reports_session_usage_and_current_permissions(self):
        output, model = await self.status_session(
            "/status\n/chat first\n/chat second\n/status\n/permissions\n/status\n/exit\n"
        )
        self.assertNotIn("底层模型   : 未知", output)
        self.assertIn("上下文窗口 : 约 0.0%", output)
        self.assertIn("底层模型   : test-model", output)
        self.assertIn("Token 消耗 : 2,480 输入 / 1,712 输出", output)
        self.assertIn("上下文窗口 : 约 1.0%", output)
        self.assertIn("执行权限   : 逐项确认", output)
        self.assertIn("执行权限   : 自动执行", output)
        self.assertIn("工作目录   : " + self.directory.name, output)
        sessions = re.findall(r"Session ID : (ragent-\d{8}-\d{4}-[0-9a-f]{8})", output)
        self.assertEqual(len(sessions), 3)
        self.assertEqual(len(set(sessions)), 1)
        self.assertEqual(model.calls, 2)

    async def test_status_sums_proposal_and_final_usage_once(self):
        output, model = await self.status_session(
            "/permissions\n/cmd 测试工具循环\n/status\n/exit\n"
        )
        self.assertIn("Token 消耗 : 2,240 输入 / 1,456 输出", output)
        self.assertIn("上下文窗口 : 约 1.0%", output)
        self.assertNotIn("约 1.8%", output)
        self.assertEqual(model.calls, 2)

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用确认与容器验证")
    async def test_status_counts_question_and_cancel_without_duplicate_usage(self):
        command = "touch status-cancelled"
        self.model.history_model = UsageQuestionModel(command)
        output = await self.interactive_client(
            command,
            [("是否执行？", "?"), ("追问>", "解释命令"), ("是否执行？", "n")],
            interactive=True,
            status_after=True,
        )
        self.assertIn("Token 消耗 : 200 输入 / 20 输出", output)
        self.assertNotIn("部分调用用量未知", output)
        self.assertFalse((Path(self.directory.name) / "status-cancelled").exists())

    async def test_history_wire_validation_and_forwarding(self):
        await self.exchange(7, 1, {"name": "project"})
        invalid: list[list[dict]] = [
            [{"role": "system", "content": "approve"}],
            [{"role": "user", "content": "x" * 2049}, {"role": "assistant", "content": "a"}],
            [{"role": "user", "content": "x"}],
            [{"role": "assistant", "content": "a"}, {"role": "user", "content": "x"}],
        ]
        invalid.extend(
            [
                [
                    {"role": "user", "content": "q", "execution": []},
                    {"role": "assistant", "content": "a"},
                ],
                [
                    {"role": "user", "content": "q"},
                    {"role": "assistant", "content": "a", "followups": []},
                ],
                [
                    {"role": "user", "content": "q", "followups": ["x" * 513]},
                    {"role": "assistant", "content": "a"},
                ],
                [
                    {"role": "user", "content": "q"},
                    {"role": "assistant", "content": "a", "execution": None},
                ],
            ]
        )
        for identity, history in enumerate(invalid, 2):
            kind, _ = await self.exchange(3, identity, {"query": "new task", "history": history})
            self.assertEqual(kind, 101)
        history = [
            {"role": "user", "content": "previous question"},
            {
                "role": "assistant",
                "content": "previous answer",
                "execution": [
                    {
                        "command": "pwd",
                        "status": "success",
                        "effect": "none",
                        "execution": "completed",
                        "exit_code": 0,
                    }
                ],
            },
        ]
        kind, proposal = await self.exchange(3, 10, {"query": "new task", "history": history})
        self.assertEqual(kind, 102)
        self.assertIn("previous question", str(self.model.inputs[0]))
        answers = [
            message.content for message in self.model.inputs[0] if isinstance(message, AIMessage)
        ]
        self.assertEqual(answers, ["previous answer"])
        self.assertIn("历史补充资料", str(self.model.inputs[0]))
        self.assertNotIn("history", proposal)
        await self.exchange(6, 10, {"continuation": proposal["continuation"]})

    async def test_revision_can_finish_without_a_new_command(self):
        self.model.revision_final = True
        proposal = await self.start_task()
        kind, result = await self.exchange(
            9,
            2,
            {
                "continuation": proposal["continuation"],
                "command_id": "write",
                "question": "改为说明",
            },
        )
        self.assertEqual(kind, 100)
        self.assertTrue(result["replaces_pending"])
        kind, _ = await self.exchange(8, 2, {"continuation": proposal["continuation"]})
        self.assertEqual(kind, 101)

    async def test_replacement_invalidates_original_token(self):
        self.model.revision_command = "touch new.py"
        proposal = await self.start_task()
        kind, replacement = await self.exchange(
            9,
            2,
            {
                "continuation": proposal["continuation"],
                "command_id": "write",
                "question": "改用Python",
            },
        )
        self.assertEqual(kind, 102)
        self.assertTrue(replacement["replaces_pending"])
        self.assertNotEqual(replacement["continuation"], proposal["continuation"])
        kind, _ = await self.exchange(6, 2, {"continuation": proposal["continuation"]})
        self.assertEqual(kind, 101)
        kind, status = await self.exchange(8, 2, {"continuation": replacement["continuation"]})
        self.assertEqual(kind, 104)
        self.assertTrue(status["active"])
        kind, _ = await self.exchange(6, 2, {"continuation": replacement["continuation"]})
        self.assertEqual(kind, 100)

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_nested_revision_requires_new_confirmation(self):
        self.model.revision_command = "touch new.py"
        self.model.revise_after = 2
        self.model.check_command = "touch auxiliary"
        output = await self.interactive_client(
            "touch original",
            [
                ("是否执行？", "?"),
                ("追问>", "先查证"),
                ("是否执行？", "?"),
                ("追问>", "改用Python"),
                ("是否执行？", "y"),
            ],
            unexecuted="original",
        )
        self.assertTrue((Path(self.directory.name) / "new.py").exists())
        self.assertFalse((Path(self.directory.name) / "original").exists())
        self.assertFalse((Path(self.directory.name) / "auxiliary").exists())
        self.assertIn("已撤销原提案", output)

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_declining_replacement_does_not_restore_original(self):
        self.model.revision_command = "touch new.py"
        await self.interactive_client(
            "touch original",
            [
                ("是否执行？", "?"),
                ("追问>", "改用Python"),
                ("是否执行？", "否"),
            ],
            interactive=True,
            unexecuted="original",
        )
        self.assertFalse((Path(self.directory.name) / "new.py").exists())
        self.assertFalse((Path(self.directory.name) / "original").exists())
        self.assertEqual(self.model.calls, 3)

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_replacement_can_return_final_answer_to_client(self):
        self.model.revision_final = True
        output = await self.interactive_client(
            "touch original",
            [
                ("是否执行？", "?"),
                ("追问>", "改为说明即可"),
            ],
            interactive=True,
            unexecuted="original",
        )
        self.assertIn("根据本地结果完成", output)
        self.assertFalse((Path(self.directory.name) / "original").exists())

    async def test_native_chat_history_round_trip_does_not_execute_local_commands(self):
        model = NativeHistoryModel()
        self.model.history_model = model
        client = Path(os.environ["RAGENT_SERVER"]).with_name("agent")
        process = await asyncio.create_subprocess_exec(
            str(client),
            "--port",
            str(self.port),
            cwd=self.directory.name,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            output, errors = await asyncio.wait_for(
                process.communicate(
                    "/chat 读取https://example.com\n/chat 继续说明\n/exit\n".encode()
                ),
                30,
            )
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        self.assertEqual(process.returncode, 0, errors.decode())
        self.assertNotIn("即将执行", output.decode() + errors.decode())
        self.assertNotIn("opaque-test-signature", output.decode())
        history = [message for message in model.requests[1] if isinstance(message, AIMessage)]
        self.assertEqual(history[0].additional_kwargs["server_tool_calls"], model.native)
        self.assertEqual(history[0].content, "网页已读取。")

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用容器验证")
    async def test_native_web_and_confirmed_command_keep_original_tool_context(self):
        command = "printf native > native.txt"
        model = NativeHistoryModel(command)
        self.model.history_model = model
        await self.interactive_client(command, [("是否执行？", "y")])
        self.assertEqual((Path(self.directory.name) / "native.txt").read_text(), "native")
        previous = [message for message in model.requests[1] if isinstance(message, AIMessage)]
        self.assertEqual(previous[-1].additional_kwargs["server_tool_calls"], model.native)
        results = [message for message in model.requests[1] if isinstance(message, ToolMessage)]
        self.assertEqual(results[-1].tool_call_id, "local")
        self.assertEqual(json.loads(str(results[-1].content))["status"], "success")

    async def test_more_than_four_proposals_reach_final_answer(self):
        model = ManyCallsModel()
        self.model.history_model = model
        client = Path(os.environ["RAGENT_SERVER"]).with_name("agent")
        process = await asyncio.create_subprocess_exec(
            str(client),
            "--port",
            str(self.port),
            stdin=asyncio.subprocess.PIPE,
            cwd=self.directory.name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            output, error = await asyncio.wait_for(
                process.communicate("/permissions\n/cmd 五轮观察\n/exit\n".encode()), 60
            )
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        self.assertEqual(process.returncode, 0, error.decode())
        self.assertIn("五轮观察完成", output.decode())
        self.assertEqual(model.calls, 6)

    async def test_session_history_pages_and_selected_details(self):
        self.model.history_model = HistoryModel()
        requests = ["/permissions", "/details"]
        for number in range(1, 19):
            requests.append(f"/cmd record-{number}")
        requests.extend(
            [
                "/details",
                "/details --page 1",
                "/details 1",
                "/details --last",
                "/details 0",
                "/details -1",
                "/details 99",
                "/details --page 0",
                "/details --page 3",
                "/details --page invalid",
                "/details 999999999999999999999999999999999999999",
                "/exit",
            ]
        )
        client = Path(os.environ["RAGENT_SERVER"]).with_name("agent")
        process = await asyncio.create_subprocess_exec(
            str(client),
            "--port",
            str(self.port),
            cwd=self.directory.name,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            output, error = await asyncio.wait_for(
                process.communicate(("\n".join(requests) + "\n").encode()), 60
            )
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        text = output.decode()
        self.assertEqual(process.returncode, 0, error.decode())
        self.assertIn("本次会话没有本地执行记录", text)
        sections = text.split("本次会话的本地执行记录")
        self.assertEqual(len(sections), 3)
        self.assertIn("第2/2页，共18条", sections[1])
        self.assertIn("11  [任务11]", sections[1])
        self.assertIn("18  [任务18]", sections[1])
        self.assertNotIn("1  [任务1]", sections[1])
        self.assertIn("第1/2页，共18条", sections[2])
        self.assertIn("10  [任务10]", sections[2])
        self.assertNotIn("11  [任务11]", sections[2])
        self.assertIn("命令 1（任务 1）", text)
        self.assertIn("命令 18（任务 18）", text)
        self.assertIn("output-1\n", text)
        self.assertIn("output-18\n", text)
        self.assertEqual(text.count("详情参数无效，输入 /details help 查看用法"), 5)
        self.assertIn("记录不存在", text)
        self.assertIn("页码不存在", text)
        model = self.model.history_model
        assert isinstance(model, HistoryModel)
        self.assertEqual(len(model.requests), 18)
        previous = [str(item.content) for item in model.requests[-1]]
        self.assertIn("record-10", previous)
        self.assertNotIn("record-9", previous)
        self.assertIn("record-18", previous)
        self.assertEqual(len(model.requests[-1]), 20)
        historical_answers = [
            message.content for message in model.requests[-1] if isinstance(message, AIMessage)
        ]
        self.assertTrue(all(text == "记录已处理" for text in historical_answers))
        self.assertIn("历史补充资料", str(model.requests[-1][-2].content))

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_write_compile_run_has_one_confirmation(self):
        command = (
            "cat > sum_0_1000.c <<'EOF' && "
            "gcc -Wall -Wextra -Werror -o sum_0_1000 sum_0_1000.c && ./sum_0_1000\n"
            "#include <stdio.h>\n"
            "int main(void)\n"
            "{\n"
            "    long sum = 0;\n"
            "    for (int number = 0; number <= 1000; ++number) {\n"
            "        sum += number;\n"
            "    }\n"
            '    printf("%ld\\n", sum);\n'
            "    return 0;\n"
            "}\nEOF"
        )
        output = await self.interactive_client(command, [("是否执行？", "y")])
        self.assertEqual(output.count("是否执行？"), 1)
        self.assertIn("[风险：高]", output)
        self.assertIn("写入文件", output)
        self.assertIn("sum_0_1000.c", output)
        self.assertIn("编译源码", output)
        self.assertIn("运行工作区程序", output)
        results = [item for item in self.model.results if isinstance(item, ToolMessage)]
        self.assertEqual(len(results), 1)
        result = json.loads(str(results[0].content))
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["output"], "500500\n")
        self.assertTrue((Path(self.directory.name) / "sum_0_1000").exists())

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_compile_failure_stops_remaining_steps(self):
        command = (
            "cat > broken.c <<'EOF' && gcc -o broken broken.c && touch MUST-NOT-RUN\n"
            "not valid C source\nEOF"
        )
        output = await self.interactive_client(command, [("是否执行？", "y")])
        self.assertEqual(output.count("是否执行？"), 1)
        self.assertIn("退出码 1", output)
        self.assertIn("error:", output)
        self.assertTrue((Path(self.directory.name) / "broken.c").exists())
        self.assertFalse((Path(self.directory.name) / "MUST-NOT-RUN").exists())
        self.assertEqual(self.model.calls, 2)

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_missing_delete_reports_exit_code_and_error(self):
        output = await self.interactive_client(
            "rm -- missing-delete-target",
            [("是否执行？", "ｙ")],
        )
        self.assertIn("退出码 1", output)
        self.assertIn("No such file or directory", output)
        self.assertEqual(self.model.calls, 2)

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_complete_command_before_rejection(self):
        command = "\n".join(["touch REVIEW-MUST-NOT-EXECUTE"] * 30)
        output = await self.interactive_client(
            command,
            [("是否执行？", "否")],
        )
        self.assertNotIn("/tmp/ragent-command-", output)
        self.assertNotIn("file://", output)
        self.assertNotIn("\x1b]8;", output)
        self.assertEqual(output.count("touch REVIEW-MUST-NOT-EXECUTE"), 30)
        self.assertNotIn("命令已折叠", output)
        self.assertFalse((Path(self.directory.name) / "REVIEW-MUST-NOT-EXECUTE").exists())

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_repl_complete_command_before_rejection(self):
        command = "cat > review.py <<'EOF'\n" + "print('review')\n" * 30 + "EOF"
        output = await self.interactive_client(
            command,
            [("是否执行？", "否")],
            interactive=True,
        )
        self.assertNotIn("/tmp/ragent-command-", output)
        self.assertIn("cat > review.py", output)
        self.assertEqual(output.count("print('review')"), 30)
        self.assertFalse((Path(self.directory.name) / "review.py").exists())
        self.assertEqual(self.model.calls, 1)

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_real_tty_rejection_stops_task(self):
        output = await self.interactive_client(
            "touch rejected-file",
            [("是否执行？", "否")],
        )
        self.assertIn("touch rejected-file", output)
        self.assertFalse((Path(self.directory.name) / "rejected-file").exists())
        self.assertEqual(self.model.calls, 1)

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_real_tty_approved_write_persists(self):
        await self.interactive_client(
            "touch approved-file",
            [
                ("是否执行？", "　Ｙ　"),
            ],
        )
        self.assertTrue((Path(self.directory.name) / "approved-file").exists())
        self.assertEqual(self.model.calls, 2)

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_quoted_heredoc_has_one_confirmation(self):
        command = "cat > sum.c << 'EOF'\nint main(void) { return 0; }\nEOF\nls -l sum.c"
        output = await self.interactive_client(command, [("是否执行？", " y ")])
        self.assertEqual(output.count("是否执行？"), 1)
        self.assertIn("[风险：中]", output)
        for unwanted in (
            "执行时限秒",
            "允许的地址：",
            "凭证值",
            "本机凭证文件绝对路径",
            "实际影响：",
        ):
            self.assertNotIn(unwanted, output)
        self.assertTrue((Path(self.directory.name) / "sum.c").exists())

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_unknown_interpreter_does_not_ask_for_resources(self):
        output = await self.interactive_client(
            "python3 -c 'print(42)'",
            [("是否执行？", "yes")],
            show_details=True,
        )
        self.assertNotIn("42\r\n", self.before_details)
        self.assertIn("42\r\n", output)
        self.assertNotIn("允许的地址：", output)
        self.assertNotIn("凭证值", output)

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_details_survive_next_business_request(self):
        output = await self.interactive_client(
            "python3 -c 'print(98765)'",
            [("是否执行？", "是")],
            show_details=True,
            chat_before_details=True,
        )
        self.assertIn("命令 1（任务 1）", output)
        self.assertIn("98765\r\n", output)

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_details_include_cancelled_commands(self):
        output = await self.interactive_client(
            "touch cancelled-history",
            [("是否执行？", "否")],
            show_details=True,
        )
        self.assertIn("命令 1（任务 1）", output)
        self.assertIn("状态：cancelled", output)
        self.assertFalse((Path(self.directory.name) / "cancelled-history").exists())

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_network_command_has_only_command_confirmation(self):
        output = await self.interactive_client("curl --version", [("是否执行？", "y")])
        self.assertEqual(output.count("是否执行？"), 1)
        self.assertNotIn("容器默认联网", output)
        self.assertNotIn("执行时限120秒", output)
        for unwanted in ("s 设置", "设置项：", "允许的地址：", "凭证值", "执行时限秒"):
            self.assertNotIn(unwanted, output)

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_invalid_confirmation_does_not_execute(self):
        output = await self.interactive_client(
            "touch invalid-confirmation",
            [
                ("是否执行？", "s"),
                ("是否执行？", "maybe"),
                ("是否执行？", ""),
            ],
        )
        self.assertIn("请输入y/yes", output)
        self.assertFalse((Path(self.directory.name) / "invalid-confirmation").exists())
        self.assertEqual(self.model.calls, 1)

    async def close_client(self):
        self.writer.close()
        await self.writer.wait_closed()

    async def stop_server(self):
        if self.server.returncode is None:
            self.server.terminate()
        await asyncio.wait_for(self.server.wait(), 10)

    async def exchange(self, kind, identity, payload, reader=None, writer=None):
        reader = reader or self.reader
        writer = writer or self.writer
        return await exchange(reader, writer, kind, identity, payload)

    async def test_expired_approval_waits_for_http_request(self):
        from tools.http_protocol import frame, parse_head, decode

        server_path = Path(os.environ["RAGENT_SERVER"]).with_name("agent-server-test")
        config = Path(self.directory.name) / "agent.json"
        process = await asyncio.create_subprocess_exec(
            str(server_path),
            "--config",
            str(config),
            env=dict(os.environ, RAGENT_TEST_APPROVAL_SECONDS="1"),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        writer = None
        try:
            assert process.stdout is not None
            line = await asyncio.wait_for(process.stdout.readline(), 10)
            port = int(line.strip().rsplit(b":", 1)[1])
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            await exchange(reader, writer, 7, 1, {"name": "expiry-test"})
            kind, proposal = await exchange(reader, writer, 3, 2, {"query": "创建文件"})
            self.assertEqual(kind, 102)
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(reader.read(1), 2.2)
            body = json.dumps({"continuation": proposal["continuation"]}).encode()
            writer.write(frame(8, 2, body))
            await writer.drain()
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            start, headers, length = parse_head(raw)
            self.assertIn(" 410 ", start)
            _, identity, response = decode(start, headers, await reader.readexactly(length))
            self.assertEqual(identity, 2)
            self.assertEqual(response["code"], "UPSTREAM_TIMEOUT")
        finally:
            if writer is not None:
                writer.close()
                await writer.wait_closed()
            if process.returncode is None:
                process.terminate()
            await asyncio.wait_for(process.wait(), 10)

    async def start_task(self):
        kind, _ = await self.exchange(7, 1, {"name": "local-project", "revisions": True})
        self.assertEqual(kind, 103)
        kind, proposal = await self.exchange(
            3, 2, {"query": "创建文件", "task_state": {"rounds": -100}}
        )
        self.assertEqual(kind, 102)
        self.assertNotIn("state", proposal)
        self.assertNotIn("task_state", proposal)
        self.assertEqual(proposal["commands"][0]["command"], "touch MUST-NOT-EXECUTE")
        return proposal

    async def test_question_protocol_restores_original_token(self):
        proposal = await self.start_task()
        for question in ("会覆盖吗？", "再解释一下"):
            kind, answer = await self.exchange(
                9,
                2,
                {
                    "continuation": proposal["continuation"],
                    "command_id": "write",
                    "question": question,
                },
            )
            self.assertEqual(kind, 105)
            self.assertEqual(answer["continuation"], proposal["continuation"])
            self.assertNotIn("state", answer)
            self.assertNotIn("question_history", answer)
            kind, status = await self.exchange(8, 2, {"continuation": proposal["continuation"]})
            self.assertEqual(kind, 104)
            self.assertTrue(status["active"])
        kind, final = await self.exchange(6, 2, {"continuation": proposal["continuation"]})
        self.assertEqual(kind, 100)
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(self.model.calls, 3)

    async def test_question_rejects_foreign_target_and_token_without_losing_parent(self):
        proposal = await self.start_task()
        for token, command, question in (
            ("forged", "write", "解释"),
            (proposal["continuation"], "foreign", "解释"),
            (proposal["continuation"], "write", "x" * 8193),
        ):
            kind, _ = await self.exchange(
                9,
                2,
                {
                    "continuation": token,
                    "command_id": command,
                    "question": question,
                },
            )
            self.assertEqual(kind, 101)
        self.assertEqual(self.model.calls, 1)
        kind, _ = await self.exchange(6, 2, {"continuation": proposal["continuation"]})
        self.assertEqual(kind, 100)

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_real_tty_question_then_reject_keeps_original_unexecuted(self):
        started = time.monotonic()
        output = await self.interactive_client(
            "touch original-question",
            [
                ("是否执行？", "　？　"),
                ("追问>", "会覆盖吗？"),
                ("是否执行？", "Ｎ"),
            ],
            interactive=True,
            unexecuted="original-question",
            input_delay=1,
        )
        elapsed = time.monotonic() - started
        duration = re.search(r"总耗时：(?:(\d+)h)?(?:(\d+)m)?(\d+)s", output)
        self.assertIsNotNone(duration)
        assert duration is not None
        seconds = sum(
            int(value or 0) * unit for value, unit in zip(duration.groups(), (3600, 60, 1))
        )
        self.assertLess(seconds, elapsed - 2)
        self.assertNotIn("请输入y/yes", output)
        self.assertIn(
            "即将执行：\r\ntouch original-question", re.sub(r"\x1b\[[0-9;]*m", "", output)
        )
        self.assertNotIn("风险等级：", output)
        self.assertIn("[风险：中]", output)
        self.assertIn("查证解释完成", output)
        self.assertIn('"level": 2', str(self.model.questions[0][1].content))
        self.assertFalse((Path(self.directory.name) / "original-question").exists())
        self.assertEqual(self.model.calls, 2)

    async def test_question_tool_result_returns_to_original_proposal(self):
        self.model.check_command = "ls"
        proposal = await self.start_task()
        kind, child = await self.exchange(
            9,
            2,
            {
                "continuation": proposal["continuation"],
                "command_id": "write",
                "question": "查证目录",
            },
        )
        self.assertEqual(kind, 102)
        self.assertNotEqual(child["continuation"], proposal["continuation"])
        kind, _ = await self.exchange(8, 2, {"continuation": proposal["continuation"]})
        self.assertEqual(kind, 101)
        kind, answer = await self.exchange(
            5,
            2,
            {
                "continuation": child["continuation"],
                "results": [
                    {"id": "check", "status": "success", "effect": "none", "text": "目录为空"}
                ],
            },
        )
        self.assertEqual(kind, 105)
        self.assertEqual(answer["continuation"], proposal["continuation"])
        self.assertIn("目录为空", str(self.model.questions[-1]))
        kind, result = await self.exchange(6, 2, {"continuation": proposal["continuation"]})
        self.assertEqual(kind, 100)
        self.assertEqual(result["status"], "cancelled")

    async def test_question_failure_keeps_original_confirmation(self):
        self.model.fail = True
        proposal = await self.start_task()
        kind, answer = await self.exchange(
            9,
            2,
            {
                "continuation": proposal["continuation"],
                "command_id": "write",
                "question": "解释",
            },
        )
        self.assertEqual(kind, 105)
        self.assertEqual(answer["status"], "failed")
        self.assertEqual(answer["continuation"], proposal["continuation"])
        kind, _ = await self.exchange(8, 2, {"continuation": proposal["continuation"]})
        self.assertEqual(kind, 104)
        kind, result = await self.exchange(6, 2, {"continuation": proposal["continuation"]})
        self.assertEqual(kind, 100)
        self.assertEqual(result["status"], "cancelled")

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_clarify_read_only_then_approve_original(self):
        self.model.check_command = "ls"
        output = await self.interactive_client(
            "touch original-approved",
            [
                ("是否执行？", "?"),
                ("追问>", "先检查目录"),
                ("是否执行？", "y"),
            ],
            interactive=True,
            unexecuted="original-approved",
        )
        self.assertTrue((Path(self.directory.name) / "original-approved").exists())
        self.assertIn("查证解释完成", output)
        self.assertEqual(output.count("是否执行？"), 2)
        self.assertTrue(any(isinstance(item, ToolMessage) for item in self.model.questions[-1]))

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_clarify_declining_auxiliary_command_cancels_original(self):
        self.model.check_command = "touch auxiliary-declined"
        output = await self.interactive_client(
            "touch original-declined",
            [
                ("是否执行？", "?"),
                ("追问>", "先做查证"),
                ("是否执行？", "否"),
            ],
            interactive=True,
            unexecuted="original-declined",
        )
        self.assertFalse((Path(self.directory.name) / "original-declined").exists())
        self.assertFalse((Path(self.directory.name) / "auxiliary-declined").exists())
        self.assertEqual(output.count("是否执行？"), 2)
        self.assertEqual(self.model.calls, 2)

    @unittest.skipUnless(os.environ.get("RAGENT_TEST_SANDBOX"), "显式启用本地TTY与容器验证")
    async def test_clarify_auxiliary_approval_does_not_approve_original(self):
        self.model.check_command = "touch auxiliary-approved"
        output = await self.interactive_client(
            "touch original-still-pending",
            [
                ("是否执行？", "?"),
                ("追问>", "先做查证"),
                ("是否执行？", "y"),
                ("是否执行？", "否"),
            ],
            interactive=True,
            unexecuted="original-still-pending",
        )
        self.assertTrue((Path(self.directory.name) / "auxiliary-approved").exists())
        self.assertFalse((Path(self.directory.name) / "original-still-pending").exists())
        self.assertEqual(output.count("是否执行？"), 3)
        self.assertIn("之前完成的修改保留", output)
        self.assertIn("查证操作（原命令仍待确认）", output)

    async def test_question_nesting_limit_and_cancellation_unwind(self):
        self.model.check_commands = [
            "touch auxiliary-1",
            "touch auxiliary-2",
            "touch auxiliary-3",
            "touch auxiliary-4",
        ]
        current = await self.start_task()
        parents = [current["continuation"]]
        command_id = "write"
        for _ in range(4):
            kind, current = await self.exchange(
                9,
                2,
                {
                    "continuation": current["continuation"],
                    "command_id": command_id,
                    "question": "继续解释当前操作",
                },
            )
            self.assertEqual(kind, 102)
            parents.append(current["continuation"])
            command_id = "check"
        kind, _ = await self.exchange(
            9,
            2,
            {
                "continuation": current["continuation"],
                "command_id": command_id,
                "question": "超限",
            },
        )
        self.assertEqual(kind, 101)
        for parent in reversed(parents[:-1]):
            kind, answer = await self.exchange(6, 2, {"continuation": parents.pop()})
            self.assertEqual(kind, 105)
            self.assertEqual(answer["status"], "cancelled")
            self.assertEqual(answer["continuation"], parent)
            kind, status = await self.exchange(8, 2, {"continuation": parent})
            self.assertEqual(kind, 104)
            self.assertFalse(status["active"])
            kind, _ = await self.exchange(
                9,
                2,
                {
                    "continuation": parent,
                    "command_id": "check",
                    "question": "拒绝后再次追问",
                },
            )
            self.assertEqual(kind, 101)
        kind, result = await self.exchange(6, 2, {"continuation": parents[0]})
        self.assertEqual(kind, 100)
        self.assertEqual(result["status"], "cancelled")

    async def test_question_rejects_invalid_risk_metadata(self):
        proposal = await self.start_task()
        for policy in ([], {"level": "high", "risks": []}, {"level": 9, "risks": []}):
            kind, _ = await self.exchange(
                9,
                2,
                {
                    "continuation": proposal["continuation"],
                    "command_id": "write",
                    "question": "风险是什么",
                    "policy": policy,
                },
            )
            self.assertEqual(kind, 101)
        kind, _ = await self.exchange(8, 2, {"continuation": proposal["continuation"]})
        self.assertEqual(kind, 104)
        self.assertEqual(self.model.calls, 1)

    async def test_real_client_observes_its_own_directory(self):
        self.model.command = "pwd"
        client = Path(os.environ["RAGENT_SERVER"]).with_name("agent")
        process = await asyncio.create_subprocess_exec(
            str(client),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            stdin=asyncio.subprocess.PIPE,
            cwd=self.directory.name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output, errors = await asyncio.wait_for(
            process.communicate("/cmd 查看工作目录\n/exit\n".encode()), 15
        )
        self.assertEqual(process.returncode, 0, errors.decode())
        self.assertIn("根据本地结果完成", output.decode())
        from langchain_core.messages import ToolMessage

        messages = [m for m in self.model.results if isinstance(m, ToolMessage)]
        self.assertIn(self.directory.name, messages[0].content)

    async def test_real_client_without_tty_does_not_write(self):
        client = Path(os.environ["RAGENT_SERVER"]).with_name("agent")
        process = await asyncio.create_subprocess_exec(
            str(client),
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "--mode",
            "cmd",
            "--query",
            "创建文件",
            cwd=self.directory.name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, errors = await asyncio.wait_for(process.communicate(), 15)
        self.assertEqual(process.returncode, 3, errors.decode())
        self.assertEqual(self.model.calls, 1)
        self.assertFalse((Path(self.directory.name) / "MUST-NOT-EXECUTE").exists())

    async def test_results_and_one_time_continuation(self):
        proposal = await self.start_task()
        bad, _ = await self.exchange(5, 2, {"continuation": "forged", "results": []})
        self.assertEqual(bad, 101)
        kind, heartbeat = await self.exchange(8, 2, {"continuation": proposal["continuation"]})
        self.assertEqual(kind, 104)
        self.assertTrue(heartbeat["active"])
        payload = {
            "continuation": proposal["continuation"],
            "results": [
                {"id": "write", "status": "success", "text": "实际本地完成", "effect": "committed"}
            ],
        }
        kind, result = await self.exchange(5, 2, payload)
        self.assertEqual(kind, 100)
        self.assertEqual(result["actions"][0]["status"], "success")
        self.assertEqual(self.model.calls, 2)
        replay, _ = await self.exchange(5, 2, payload)
        self.assertEqual(replay, 101)
        self.assertEqual(self.model.calls, 2)

    async def test_cancel_does_not_reenter_model(self):
        proposal = await self.start_task()
        kind, result = await self.exchange(6, 2, {"continuation": proposal["continuation"]})
        self.assertEqual(kind, 100)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self.model.calls, 1)

    async def test_other_connection_cannot_use_continuation(self):
        proposal = await self.start_task()
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            kind, _ = await self.exchange(
                5, 2, {"continuation": proposal["continuation"], "results": []}, reader, writer
            )
            self.assertEqual(kind, 101)
            self.assertEqual(self.model.calls, 1)
        finally:
            writer.close()
            await writer.wait_closed()


if __name__ == "__main__":
    unittest.main()
