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
    async def test_rag_returns_document_evidence_for_original_query(self):
        for query in (
            "root 用户的 UID 是多少？",
            "pipefail 是项目中的哪个配置项？",
            "查看本机的负载和进程数",
            "织物 Amber 的洗涤温度是多少？",
        ):
            with self.subTest(query=query):
                source = {"source": "手册", "chunk_id": "s1", "text": query, "score": 0.9}
                retrieve = AsyncMock(return_value={"text": query, "sources": [source]})
                model = AsyncMock()
                model.ainvoke.return_value = AIMessage(content="见手册[证据1]")
                result = await answer(query, "rag", model, retriever=retrieve)
                retrieve.assert_awaited_once_with(query)
                self.assertEqual(result["sources"], [source])
                self.assertEqual(result["text"], "见手册[1]")
                self.assertEqual(model.ainvoke.await_args.args[1], [])

    async def test_rag_retries_only_related_misses_once(self):
        previous = "介绍织物 Amber"
        history = [
            {"role": "user", "content": previous},
            {"role": "assistant", "content": "上一轮回答。"},
        ]
        miss = {"text": "未命中", "sources": [], "no_match": True}
        for query, related in (
            ("它的洗涤温度呢？", True),
            ("这个系列如何养护？", True),
            ("Amber / care 标签是什么意思？", True),
            ("网络配置如何恢复？", False),
            (previous, False),
            ("Amber" + "问" * 4091, False),
        ):
            with self.subTest(query=query[:30]):
                retrieve = AsyncMock(return_value=miss)
                model = AsyncMock()
                result = await answer(query, "rag", model, retriever=retrieve, history=history)
                expected = [call(query)]
                if related:
                    expected.append(call(f"{query}\n上一问的主题：{previous}"))
                self.assertEqual(retrieve.await_args_list, expected)
                self.assertEqual(result["sources"], [])
                model.ainvoke.assert_not_awaited()

    async def test_rag_uses_evidence_from_contextual_retry(self):
        query = "它的保养周期呢？"
        history = [
            {"role": "user", "content": "介绍织机 Amber"},
            {"role": "assistant", "content": "收到。"},
        ]
        source = {"source": "维修手册", "chunk_id": "p4", "text": "每周检查", "score": 1.0}
        hit = {"text": "每周检查", "sources": [source]}
        miss = {"text": "未命中", "sources": [], "no_match": True}
        for responses in ([hit], [miss, hit]):
            retrieve = AsyncMock(side_effect=responses)
            model = AsyncMock()
            model.ainvoke.return_value = AIMessage(content="每周检查[证据1]")
            result = await answer(query, "rag", model, retriever=retrieve, history=history)
            self.assertEqual(retrieve.await_count, len(responses))
            self.assertEqual(result["text"], "每周检查[1]")
            self.assertEqual(result["sources"], [source])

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
