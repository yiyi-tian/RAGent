"""每请求独立编排，可接收会话摘要；客户端命令提案由tasks模块处理。"""

import asyncio
import logging
import re
import time
from typing import TYPE_CHECKING, Literal

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import BaseTool, tool
from pydantic import BaseModel
from rag.search import MAX_QUERY_LENGTH
from rag.runtime import REQUEST_STATE, RequestExpired, RequestState
from .errors import ModelError
from .history import history_messages
from .prompts import SHELL_EXAMPLE_INSTRUCTION, mode_instruction
from .streaming import SINK, invoke_answer
from .native_web import NATIVE_WEB_TOOLS, answer_text, response_web_context
from .evidence import register_evidence, render_citations
from .limits import FINAL_INSTRUCTION, model_call_limit

if TYPE_CHECKING:
    from .model import Model

LOGGER = logging.getLogger(__name__)
RETRIEVAL_INSTRUCTION = (
    "知识库结论只依据检索资料，可用资料支持的语法组合示例。"
    "保留证据适用的范围和条件，资料中的例子或概括不可扩展为普遍结论。"
    "在关键结论后标注实际支持它的原样编号（如[证据1]），资料不足时说明缺少什么。"
    "用户同时要求实际操作时，分别给出文档结论和本次命令结果。"
    + SHELL_EXAMPLE_INSTRUCTION
)
RAG_REFERENCE = re.compile(
    r"^(?:(?:那么|那)[，,\s]*)?"
    r"(?:它|其(?:默认|对应|的)|前者|后者|这个|这些|那个|那些|该(?!怎么|如何))"
)
RAG_TERM = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")


def contextual_retry(query: str, previous: str) -> str | None:
    """仅在首查无匹配后，用指代或共享术语关联上一问。"""
    previous = previous.strip()
    current = query.strip()
    if not previous or previous.casefold() == current.casefold():
        return None
    if not RAG_REFERENCE.match(current):
        current_terms = set(RAG_TERM.findall(current.casefold()))
        if current_terms.isdisjoint(RAG_TERM.findall(previous.casefold())):
            return None
    contextual = f"{query}\n上一问的主题：{previous}"
    if len(contextual) > MAX_QUERY_LENGTH:
        return None
    return contextual


@tool
def search_documents(query: str) -> dict:
    """检索用户导入的 PDF 和 Markdown；query 应保留命令名、目标操作及参数等限定条件。"""
    return {
        "text": "模拟文档：epoll 用于 I/O 事件通知。",
        "sources": [
            {"source": "mock-document", "chunk_id": "mock-1", "text": "模拟证据", "score": 1.0}
        ],
    }


@tool
def diagnose(target: str) -> dict:
    """模拟诊断供工具循环测试及受控性能测量使用，不读取真实宿主机。"""
    if target not in ("memory", "disk", "processes", "load"):
        raise ValueError("target只支持memory、disk、processes或load")
    return {"text": f"模拟诊断（{target}）：未读取宿主机。"}


TOOLS: dict[str, BaseTool] = {}
for definition in (search_documents, diagnose):
    TOOLS[definition.name] = definition


class RetrievalError(Exception):
    """必需检索失败。"""


class MockModel:
    async def ainvoke(self, messages, allowed):
        tool_results = []
        for message in messages:
            if isinstance(message, ToolMessage):
                tool_results.append(message.content)
        if tool_results:
            return AIMessage(content="模拟回答：" + "；".join(tool_results))

        query = ""
        for message in reversed(messages):
            if isinstance(message, HumanMessage):
                query = message.content
                break
        calls = []
        for index, name in enumerate(allowed):
            args: dict[str, object]
            if name == "search_documents":
                args = {"query": query}
            elif name == "run_command":
                args = {"command": "pwd", "cwd": "."}
            elif name == "diagnose":
                args = {"target": "memory"}
            else:
                continue
            call = {
                "name": name,
                "args": args,
                "id": str(index),
                "type": "tool_call",
            }
            calls.append(call)

        content = ""
        if not calls:
            questions = []
            for message in messages:
                if isinstance(message, HumanMessage):
                    questions.append(message.content)
            content = "模拟回答：" + "；".join(questions)
        return AIMessage(content=content, tool_calls=calls)


