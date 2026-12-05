"""模式能力、历史资料分离和实时日期的回归。"""

from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from ragent.agent import answer
from ragent.history import history_messages
from ragent.prompts import current_time_message, mode_instruction
from ragent.tasks import new_task


class ContextTests(unittest.IsolatedAsyncioTestCase):
    async def test_restricted_modes_reject_file_tool_and_prompt_switch(self):
        class Model:
            def __init__(self):
                self.calls = 0
                self.messages = []

            async def ainvoke(self, messages, allowed):
                self.calls += 1
                self.messages = list(messages)
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "run_command",
                            "args": {"command": "rm two_sum"},
                            "id": "bad",
                        }
                    ],
                )

        for mode in ("chat", "rag"):
            model = Model()
            result = await answer("请删除two_sum", mode, model=model)
            self.assertIn("/agent或/cmd", result["text"])
            self.assertNotIn("success", result["text"])
            self.assertFalse(any(action["tool"] == "run_command" for action in result["actions"]))
            self.assertEqual(model.calls, 1)
            self.assertIn("不能", str(model.messages[0].content))

    def test_answers_are_plain_and_execution_is_not_an_assistant_message(self):
        action = {
            "command": "rm two_sum",
            "status": "failed",
            "effect": "unknown",
            "execution": "completed",
            "exit_code": 1,
        }
        messages = history_messages(
            [
                {"role": "user", "content": "删除two_sum", "followups": ["先解释风险"]},
                {"role": "assistant", "content": "删除失败，文件不存在。", "execution": [action]},
            ]
        )
        answers = [message.content for message in messages if isinstance(message, AIMessage)]
        self.assertEqual(answers, ["删除失败，文件不存在。"])
        self.assertEqual(len(messages), 3)
        self.assertIsInstance(messages[-1], HumanMessage)
        self.assertIn('"command": "rm two_sum"', str(messages[-1].content))
        self.assertIn("不是当前状态", str(messages[-1].content))
        self.assertFalse(
            any(isinstance(message, (SystemMessage, ToolMessage)) for message in messages)
        )

    def test_optional_history_fields_are_bounded_and_cannot_change_roles(self):
        for user, assistant in (
            ({"execution": []}, {}),
            ({}, {"followups": []}),
            ({"followups": ["x" * 513]}, {}),
            ({}, {"execution": [{"command": "rm", "status": "success"}]}),
            ({"followups": None}, {}),
            ({}, {"execution": None}),
        ):
            with self.assertRaises(ValueError):
                history_messages(
                    [
                        {"role": "user", "content": "问题", **user},
                        {"role": "assistant", "content": "回答", **assistant},
                    ]
                )

    async def test_user_requested_json_is_not_unwrapped_or_rewritten(self):
        text = json.dumps({"answer": "示例", "execution": []}, ensure_ascii=False)

        class Model:
            async def ainvoke(self, messages, allowed):
                return AIMessage(content=text)

        result = await answer("请返回含answer和execution字段的JSON示例", "chat", model=Model())
        self.assertEqual(result["text"], text)

    def test_command_modes_require_actual_results_instead_of_history_claims(self):
        for mode in ("agent", "cmd"):
            state = new_task("查看two_sum", mode, {"name": "project", "cwd": "."})
            self.assertIn(f"当前为{mode.upper()}模式", str(state["messages"]))
            self.assertIn("本机事实以本次工具结果为准", str(state["messages"]))
        self.assertIn("原生联网", mode_instruction("chat"))
        self.assertIn("仅检索导入的 PDF 和 Markdown", mode_instruction("rag"))

    def test_clock_refreshes_after_midnight_with_explicit_timezone(self):
        zone = timezone(timedelta(hours=8))
        first = datetime(2026, 11, 22, 23, 59, tzinfo=zone)
        second = datetime(2026, 11, 23, 0, 1, tzinfo=zone)
        with patch("ragent.prompts.datetime") as clock:
            clock.now.return_value.astimezone.side_effect = [first, second]
            before = current_time_message()
            after = current_time_message()
        self.assertIn("2026-11-22T23:59:00+08:00", str(before.content))
        self.assertIn("星期日", str(before.content))
        self.assertIn("2026-11-23T00:01:00+08:00", str(after.content))
        self.assertIn("星期一", str(after.content))
