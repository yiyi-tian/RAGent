"""命令提案及结果续行，不在服务端启动Shell或执行器。"""

import json
import unittest
from typing import Literal

from langchain_core.messages import AIMessage, SystemMessage, ToolMessage

from ragent.agent import RETRIEVAL_INSTRUCTION
from ragent.evidence import render_citations
from ragent.tasks import advance_task, new_task


class Script:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.messages = []
        self.allowed = []

    async def ainvoke(self, messages, allowed):
        self.messages.append(list(messages))
        self.allowed.append(list(allowed))
        return next(self.replies)


class TaskTests(unittest.IsolatedAsyncioTestCase):
    def test_citations_group_locations_without_merging_same_named_documents(self):
        sources = [
            {
                "source": "guide.pdf，第3页",
                "document_id": document,
                "chunk_id": chunk,
                "text": "片段",
                "score": 0.8,
            }
            for document, chunk in (("first", "a"), ("first", "b"), ("other", "c"))
        ]
        text, citations = render_citations(
            "甲【证据2】[证据1]。乙【证据3†L1-L2】。丙【证据99】。", sources
        )
        self.assertEqual(text, "甲[1]。乙[2]。丙。")
        self.assertEqual([source["chunk_id"] for source in citations], ["b", "c"])
        self.assertNotIn("document_id", citations[0])

        code = "```bash\npwd\n```"
        text, citations = render_citations(code + "[证据1]\n\n下一段", sources)
        self.assertEqual(text, code + "\n[1]\n\n下一段")
        self.assertEqual([source["chunk_id"] for source in citations], ["a"])

    def test_citations_remove_unbound_internal_markers(self):
        text, citations = render_citations("无效【4†L79-L79】[证据2]。见 [链接](https://example.com)。", [])
        self.assertEqual(text, "无效。见 [链接](https://example.com)。")
        self.assertFalse(citations)

    def task(self, mode: Literal["cmd", "agent"] = "cmd"):
        return new_task("查看项目再修改", mode, {"name": "project", "cwd": "."})

    async def test_pause_and_resume_preserves_tool_identity(self):
        model = Script(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "run_command", "args": {"command": "pwd"}, "id": "original-id"}
                    ],
                ),
                AIMessage(content="结果已确认"),
            ]
        )
        proposal = await advance_task(self.task(), model)
        self.assertEqual(
            proposal["commands"],
            [
                {
                    "id": "original-id",
                    "command": "pwd",
                    "cwd": ".",
                }
            ],
        )
        self.assertEqual(len(model.messages), 1)
        state = json.loads(json.dumps(proposal["state"]))
        final = await advance_task(
            state,
            model,
            results=[
                {"id": "original-id", "status": "success", "effect": "none", "text": "/project"}
            ],
        )
        self.assertEqual(final["status"], "completed")
        message = model.messages[1][-1]
        self.assertIsInstance(message, ToolMessage)
        self.assertEqual(message.tool_call_id, "original-id")
        self.assertIn("/project", message.content)

    async def test_retrieval_and_command_results_are_complete(self):
        model = Script(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "run_command", "args": {"command": "pwd"}, "id": "command"},
                        {"name": "search_documents", "args": {"query": "pwd"}, "id": "search"},
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "search_documents", "args": {"query": "pwd"}, "id": "again"}
                    ],
                ),
                AIMessage(
                    content="有证据的说明[证据1]。本次目录为 /project。"
                    "重复引用[证据1]，无效引用[证据99]。"
                ),
            ]
        )

        async def retrieve(query):
            self.assertIn("查看项目再修改", query)
            return {
                "text": "手册证据",
                "sources": [
                    {"source": "pwd(1)", "chunk_id": "pwd", "text": "手册证据", "score": 0.9},
                    {"source": "meeting.pdf", "chunk_id": "pdf", "text": "会议", "score": 0.5},
                ],
            }

        proposal = await advance_task(self.task("agent"), model, retrieve)
        final = await advance_task(
            proposal["state"],
            model,
            retrieve,
            [{"id": "command", "status": "success", "effect": "none", "text": "/project"}],
        )
        results = [message for message in model.messages[1] if isinstance(message, ToolMessage)]
        self.assertEqual([message.tool_call_id for message in results], ["command", "search"])
        repeated = model.messages[2][-1]
        self.assertIsInstance(repeated, ToolMessage)
        self.assertIn("[证据1] pwd(1)", repeated.content)
        grounding = [
            message
            for message in model.messages[2]
            if isinstance(message, SystemMessage) and message.content == RETRIEVAL_INSTRUCTION
        ]
        self.assertEqual(len(grounding), 1)
        self.assertEqual([source["chunk_id"] for source in final["sources"]], ["pwd"])
        self.assertIn("有证据的说明[1]。", final["text"])
        self.assertIn("本次目录为 /project。", final["text"])
        self.assertNotIn("证据99", final["text"])

    async def test_cancel_never_calls_model_again(self):
        model = Script(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "run_command", "args": {"command": "rm file"}, "id": "delete"}
                    ],
                )
            ]
        )
        proposal = await advance_task(self.task(), model)
        final = await advance_task(
            proposal["state"],
            model,
            results=[{"id": "delete", "status": "cancelled", "effect": "none", "text": "用户拒绝"}],
        )
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(len(model.messages), 1)

    async def test_unknown_effect_stops_without_retry(self):
        model = Script(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "run_command", "args": {"command": "touch file"}, "id": "write"}
                    ],
                )
            ]
        )
        proposal = await advance_task(self.task(), model)
        final = await advance_task(
            proposal["state"],
            model,
            results=[
                {
                    "id": "write",
                    "status": "failed",
                    "effect": "unknown",
                    "text": "rm: cannot remove missing: No such file or directory",
                    "exit_code": 1,
                    "code": "COMMAND_FAILED",
                }
            ],
        )
        self.assertEqual(final["status"], "incomplete")
        self.assertIn("退出码 1", final["text"])
        self.assertIn("COMMAND_FAILED", final["text"])
        self.assertIn("No such file or directory", final["text"])
        self.assertEqual(len(model.messages), 1)

    async def test_mismatched_result_rejected(self):
        model = Script(
            [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "run_command", "args": {"command": "pwd"}, "id": "one"}],
                )
            ]
        )
        proposal = await advance_task(self.task(), model)
        with self.assertRaises(ValueError):
            await advance_task(
                proposal["state"],
                model,
                results=[{"id": "other", "status": "success", "effect": "none", "text": "fake"}],
            )
        self.assertEqual(len(model.messages), 1)

    async def test_retrieval_failure_stops_related_commands(self):
        from rag.services import ServiceError

        async def unavailable(query):
            raise ServiceError("受控依赖故障")

        model = Script(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "search_documents", "args": {"query": "ls"}, "id": "search"},
                        {"name": "run_command", "args": {"command": "touch file"}, "id": "write"},
                    ],
                )
            ]
        )
        state = new_task("先检索，再操作", "agent", {"name": "fixture"})
        state["actions"].append(
            {"tool": "run_command", "status": "success", "summary": "此前已完成写入"}
        )
        final = await advance_task(state, model, unavailable)
        self.assertEqual(final["status"], "incomplete")
        self.assertNotIn("commands", final)
        self.assertEqual(final["actions"][0]["status"], "success")
        self.assertEqual(final["actions"][1]["status"], "failed")
        self.assertEqual(len(model.messages), 1)

    async def test_resource_requests_require_client_support_and_preserve_scope(self):
        args = {"command": "tool --version", "read_only_dir": "/opt/tool", "network": True}
        call = AIMessage(content="", tool_calls=[{"name": "run_command", "args": args, "id": "x"}])
        final = AIMessage(content="客户端无法批准该操作")
        legacy = await advance_task(new_task("检查工具", "cmd", {}), Script([call, final]))
        self.assertEqual(legacy["kind"], "final")
        workspace = {"resource_approvals": True}
        supported = await advance_task(new_task("检查工具", "cmd", workspace), Script([call]))
        self.assertEqual(supported["commands"], [{"id": "x", "cwd": ".", **args}])

    async def test_unknown_command_arguments_are_rejected(self):
        model = Script(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "run_command",
                            "args": {"command": "echo x", "approved": True},
                            "id": "bad",
                        }
                    ],
                ),
                AIMessage(content="参数无效，未执行"),
            ]
        )
        final = await advance_task(self.task(), model)
        self.assertEqual(final["kind"], "final")
        self.assertNotIn("commands", final)

    async def test_round_count_survives_resume(self):
        calls = []
        for index in range(3):
            calls.append(
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "run_command",
                            "args": {"command": "pwd"},
                            "id": str(index),
                        }
                    ],
                )
            )
        calls.append(AIMessage(content="预算内总结完成"))
        model = Script(calls)
        state = self.task()
        state["max_rounds"] = 4
        proposal = await advance_task(state, model)
        for index in range(3):
            proposal = await advance_task(
                proposal["state"],
                model,
                results=[
                    {
                        "id": str(index),
                        "status": "success",
                        "effect": "none",
                        "text": "/project",
                    }
                ],
            )
        self.assertEqual(proposal["status"], "completed")
        self.assertEqual(len(model.messages), 4)
        self.assertEqual(model.allowed[-1], [])


class QuestionTests(unittest.IsolatedAsyncioTestCase):
    async def parent(self):
        model = Script(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "run_command",
                            "args": {"command": "touch original"},
                            "id": "write",
                        }
                    ],
                )
            ]
        )
        proposal = await advance_task(new_task("创建文件", "cmd", {"name": "test"}), model)
        return proposal["state"]


if __name__ == "__main__":
    unittest.main()
