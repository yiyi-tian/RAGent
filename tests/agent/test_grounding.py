"""查询意图保留和检索证据约束，不调用真实模型。"""

import unittest
from unittest.mock import AsyncMock, call

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from rag.services import ServiceError
from ragent.agent import RETRIEVAL_INSTRUCTION, RetrievalError, answer


class InspectingModel:
    def __init__(self, tool_query):
        self.tool_query = tool_query
        self.contexts = []

    async def ainvoke(self, messages, allowed):
        self.contexts.append(list(messages))
        if len(self.contexts) == 1:
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "search_documents",
                        "args": {"query": self.tool_query},
                        "id": "search-1",
                    }
                ],
            )
        return AIMessage(content="根据证据回答")


class GroundingTests(unittest.IsolatedAsyncioTestCase):
    async def test_rag_uses_context_only_for_short_related_queries_or_references(self):
        previous = "什么是 root 用户？"
        history = [
            {"role": "user", "content": previous},
            {"role": "assistant", "content": "上一轮回答。"},
        ]
        context = f"\n上一问的主题：{previous}"
        miss = {"text": "未找到相关资料。", "sources": [], "no_match": True}
        hit = {"text": "查到证据", "sources": []}
        followup = "那它的默认 UID 呢？"
        uid_focus = "root superuser numeric user ID UID Linux accounts always"
        root_focus = "\n检索重点：Linux root user、superuser、根目录（root directory）"
        directory = "什么是根目录 /？"
        long_query = "如何查看系统中的 root 用户最近一次登录记录并确认它的来源？"
        comparison = "root 用户的 UID 和普通用户的 UID 如何分配？"
        for query, prior, results, expected in (
            ("什么是root", history, [miss, hit], ["什么是root", "什么是root" + context]),
            ("root 是什么？", history, [miss, miss], ["root 是什么？", "root 是什么？" + context]),
            (previous, history, [hit], [previous]),
            (previous, history, [miss], [previous]),
            (followup, history, [hit], [uid_focus]),
            ("root 用户的 UID 是多少？", None, [hit], [uid_focus]),
            (comparison, None, [hit], [comparison]),
            (directory, history, [miss], [directory]),
            ("什么是root", None, [miss, hit], ["什么是root", "什么是root" + root_focus]),
            ("root 是什么？", None, [miss, miss], ["root 是什么？", "root 是什么？" + root_focus]),
            ("什么是epoll", None, [miss], ["什么是epoll"]),
            (long_query, history, [miss], [long_query]),
        ):
            with self.subTest(query=query, history=prior is not None):
                retriever = AsyncMock(side_effect=results)
                model = AsyncMock()
                model.ainvoke.return_value = AIMessage(content="依据资料回答。")
                result = await answer(query, "rag", model, retriever=retriever, history=prior)
                self.assertEqual(retriever.await_args_list, [call(text) for text in expected])
                if results[-1] is hit:
                    model.ainvoke.assert_awaited_once()
                    self.assertEqual(result["text"], "依据资料回答。")
                else:
                    model.ainvoke.assert_not_awaited()
                    self.assertIn("补充具体对象", result["text"])

    async def test_rag_distinguishes_local_requests_from_command_explanations(self):
        model = AsyncMock()
        model.ainvoke.return_value = AIMessage(content="依据资料回答。")
        retriever = AsyncMock(return_value={"text": "查到证据", "sources": []})
        for query in (
            "我要你查看当前工作区有哪些文件。",
            "查看本机的负载和进程数",
            "根据知识库告诉我当前系统负载和进程数，要求是真实机器结果。",
        ):
            result = await answer(query, "rag", model, retriever=retriever)
            self.assertIn("/agent", result["text"])
            self.assertFalse(result["actions"])
        retriever.assert_not_awaited()
        model.ainvoke.assert_not_awaited()
        query = "查看当前系统负载的命令是什么？"
        await answer(query, "rag", model, retriever=retriever)
        retriever.assert_awaited_once_with(query)
        model.ainvoke.assert_awaited_once()

    async def test_pipefail_search_targets_status_without_changing_user_question(self):
        query = "bash 管道默认用哪条命令的退出状态？pipefail 开启后呢？"
        model = AsyncMock()
        model.ainvoke.return_value = AIMessage(content="依据资料回答。")
        retriever = AsyncMock(return_value={"text": "查到证据", "sources": []})
        await answer(query, "rag", model, retriever=retriever)
        retriever.assert_awaited_once_with(
            query + "\n检索重点：Bash pipeline exit status, pipefail, set -o"
        )
        messages = model.ainvoke.await_args.args[0]
        self.assertTrue(any(isinstance(m, HumanMessage) and m.content == query for m in messages))

    async def test_rag_empty_and_failed_search_do_not_retry_with_history(self):
        history = [
            {"role": "user", "content": "介绍 root 用户"},
            {"role": "assistant", "content": "收到。"},
        ]
        model = AsyncMock()
        empty = AsyncMock(return_value={"text": "知识库为空。", "sources": [], "empty": True})
        result = await answer("什么是root", "rag", model, retriever=empty, history=history)
        self.assertEqual(result["text"], "知识库为空。")
        empty.assert_awaited_once_with("什么是root")
        failed = AsyncMock(side_effect=ServiceError("受控 Qdrant 故障"))
        with self.assertRaises(RetrievalError):
            await answer("什么是root", "rag", model, retriever=failed, history=history)
        failed.assert_awaited_once_with("什么是root")
        model.ainvoke.assert_not_awaited()

    async def test_agent_preserves_original_intent_and_tool_history(self):
        query = "grep 的退出状态 0、1、2 分别表示什么？"
        retrieve = AsyncMock(return_value={"text": "grep(1)：退出状态说明", "sources": []})
        model = InspectingModel("grep")
        await answer(query, "agent", model, retriever=retrieve)
        retrieve.assert_awaited_once_with(query + "\n检索重点：grep")
        context = model.contexts[-1]
        self.assertTrue(any(isinstance(m, HumanMessage) and m.content == query for m in context))
        instructions = [m.content for m in context if isinstance(m, SystemMessage)]
        self.assertIn(RETRIEVAL_INSTRUCTION, instructions)
        self.assertIsInstance(context[-1], ToolMessage)
        self.assertEqual(context[-1].tool_call_id, "search-1")
        self.assertEqual(context[-2].tool_calls[0]["args"], {"query": "grep"})

    async def test_refined_query_is_kept_and_identical_query_not_duplicated(self):
        query = "如何查看服务状态？"
        for tool_query, expected in (
            (query, query),
            ("systemctl status", query + "\n检索重点：systemctl status"),
        ):
            retrieve = AsyncMock(return_value={"text": "证据", "sources": []})
            await answer(query, "agent", InspectingModel(tool_query), retriever=retrieve)
            retrieve.assert_awaited_once_with(expected)

    async def test_query_limit_keeps_original_question(self):
        query = "问" * 4096
        retrieve = AsyncMock(return_value={"text": "证据不足", "sources": []})
        await answer(query, "agent", InspectingModel("grep"), retriever=retrieve)
        retrieve.assert_awaited_once_with(query)

    async def test_empty_tool_query_remains_a_failure(self):
        retrieve = AsyncMock()
        result = await answer("原问题", "agent", InspectingModel(" "), retriever=retrieve)
        retrieve.assert_not_awaited()
        self.assertEqual(result["actions"][0]["status"], "failed")

    async def test_rag_constrained_and_chat_unaffected(self):
        contexts = []

        class Model:
            async def ainvoke(self, messages, allowed):
                contexts.append(list(messages))
                return AIMessage(content="结束")

        retrieve = AsyncMock(return_value={"text": "证据不足", "sources": []})
        await answer("原问题", "rag", Model(), retriever=retrieve)
        self.assertTrue(any(isinstance(m, SystemMessage) for m in contexts[-1]))
        retrieve.assert_awaited_once_with("原问题")
        await answer("原问题", "chat", Model(), retriever=retrieve)
        instructions = [m.content for m in contexts[-1] if isinstance(m, SystemMessage)]
        self.assertNotIn(RETRIEVAL_INSTRUCTION, instructions)
        self.assertTrue(any("当前为CHAT" in str(text) for text in instructions))
        self.assertEqual(retrieve.await_count, 1)


if __name__ == "__main__":
    unittest.main()
