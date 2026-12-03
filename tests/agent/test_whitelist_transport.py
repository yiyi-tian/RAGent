"""使用独立测试HOME验证真实C客户端，不读写当前用户白名单。"""

import asyncio
import json
import os
from pathlib import Path
import pty
import tempfile
import unittest
from aiohttp.test_utils import TestServer
from langchain_core.messages import AIMessage
from ragent.__main__ import create_app
from tools.http_protocol import exchange
from test_whitelist import ManagementModel


@unittest.skipUnless(
    os.environ.get("RAGENT_SERVER") and os.environ.get("RAGENT_WHITELIST_HOME_FIXTURE"),
    "需要C程序及测试HOME隔离库",
)
class WhitelistTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.config = self.home / ".config/ragent/rules.yaml"
        self.model = ManagementModel({"action": "update", "remove": ["git"]})
        self.backend = TestServer(create_app(model=self.model))
        await self.backend.start_server()
        self.addAsyncCleanup(self.backend.close)
        settings = self.root / "server.json"
        settings.write_text(
            json.dumps({"port": 0, "agent_url": str(self.backend.make_url("/tasks"))})
        )
        self.server = await asyncio.create_subprocess_exec(
            os.environ["RAGENT_SERVER"],
            "--config",
            str(settings),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self.addAsyncCleanup(self.stop_server)
        assert self.server.stdout is not None
        line = await asyncio.wait_for(self.server.stdout.readline(), 15)
        self.port = int(line.strip().rsplit(b":", 1)[1])
        self.environment = dict(
            os.environ,
            RAGENT_TEST_HOME=str(self.home),
            LD_PRELOAD=os.environ["RAGENT_WHITELIST_HOME_FIXTURE"],
            TERM="dumb",
        )
        self.client = Path(os.environ["RAGENT_SERVER"]).with_name("agent")

    async def stop_server(self):
        if self.server.returncode is None:
            self.server.terminate()
        await asyncio.wait_for(self.server.wait(), 10)

    def write_config(self, value):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.parent.chmod(0o700)
        self.config.parent.parent.chmod(0o700)
        self.config.write_text(value)
        self.config.chmod(0o600)

    def safe_rules(self):
        return [
            json.loads(line.removeprefix("  - "))
            for line in self.config.read_text().split("conditional_commands:", 1)[0].splitlines()
            if line.startswith("  - ")
        ]

    async def run_repl(self, text, *arguments):
        process = await asyncio.create_subprocess_exec(
            str(self.client),
            "--port",
            str(self.port),
            *arguments,
            env=self.environment,
            cwd=self.root,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output, error = await asyncio.wait_for(process.communicate(text.encode()), 20)
        self.assertEqual(process.returncode, 0, (output + error).decode(errors="replace"))
        return (output + error).decode()

    async def interactive(self, query, prompts, auto=False, change=None):
        master, slave = pty.openpty()
        os.set_blocking(master, False)
        process = await asyncio.create_subprocess_exec(
            str(self.client),
            "--port",
            str(self.port),
            env=self.environment,
            cwd=self.root,
            stdin=slave,
            stdout=slave,
            stderr=slave,
        )
        os.close(slave)
        output = bytearray()
        cursor = 0

        async def wait_for(text):
            nonlocal cursor
            deadline = asyncio.get_running_loop().time() + 20
            while text.encode() not in output[cursor:]:
                if asyncio.get_running_loop().time() >= deadline:
                    self.fail("缺少输出：" + text + "\n" + output.decode(errors="replace"))
                try:
                    block = os.read(master, 65536)
                except BlockingIOError:
                    await asyncio.sleep(0.01)
                    continue
                if not block:
                    self.fail("客户端已关闭连接")
                output.extend(block)
            cursor = output.index(text.encode(), cursor) + len(text.encode())

        try:
            await wait_for("agent>")
            if auto:
                os.write(master, b"/permissions\n")
                await wait_for("agent>")
            os.write(master, query.encode() + b"\n")
            for expected, reply in prompts:
                await wait_for(expected)
                if change is not None:
                    self.write_config(change)
                os.write(master, reply.encode() + b"\n")
            await wait_for("agent>")
            os.write(master, b"/details\n/exit\n")
            await asyncio.wait_for(process.wait(), 10)
            while True:
                try:
                    block = os.read(master, 65536)
                    if not block:
                        break
                    output.extend(block)
                except (OSError, BlockingIOError):
                    break
            self.assertEqual(process.returncode, 0, output.decode(errors="replace"))
            return output.decode(errors="replace")
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
            os.close(master)

    async def test_command_help_is_local_and_permissions_help_does_not_toggle(self):
        general = await self.run_repl("/help\n/exit\n")
        for command in ("/rules help", "/details help", "/permissions help"):
            self.assertIn(command, general)
        self.assertNotIn("/details --page", general)
        specific = await self.run_repl(
            "/rules help\n/details help\n/permissions help\n/permissions\n/exit\n"
        )
        for category in (
            "safe_commands",
            "conditional_commands",
            "dangerous_commands",
            "forbidden_commands",
        ):
            self.assertIn(category, specific)
        self.assertIn("/details --page", specific)
        self.assertIn("当前执行权限：自动执行", specific)
        self.assertEqual(self.model.calls, 0)

    async def test_local_show_defaults_does_not_call_model(self):
        output = await self.run_repl("/rules\n/exit\n")
        self.assertIn("直接放行：ls、pwd", output)
        self.assertIn("始终确认：rm、mv、cp、chmod", output)
        self.assertNotIn('"safe_commands"', output)
        self.assertIn("内置默认", output)
        self.assertEqual(self.model.calls, 0)
        self.assertFalse(self.config.exists())

    async def test_empty_file_disables_every_host_observer(self):
        self.write_config("safe_commands: []\n")
        output = await self.run_repl("/rules check\n/exit\n")
        self.assertIn("直接放行：（空）", output)
        result = await self.policy("git status")
        self.assertEqual(result["environment"], "container")
        self.assertFalse(result["host_readonly_allowed"])

    async def policy(self, command):
        program = self.client.with_name("ragent-policy")
        process = await asyncio.create_subprocess_exec(
            str(program),
            env=self.environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        output, _ = await asyncio.wait_for(
            process.communicate(json.dumps({"command": command}).encode()), 10
        )
        self.assertEqual(process.returncode, 0)
        return json.loads(output)

    async def test_git_special_case_and_pipeline_cannot_bypass_removal(self):
        self.write_config("safe_commands: [ls, pwd]\n")
        for command in ("git status", "/usr/bin/git log", "ls | head", "cat x"):
            self.assertEqual((await self.policy(command))["environment"], "container")
        self.assertEqual((await self.policy("ls"))["environment"], "host_readonly")
        observer = self.client.with_name("ragent-observe")
        process = await asyncio.create_subprocess_exec(
            str(observer),
            env=self.environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await process.communicate(
            json.dumps({"workspace": str(self.root), "command": "git status"}).encode()
        )
        self.assertEqual(process.returncode, 126)

    async def test_direct_change_still_confirms_in_auto_mode(self):
        output = await self.interactive("/rules remove git", [("是否修改白名单？", "y")], auto=True)
        self.assertNotIn("git", self.safe_rules())
        self.assertIn("白名单已更新", output)
        self.assertEqual(self.model.calls, 0)

    async def test_disabled_observer_still_requires_confirmation_without_tty(self):
        self.write_config("safe_commands: [ls]\n")

        async def invoke(messages, allowed):
            return AIMessage(
                content="",
                tool_calls=[{"name": "run_command", "args": {"command": "pwd"}, "id": "pwd"}],
            )

        self.model.ainvoke = invoke
        process = await asyncio.create_subprocess_exec(
            str(self.client),
            "--port",
            str(self.port),
            "--mode",
            "cmd",
            "--query",
            "查看目录",
            env=self.environment,
            cwd=self.root,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output, error = await asyncio.wait_for(process.communicate(), 15)
        self.assertEqual(process.returncode, 3, (output + error).decode())
        self.assertIn("需要交互确认", (output + error).decode())
        self.assertEqual(self.config.read_text(), "safe_commands: [ls]\n")

    async def test_natural_prefixed_management_and_details(self):
        output = await self.interactive("/rules 请移除git", [("是否修改白名单？", "y")])
        self.assertNotIn("git", self.safe_rules())
        self.assertIn("白名单操作已完成", output)
        self.assertEqual(self.model.allowed[0], ["manage_whitelist"])
        self.assertNotIn("即将执行：", output)

    async def test_normal_agent_dialogue_can_manage(self):
        await self.interactive("请把git移出宿主机观察白名单", [("是否修改白名单？", "y")])
        self.assertNotIn("git", self.safe_rules())
        self.assertIn("run_command", self.model.allowed[0])

    async def test_refusal_leaves_configuration_unchanged(self):
        await self.interactive("/rules 请移除git", [("是否修改白名单？", "否")], auto=True)
        self.assertFalse(self.config.exists())
        self.assertEqual(self.model.calls, 1)

    async def test_conflict_does_not_overwrite_other_client(self):
        self.write_config("safe_commands: [ls, git]\n")
        output = await self.interactive(
            "/rules remove git", [("是否修改白名单？", "y")], change="safe_commands: [pwd]\n"
        )
        self.assertEqual(self.config.read_text(), "safe_commands: [pwd]\n")
        self.assertIn("确认期间已变化", output)

    async def test_non_tty_management_does_not_write(self):
        process = await asyncio.create_subprocess_exec(
            str(self.client),
            "--port",
            str(self.port),
            "--mode",
            "cmd",
            "--query",
            "移除git白名单",
            env=self.environment,
            cwd=self.root,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(process.communicate(), 15)
        self.assertEqual(process.returncode, 3)
        self.assertFalse(self.config.exists())

    async def test_rule_without_arguments_displays_its_scope(self):
        output = await self.interactive(
            "/rules add safe_commands touch", [("是否修改白名单？", "y")]
        )
        self.assertIn("仅匹配不带参数的调用", output)
        listing = await self.run_repl("/rules\n/exit\n")
        self.assertIn("touch（仅无参数）", listing)
        self.assertEqual((await self.policy("touch"))["direct_argv"], ["touch"])
        self.assertNotIn("direct_argv", await self.policy("touch example.txt"))

    async def test_rules_add_remove_exact_argv(self):
        await self.interactive(
            "/rules add safe_commands touch 'with space'", [("是否修改白名单？", "y")]
        )
        result = await self.policy("touch 'with space'")
        self.assertEqual(result["direct_argv"], ["touch", "with space"])
        self.assertFalse(result["host_readonly_allowed"])
        self.assertNotIn("direct_argv", await self.policy("touch other"))
        self.assertNotIn("direct_argv", await self.policy("touch 'with space' > output"))
        self.assertNotIn("direct_argv", await self.policy("touch 'with space' &"))
        self.assertIsNotNone((await self.policy('pwd && /usr/bin/sudo "$x"'))["denial_reason"])
        self.assertTrue((await self.policy("rm target"))["force_confirmation"])
        await self.interactive(
            "/rules remove safe_commands touch 'with space'", [("是否修改白名单？", "y")]
        )
        self.assertNotIn("direct_argv", await self.policy("touch 'with space'"))

    async def test_natural_language_custom_rule(self):
        self.model.action = {
            "action": "rule_add",
            "group": "safe_commands",
            "entry": ["stat", "sample"],
        }
        await self.interactive("/rules 添加stat规则", [("是否修改白名单？", "y")])
        self.assertEqual((await self.policy("stat sample"))["direct_argv"], ["stat", "sample"])

    async def test_unknown_program_cannot_be_added(self):
        output = await self.interactive("/rules add python3", [])
        self.assertIn("/rules add conditional_commands touch notes.txt", output)
        self.assertIn("/rules help", output)
        self.assertNotIn("是否修改白名单？", output)
        self.assertFalse(self.config.exists())

    async def test_invalid_file_blocks_shell_but_reset_repairs(self):
        self.write_config("unknown: [python3]\n")
        self.assertIsNotNone((await self.policy("pwd"))["denial_reason"])
        await self.interactive("/rules reset", [("是否修改白名单？", "y")])
        self.assertEqual(len(self.safe_rules()), 11)
        self.assertEqual((await self.policy("pwd"))["environment"], "host_readonly")

    async def test_undeclared_client_cannot_receive_management_proposals(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            await exchange(reader, writer, 7, 1, {"name": "old-client"})
            kind, answer = await exchange(reader, writer, 3, 2, {"query": "管理白名单"})
            self.assertEqual(kind, 100)
            self.assertEqual(answer["status"], "failed")
            self.assertNotIn("manage_whitelist", self.model.allowed[0])
        finally:
            writer.close()
            await writer.wait_closed()