async def answer(
    query: str,
    mode: str,
    model: "Model | None" = None,
    timeout: float = 10,
    rounds: int | None = None,
    retriever=None,
    history: list | None = None,
) -> dict:
    """执行独立请求，返回 text、sources 和 actions；输入非法时抛出 ValueError。"""
    if (
        mode not in ("chat", "rag", "cmd", "agent")
        or not isinstance(query, str)
        or not query.strip()
    ):
        raise ValueError("模式或 query 非法")
    rounds = model_call_limit() if rounds is None else rounds
    if type(rounds) is not int or not 1 <= rounds <= 16:
        raise ValueError("模型调用上限须为1至16")
    allowed = {
        "chat": list(NATIVE_WEB_TOOLS),
        "rag": [],
        "cmd": ["diagnose"],
        "agent": ["search_documents", "diagnose"],
    }[mode]
    messages: list[BaseMessage] = [
        SystemMessage(content=mode_instruction(mode)),
        *history_messages(history, restore_web=mode != "rag"),
    ]
    messages.append(HumanMessage(content=query))
    sources = []
    actions = []
    selected_model = model or MockModel()
    evidence_instruction_added = False

    retrieval_empty = False
    retrieval_miss = False

    async def execute(name, args):
        nonlocal retrieval_empty, retrieval_miss
        try:
            tool = TOOLS[name]
            if not isinstance(args, dict) or set(args) - set(tool.args):
                raise ValueError("工具参数非法")
            schema = tool.get_input_schema()
            if not issubclass(schema, BaseModel):
                raise ValueError("工具参数模型不兼容")
            args = schema.model_validate(args, strict=True).model_dump()
            if name == "search_documents" and retriever is not None:
                retrieval_query = args["query"]
                if not retrieval_query.strip() or len(retrieval_query) > MAX_QUERY_LENGTH:
                    raise ValueError("检索问题为空或超过长度限制")
                if mode == "agent" and retrieval_query.strip() != query.strip():
                    # 模型可补充检索重点，但不能丢掉用户原问题中的操作和限定条件。
                    combined_query = f"{query}\n检索重点：{retrieval_query}"
                    retrieval_query = query
                    if len(combined_query) <= MAX_QUERY_LENGTH:
                        retrieval_query = combined_query
                result = await retriever(retrieval_query)
                if mode == "rag":
                    retrieval_empty = result.get("empty") is True
                    retrieval_miss = result.get("no_match") is True
            else:
                result = await tool.ainvoke(args)
            text = (
                register_evidence(sources, result)
                if name == "search_documents"
                else result["text"]
            )
            actions.append(
                {
                    "tool": name,
                    "status": "success",
                    "summary": result.get("summary", result["text"]),
                }
            )
            return text
        except RequestExpired as error:
            raise ModelError("UPSTREAM_TIMEOUT", "请求总时限已到") from error
        except ValueError:
            # 参数模型异常可能携带原始正文，边界拒绝不将其写入日志。
            LOGGER.warning("工具参数非法 tool=%s", name)
            actions.append({"tool": name, "status": "failed", "summary": "工具参数非法"})
            return "工具参数非法"
        except Exception:
            # 工具任务独立失败；保留堆栈便于定位，不向客户端暴露内部异常。
            LOGGER.exception("工具调用失败: %s", name)
            actions.append({"tool": name, "status": "failed", "summary": "工具调用失败"})
            return "工具调用失败"

    state = RequestState(time.monotonic() + timeout)
    token = REQUEST_STATE.set(state)
    try:
        async with asyncio.timeout(timeout):
            if mode == "rag":
                result = await execute("search_documents", {"query": query})
                if retrieval_miss and not retrieval_empty and history:
                    # history_messages 已验证每轮由用户问题和回答组成。
                    retry = contextual_retry(query, history[-2]["content"])
                    if retry is not None:
                        result = await execute("search_documents", {"query": retry})
                if actions[-1]["status"] == "failed":
                    raise RetrievalError("检索服务不可用")
                if retrieval_empty:
                    return {"text": result, "sources": [], "actions": actions}
                if retrieval_miss:
                    return {
                        "text": "未找到相关资料。可以补充具体对象、完整术语或命令名后再试。",
                        "sources": [],
                        "actions": actions,
                    }
                messages.append(HumanMessage(content="检索结果：" + result))
                messages.append(SystemMessage(content=RETRIEVAL_INSTRUCTION))
                evidence_instruction_added = True
            for index in range(rounds):
                streaming = SINK.get() is not None and not sources
                closing = (mode != "chat" or streaming) and index == rounds - 1
                if closing:
                    messages.append(SystemMessage(content=FINAL_INSTRUCTION))
                tools = [] if closing else allowed
                draft_context = None
                if streaming and not tools:
                    response = await invoke_answer(selected_model, messages)
                else:
                    response = await selected_model.ainvoke(messages, tools)
                    if streaming and not response.tool_calls and index + 1 < rounds:
                        draft_context = response_web_context(response)
                        response = await invoke_answer(selected_model, messages, response)
                messages.append(response)
                if not response.tool_calls:
                    text, citations = render_citations(answer_text(response), sources)
                    result = {
                        "text": text,
                        "sources": citations,
                        "actions": actions,
                    }
                    context = response_web_context(response) or draft_context
                    if context is not None:
                        result["web_context"] = context
                    return result
                if mode in ("chat", "rag"):
                    scope = "CHAT普通对话" if mode == "chat" else "RAG知识库问答"
                    return {
                        "text": f"当前是{scope}模式，不能操作工作区。请用/agent或/cmd发送操作任务。",
                        "sources": [],
                        "actions": actions,
                    }
                if closing or len(response.tool_calls) > 4:
                    break
                ids = [c["id"] for c in response.tool_calls]
                if len(set(ids)) != len(ids):
                    break

                async def invoke(call):
                    if call["name"] not in allowed:
                        actions.append(
                            {"tool": call["name"], "status": "failed", "summary": "工具未授权"}
                        )
                        return "工具未授权"
                    return await execute(call["name"], call["args"])

                results = await asyncio.gather(*(invoke(c) for c in response.tool_calls))
                for call, result in zip(response.tool_calls, results):
                    messages.append(ToolMessage(content=result, tool_call_id=call["id"]))
                searched = any(
                    call["name"] == "search_documents" for call in response.tool_calls
                )
                if searched and "search_documents" in allowed and not evidence_instruction_added:
                    messages.insert(1, SystemMessage(content=RETRIEVAL_INSTRUCTION))
                    evidence_instruction_added = True
    except TimeoutError:
        if not any(action["status"] == "success" for action in actions):
            raise ModelError("UPSTREAM_TIMEOUT", "请求总时限已到")
        return {"text": "请求超时；已有操作见摘要。", "sources": [], "actions": actions}
    finally:
        state.cancelled.set()
        REQUEST_STATE.reset(token)
    return {"text": "达到工具调用限制；已有操作见摘要。", "sources": [], "actions": actions}
