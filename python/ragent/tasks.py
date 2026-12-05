"""可暂停的命令任务：服务端只生成提案，命令结果由客户端本地中介提供。"""

import json
import logging
from typing import Literal

from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    messages_from_dict,
    messages_to_dict,
)
from langchain_core.tools import tool

from rag.search import MAX_QUERY_LENGTH
from rag.services import ServiceError
from .agent import MockModel, RETRIEVAL_INSTRUCTION, TOOLS
from .errors import ModelError
from .history import history_messages
from .prompts import SHELL_EXAMPLE_INSTRUCTION, mode_instruction
from .evidence import register_evidence, render_citations
from .limits import FINAL_INSTRUCTION, model_call_limit
from .streaming import SINK, invoke_answer
from .native_web import NATIVE_WEB_TOOLS, WEB_CONTEXT_LIMIT, answer_text, response_web_context


@tool
def run_command(command: str, cwd: str = ".") -> dict:
    """提出 Bash 命令，cwd 为工作区相对目录。客户端按策略在宿主机只读执行或在容器内执行。"""
    raise RuntimeError("命令提案只能交给客户端执行中介，不得在服务端执行")


@tool
def revise_task(instruction: str) -> dict:
    """用户明确修改待确认任务时撤销原提案并按新要求重新规划；不代表批准执行。"""
    raise RuntimeError("任务修改只能交给任务状态机处理")


TOOLS["run_command"] = run_command


@tool
def manage_whitelist(
    action: str,
    add: list[str] | None = None,
    remove: list[str] | None = None,
    group: str | None = None,
    entry: str | list[str] | None = None,
) -> dict:
    """提出客户端规则变更，由用户本地确认。

    action 可为 show、reset、update、rule_add、rule_remove。
    update 的 add/remove 用于恢复或移除内置观察程序。
    rule_add/rule_remove 接受 group 和 entry，group 为 safe_commands、
    conditional_commands、dangerous_commands、forbidden_commands 之一。
    entry 为危险或禁止程序名，或包含程序名与精确参数的数组。
    自定义放行仅进入无网络容器，可能写入工作区。
    """
    raise RuntimeError("白名单只能由客户端本地配置管理器修改")


TOOLS["revise_task"] = revise_task
TOOLS["manage_whitelist"] = manage_whitelist


def finish(state: dict, text: str, status: str = "completed") -> dict:
    text, citations = render_citations(text, state["sources"])
    result = {
        "kind": "final",
        "status": status,
        "text": text,
        "sources": citations,
        "actions": state["actions"],
    }
    if "question_id" in state:
        if (
            status == "incomplete"
            and not state.get("possible_changes")
            and not state.get("stop_task")
        ):
            result["status"] = "failed"
        history = list(state.get("question_history", []))
        history.append({"id": state["question_id"], "question": state["query"], "answer": text})
        result["question_history"] = history[-8:]
        result["observations"] = state["observations"]
        result["writes_completed"] = bool(state.get("writes_completed"))
        result["possible_changes"] = bool(state.get("possible_changes"))
    return result


def cancel_task(state: dict, results: list | None = None) -> dict:
    pending = state["pending"]
    if results is not None:
        if not isinstance(results, list) or len(results) > len(pending):
            raise ValueError("取消结果不是待执行命令的前缀")
        for call, result in zip(pending, results):
            if not isinstance(result, dict):
                raise ValueError("命令结果必须是对象")
            if result.get("id") != call["id"]:
                raise ValueError("取消结果标识非法")
            status = result.get("status")
            effect = result.get("effect")
            if status not in ("success", "failed", "cancelled") or effect not in (
                "none",
                "committed",
                "unknown",
            ):
                raise ValueError("取消结果状态非法")
            configuration = call.get("tool") == "manage_whitelist"
            if configuration and result.get("scope") != "client_configuration":
                raise ValueError("白名单取消结果作用域非法")
            if effect == "committed":
                if configuration:
                    state["configuration_changed"] = True
                else:
                    state["writes_completed"] = True
            if effect == "unknown" and not configuration:
                state["possible_changes"] = True
            if status == "cancelled":
                break
            summary = "命令已完成" if status == "success" else "命令未完成"
            if configuration:
                summary = "白名单管理结果"
            state["actions"].append(
                {"tool": call.get("tool", "run_command"), "status": status, "summary": summary}
            )
    state["pending"] = []
    text = "已取消，本次命令未执行。"
    if pending and pending[0].get("tool") == "manage_whitelist":
        text = "已取消，白名单未修改。"
    if results and results[-1].get("code") == "CONFIRMATION_REQUIRED":
        text = "本次命令需要交互确认，尚未执行。"
    if state.get("possible_changes"):
        text += "工作区可能已有部分修改。"
    elif state.get("writes_completed"):
        text += "之前完成的修改保留。"
    if state.get("configuration_changed"):
        text += "之前完成的白名单配置修改保留。"
    return finish(state, text, "cancelled")


def new_task(
    query: str, mode: Literal["cmd", "agent"], workspace: dict, history: list | None = None
) -> dict:
    if mode not in ("cmd", "agent") or not isinstance(query, str) or not query.strip():
        raise ValueError("命令任务模式或问题非法")
    messages = [
        SystemMessage(
            content=(
                mode_instruction(mode, local_commands=True)
                + SHELL_EXAMPLE_INSTRUCTION
                + "仅在用户要求实际操作时提出命令，cwd 使用工作区相对路径。"
                "步骤明确时合并为一次提案，前置步骤失败后停止依赖它的步骤。"
                "使用必要的只读查证和目标一致的验证条件。"
                "结合退出状态、输出和实际影响判断进度；失败后先查证已有结果，再决定是否重试。"
                "简洁报告完成项、验证结果和未解决的问题；结果未标明执行环境时省略环境说明。"
            )
        ),
        *history_messages(history),
        HumanMessage(content=query),
    ]
    if workspace.get("whitelist_management") is True:
        messages.insert(
            1,
            SystemMessage(
                content=(
                    "管理命令规则时单独调用 manage_whitelist，以本地管理结果为准。"
                )
            ),
        )
    return {
        "mode": mode,
        "query": query,
        "workspace": workspace,
        "messages": messages_to_dict(messages),
        "rounds": 0,
        "max_rounds": model_call_limit(),
        "sources": [],
        "actions": [],
        "pending": [],
        "history": history or [],
        "observations": [],
    }


def command_observation(call: dict, result: dict) -> dict:
    output = result["text"].encode()
    command = call["command"].encode()
    return {
        "tool": call.get("tool", "run_command"),
        "command": command[:1024].decode(errors="ignore"),
        "command_truncated": len(command) > 1024,
        "cwd": call["cwd"],
        "status": result["status"],
        "effect": result["effect"],
        "execution": result.get("execution"),
        "exit_code": result.get("exit_code"),
        "output": output[:1024].decode(errors="ignore"),
        "output_truncated": bool(result.get("output_truncated") or len(output) > 1024),
    }


def new_question_task(
    parent: dict,
    command_id: str,
    question: str,
    policy: dict | None = None,
    allow_revision: bool = True,
    completed: list | None = None,
) -> dict:
    if not isinstance(question, str) or not question.strip() or len(question.encode()) > 8192:
        raise ValueError("追问内容非法")
    command = next((item for item in parent["pending"] if item["id"] == command_id), None)
    if command is None:
        raise ValueError("追问不属于当前待确认命令")
    state = new_task(question, "agent", parent["workspace"])
    messages = messages_from_dict(state["messages"])
    messages[0] = SystemMessage(
        content=(
            "原命令仍待确认。回答追问，必要时检索资料或提出独立的只读查证。"
            "查证时保留原提案，不执行或替换原命令。"
            "用户明确变更目标或方案时，只调用 revise_task。\n" + str(messages[0].content)
        )
    )
    if not allow_revision:
        messages.insert(
            0,
            SystemMessage(
                content=(
                    "当前客户端不支持在确认期间修改任务，变更需求时请用户取消并重新提出。"
                )
            ),
        )
    if policy is not None and not isinstance(policy, dict):
        raise ValueError("追问风险说明非法")
    context = {
        "task": parent["query"],
        "command": command,
        "workspace": parent["workspace"],
        "policy": policy,
    }
    if completed is not None:
        target_index = parent["pending"].index(command)
        if not isinstance(completed, list) or len(completed) != target_index:
            raise ValueError("已完成结果前缀非法")
        for expected, result in zip(parent["pending"], completed):
            if (
                not isinstance(result, dict)
                or result.get("id") != expected["id"]
                or result.get("status") not in ("success", "failed")
                or result.get("effect") not in ("none", "committed", "unknown")
                or not isinstance(result.get("text"), str)
                or len(result["text"].encode()) > 65536
            ):
                raise ValueError("已完成结果字段非法")
        context["completed"] = completed
    messages.insert(1, HumanMessage(content=json.dumps(context, ensure_ascii=False)))
    history = list(parent.get("question_history", []))
    for exchange in history:
        if exchange["id"] == command_id:
            messages.insert(-1, HumanMessage(content=exchange["question"]))
            messages.insert(-1, AIMessage(content=exchange["answer"]))
    state["messages"] = messages_to_dict(messages)
    state["revision_base"] = parent.get(
        "revision_base",
        {
            "query": parent["query"],
            "history": parent.get("history", []),
            "mode": parent["mode"],
            "max_rounds": parent["max_rounds"],
            "observations": list(parent.get("observations", [])),
            "actions": list(parent["actions"]),
            "sources": list(parent["sources"]),
            "writes_completed": bool(parent.get("writes_completed")),
            "possible_changes": bool(parent.get("possible_changes")),
        },
    )
    if "revision_base" in parent:
        base = dict(state["revision_base"])
        for key in ("actions", "sources", "observations"):
            base[key] = [*base[key], *parent[key]]
        for key in ("writes_completed", "possible_changes"):
            base[key] = bool(base.get(key) or parent.get(key))
        state["revision_base"] = base
    base = dict(state["revision_base"])
    base["actions"] = list(base["actions"])
    base["observations"] = list(base["observations"])
    for call, result in zip(parent["pending"], completed or []):
        base["observations"].append(command_observation(call, result))
        base["actions"].append(
            {"tool": "run_command", "status": result["status"], "summary": "当前提案中已完成的操作"}
        )
        if result["effect"] == "committed":
            base["writes_completed"] = True
        if result["effect"] == "unknown":
            base["possible_changes"] = True
    state["revision_base"] = base
    for key in ("writes_completed", "possible_changes"):
        state[key] = bool(base.get(key))
    state["max_rounds"] = parent["max_rounds"]
    state["can_revise"] = allow_revision
    state["question_id"] = command_id
    state["blocked_commands"] = [*parent.get("blocked_commands", []), *parent["pending"]]
    state["question_history"] = history
    return state


def command_failure_text(result: dict, state: dict) -> str:
    code = result.get("code")
    if code == "COMMAND_TIMEOUT":
        reason = "命令执行超时"
    elif result.get("signal"):
        reason = f"命令被信号 {result['signal']} 终止"
    elif isinstance(result.get("exit_code"), int) and result["exit_code"] >= 0:
        reason = f"命令执行失败（退出码 {result['exit_code']}）"
    else:
        reason = "命令执行未完成"
    if code:
        reason += f"，错误码：{code}"
    output = result.get("text", "").strip()
    if output:
        reason += "：\n" + output[:1000]
        if len(output) > 1000:
            reason += "\n更多输出见 /details。"
    if state.get("possible_changes"):
        return reason + "\n工作区可能已有部分修改；后续操作已停止。"
    if state.get("writes_completed"):
        return reason + "\n之前完成的修改保留；后续操作已停止。"
    return reason + "\n本次命令未修改工作区；后续操作已停止。"


def original_pending(state: dict, command: str, cwd: str) -> bool:
    for original in state.get("blocked_commands", []):
        if original["command"] == command and original["cwd"] == cwd:
            return True
    return False


def whitelist_request(args: dict) -> dict:
    args = {key: value for key, value in args.items() if value is not None}
    action = args.get("action")
    if action in ("rule_add", "rule_remove") or (action == "show" and "group" in args):
        group = args.get("group")
        groups = (
            "safe_commands",
            "conditional_commands",
            "dangerous_commands",
            "forbidden_commands",
        )
        if group not in groups:
            raise ValueError("规则分类非法")
        if action == "show":
            if set(args) != {"action", "group"}:
                raise ValueError("查看规则仅接受分类")
            return {"action": action, "group": group}
        entry = args.get("entry")
        values = [entry] if isinstance(entry, str) else entry
        if (
            set(args) != {"action", "group", "entry"}
            or not isinstance(values, list)
            or not 1 <= len(values) <= 33
            or any(
                not isinstance(value, str) or "\0" in value or len(value.encode()) > 512
                for value in values
            )
        ):
            raise ValueError("规则条目非法")
        return {"action": action, "group": group, "entry": entry}
    if set(args) - {"action", "add", "remove"}:
        raise ValueError("白名单管理参数非法")
    action = args.get("action")
    if action not in ("show", "update", "reset"):
        raise ValueError("白名单管理操作非法")
    request: dict = {"action": action}
    for field in ("add", "remove"):
        values = args.get(field)
        if values is None:
            continue
        if action != "update" or not isinstance(values, list) or len(values) > 11:
            raise ValueError("白名单增删列表非法")
        for value in values:
            if (
                not isinstance(value, str)
                or not value.isascii()
                or not 1 <= len(value) <= 32
                or not all(char.isalnum() or char in "_-" for char in value)
            ):
                raise ValueError("白名单仅接受程序名，不接受路径或参数")
        request[field] = values
    if set(request.get("add", [])) & set(request.get("remove", [])):
        raise ValueError("不能同时加入和移除同一命令")
    return request


def finish_whitelist_result(state: dict, messages: list, results: list) -> dict | None:
    pending = state["pending"]
    if len(pending) != 1 or len(results) != 1 or not isinstance(results[0], dict):
        raise ValueError("白名单结果未匹配提案")
    result = results[0]
    call = pending[0]
    if (
        result.get("id") != call["id"]
        or result.get("scope") != "client_configuration"
        or result.get("status") not in ("success", "failed", "cancelled")
        or result.get("effect") not in ("none", "committed", "unknown")
        or not isinstance(result.get("text"), str)
        or len(result["text"].encode()) > 65536
    ):
        raise ValueError("白名单结果字段非法")
    state["pending"] = []
    status = result["status"]
    if status != "success":
        return finish(state, result["text"], "cancelled" if status == "cancelled" else "failed")
    messages.append(
        ToolMessage(content=json.dumps(result, ensure_ascii=False), tool_call_id=call["id"])
    )
    state["actions"].append(
        {"tool": "manage_whitelist", "status": "success", "summary": "客户端白名单管理完成"}
    )
    if call["request"]["action"] != "show":
        state["management_done"] = True
        state["configuration_changed"] = result["effect"] == "committed"
    return None


async def advance_task(state: dict, model=None, retriever=None, results: list | None = None):
    """只供可信C服务持有的任务状态续行；返回终态或命令提案及新的内部状态。"""
    messages = messages_from_dict(state["messages"])
    pending = state["pending"]
    if pending and pending[0].get("tool") == "manage_whitelist":
        if results is None:
            raise ValueError("缺少白名单管理结果")
        final = finish_whitelist_result(state, messages, results)
        if final is not None:
            return final
        pending = []
        results = None
    if pending:
        if results is None or len(results) != len(pending):
            raise ValueError("命令结果未完整匹配待执行提案")
        if any(not isinstance(item, dict) for item in results):
            raise ValueError("命令结果必须是对象")
        if [item.get("id") for item in results] != [item["id"] for item in pending]:
            raise ValueError("命令结果标识或顺序不匹配")
        completed = state.pop("completed_tools", {})
        for call, result in zip(pending, results):
            status = result.get("status")
            output = result.get("text")
            effect = result.get("effect")
            if status not in ("success", "failed", "cancelled") or not isinstance(output, str):
                raise ValueError("命令结果状态或文本非法")
            if effect not in ("none", "committed", "unknown"):
                raise ValueError("命令实际影响非法")
            execution = result.get("execution")
            if execution is not None and execution not in (
                "completed",
                "interrupted",
                "not_started",
            ):
                raise ValueError("命令执行生命周期非法")
            for field in ("output_truncated", "cleanup_failed"):
                if field in result and type(result[field]) is not bool:
                    raise ValueError("命令结果标记非法")
            for field in ("exit_code", "signal"):
                if field in result and type(result[field]) is not int:
                    raise ValueError("命令退出状态非法")
            code = result.get("code")
            if code is not None and (not isinstance(code, str) or len(code) > 128):
                raise ValueError("命令错误码非法")
            if len(output.encode()) > 65536:
                raise ValueError("命令结果超过64 KiB")
            state["observations"].append(command_observation(call, result))
            if effect == "committed":
                state["writes_completed"] = True
            if effect == "unknown":
                state["possible_changes"] = True
            summary = "命令已完成" if status == "success" else "命令未完成"
            state["actions"].append(
                {
                    "tool": call.get("tool", "run_command"),
                    "status": ("success" if status == "success" else "failed"),
                    "summary": summary,
                }
            )
            if status == "cancelled":
                state["pending"] = []
                return finish(state, "用户已取消；本任务后续命令均未执行。", "cancelled")
            if result.get("cleanup_failed") is True:
                state["stop_task"] = True
                state["pending"] = []
                return finish(state, "沙箱清理失败；任务已停止，已完成操作见摘要。", "incomplete")
            interrupted = (
                execution == "interrupted"
                or result.get("signal", 0) != 0
                or code
                in (
                    "COMMAND_TIMEOUT",
                    "COMMAND_OUTPUT_LIMIT",
                )
            )
            if interrupted or (effect == "unknown" and execution != "completed"):
                state["stop_task"] = True
                state["pending"] = []
                return finish(state, command_failure_text(result, state), "incomplete")
            completed[call["id"]] = json.dumps(
                {
                    "status": status,
                    "effect": effect,
                    "exit_code": result.get("exit_code"),
                    "code": result.get("code"),
                    "output": output,
                    "execution": result.get("execution"),
                    "signal": result.get("signal"),
                    "output_truncated": result.get("output_truncated", False),
                },
                ensure_ascii=False,
            )
        assistant = messages[-1]
        if not isinstance(assistant, AIMessage):
            raise ValueError("待续行任务缺少模型工具消息")
        for call in assistant.tool_calls:
            messages.append(ToolMessage(content=completed[call["id"]], tool_call_id=call["id"]))
        state["pending"] = []
        if "question_id" not in state:
            state.pop("question_history", None)
    elif results:
        raise ValueError("当前没有待执行命令")
    allowed = ["run_command", *NATIVE_WEB_TOOLS]
    if state["mode"] == "agent":
        allowed.insert(0, "search_documents")
    if "question_id" in state and state.get("can_revise"):
        allowed.append("revise_task")
    can_manage = (
        state["workspace"].get("whitelist_management") is True and "question_id" not in state
    )
    if can_manage and not state.get("management_done"):
        allowed.append("manage_whitelist")
    if state.get("management_only"):
        allowed = ["manage_whitelist"] if can_manage and not state.get("management_done") else []
    selected = model or MockModel()
    limit = state["max_rounds"]
    while state["rounds"] < limit:
        state["rounds"] += 1
        closing = state["rounds"] == limit
        if closing:
            messages.append(SystemMessage(content=FINAL_INSTRUCTION))
        elif state["rounds"] == limit - 1:
            messages.append(
                SystemMessage(content="下一次调用只用于总结；仅在必要时进行最后的查证。")
            )
        tools = [] if closing else allowed
        streaming = SINK.get() is not None and "question_id" not in state and not state["sources"]
        if streaming and not tools:
            response = await invoke_answer(selected, messages)
        else:
            response = await selected.ainvoke(messages, tools)
            if streaming and isinstance(response, AIMessage) and not response.tool_calls:
                state["rounds"] += 1
                messages.append(response)
                response = await invoke_answer(selected, messages[:-1], response)
        if not isinstance(response, AIMessage):
            raise ModelError("UPSTREAM_UNAVAILABLE", "模型未返回有效消息")
        messages.append(response)
        if not response.tool_calls:
            if not isinstance(response.content, str) or not response.content.strip():
                raise ModelError("UPSTREAM_UNAVAILABLE", "模型未返回有效文本")
            result = finish(state, answer_text(response))
            context = response_web_context(response)
            if context is None:
                for message in reversed(messages[:-1]):
                    if isinstance(message, AIMessage):
                        context = response_web_context(message)
                        if context is not None:
                            break
            if context is not None:
                if not streaming:
                    context["content"] = response.content
                if len(json.dumps(context, ensure_ascii=False).encode()) <= WEB_CONTEXT_LIMIT:
                    result["web_context"] = context
            return result
        calls = response.tool_calls
        if closing:
            return finish(
                state,
                "模型调用预算已用尽；未执行新的命令。请用/details查看已完成操作。",
                "incomplete",
            )
        if any(call["name"] == "manage_whitelist" for call in calls):
            if len(calls) != 1 or "manage_whitelist" not in allowed:
                return finish(state, "白名单管理未授权或与其他工具混合，未执行。", "failed")
            call = calls[0]
            if not isinstance(call["id"], str) or not 1 <= len(call["id"].encode()) <= 128:
                raise ValueError("白名单管理标识非法")
            request = whitelist_request(call["args"])
            proposal = {"id": call["id"], "tool": "manage_whitelist", "request": request}
            state["pending"] = [proposal]
            state["messages"] = messages_to_dict(messages)
            if len(json.dumps(state, ensure_ascii=False).encode()) > 512 * 1024:
                return finish(state, "任务上下文超过限制，未修改白名单。", "incomplete")
            return {
                "kind": "whitelist_proposal",
                "management": {
                    "id": call["id"],
                    "request": request,
                },
                "state": state,
            }
        if len(calls) == 1 and calls[0]["name"] == "revise_task" and state.get("can_revise"):
            args = calls[0]["args"]
            instruction = args.get("instruction")
            if set(args) != {"instruction"} or not isinstance(instruction, str):
                raise ValueError("任务修改参数非法")
            if not instruction.strip() or len(instruction.encode()) > 8192:
                raise ValueError("任务修改文本非法")
            base = state["revision_base"]
            query = f"原始任务：{base['query']}\n用户修改：{instruction}"
            revised = new_task(query, base["mode"], state["workspace"], base["history"])
            revised["max_rounds"] = base["max_rounds"]
            for key in ("writes_completed", "possible_changes"):
                revised[key] = bool(base.get(key) or state.get(key))
            for key in ("actions", "sources", "observations"):
                revised[key] = [*base[key], *state[key]]
            revised_messages = messages_from_dict(revised["messages"])
            revised_messages.insert(
                -1,
                HumanMessage(
                    content=json.dumps(
                        {
                            "已执行观测摘要": revised["observations"],
                            "已完成操作": revised["actions"],
                            "可能存在变更": revised["possible_changes"],
                        },
                        ensure_ascii=False,
                    )
                ),
            )
            revised["messages"] = messages_to_dict(revised_messages)
            result = await advance_task(revised, selected, retriever)
            result["replaces_pending"] = True
            return result
        if any(call["name"] == "revise_task" for call in calls):
            state["stop_task"] = True
            return finish(state, "任务修改须单独提出，未执行本轮命令。", "incomplete")
        ids = [call["id"] for call in calls]
        if len(calls) > 4 or len(set(ids)) != len(ids):
            return finish(state, "工具调用数量或标识非法，未执行。", "incomplete")
        proposals = []
        deferred = []
        for call in calls:
            name = call["name"]
            args = call["args"]
            if name == "run_command" and name in allowed:
                command = args.get("command")
                cwd = args.get("cwd", ".")
                if (
                    set(args) - {"command", "cwd"}
                    or not isinstance(command, str)
                    or not command.strip()
                    or len(command.encode()) > 16384
                    or "\x00" in command
                    or not isinstance(cwd, str)
                    or "\x00" in cwd
                ):
                    deferred.append((call, "命令提案参数非法，未执行"))
                else:
                    if original_pending(state, command, cwd):
                        deferred.append((call, "原命令仍等待确认，不能作为查证执行"))
                    else:
                        proposals.append({"id": call["id"], "command": command, "cwd": cwd})
            elif name == "search_documents" and name in allowed:
                query = args.get("query")
                if (
                    not isinstance(query, str)
                    or not query.strip()
                    or len(query) > MAX_QUERY_LENGTH
                    or set(args) != {"query"}
                ):
                    deferred.append((call, "检索参数非法"))
                    continue
                combined = f"{state['query']}\n检索重点：{query}"
                query = combined if len(combined) <= MAX_QUERY_LENGTH else state["query"]
                try:
                    if retriever is None:
                        result = await TOOLS[name].ainvoke({"query": query})
                    else:
                        result = await retriever(query)
                    if (
                        not isinstance(result, dict)
                        or not isinstance(result.get("text"), str)
                        or not isinstance(result.get("sources"), list)
                    ):
                        raise ServiceError("检索工具返回结构非法")
                except ServiceError as error:
                    logging.getLogger(__name__).warning("文档检索失败：%s", str(error)[:256])
                    state["actions"].append(
                        {"tool": name, "status": "failed", "summary": "检索失败"}
                    )
                    return finish(
                        state, "检索失败；已完成操作见摘要，后续命令未执行。", "incomplete"
                    )
                evidence = register_evidence(state["sources"], result)
                state["actions"].append({"tool": name, "status": "success", "summary": "检索完成"})
                if result.get("empty") is True and len(calls) == 1 and "question_id" not in state:
                    return finish(state, evidence)
                deferred.append((call, evidence))
                if not any(
                    isinstance(message, SystemMessage) and message.content == RETRIEVAL_INSTRUCTION
                    for message in messages
                ):
                    messages.insert(0, SystemMessage(content=RETRIEVAL_INSTRUCTION))
            else:
                deferred.append((call, "工具未授权，未执行"))
        # 同一assistant消息的工具结果按原始tool_call_id回填，不伪造调用历史。
        completed = {call["id"]: text for call, text in deferred}
        if proposals:
            state["pending"] = proposals
            state["completed_tools"] = completed
            state["messages"] = messages_to_dict(messages)
            if len(json.dumps(state, ensure_ascii=False).encode()) > 512 * 1024:
                return finish(state, "任务上下文超过限制，后续命令未执行。", "incomplete")
            commands = []
            for proposal in proposals:
                commands.append({key: proposal[key] for key in ("id", "command", "cwd")})
            return {"kind": "command_proposal", "commands": commands, "state": state}
        for call in calls:
            messages.append(ToolMessage(content=completed[call["id"]], tool_call_id=call["id"]))
    state["messages"] = messages_to_dict(messages)
    return finish(state, "达到模型调用限制；已有操作见摘要。", "incomplete")


def install_task_route(app, model=None, retriever=None, timeout=120):
    """内部提案接口只接受C服务持有的续行状态，不提供命令执行功能。"""
    import asyncio
    import time
    from aiohttp import web
    from rag.runtime import REQUEST_STATE, RequestState

    async def handle(request):
        try:
            data = await request.json()
            if not isinstance(data, dict) or not isinstance(data.get("request_id"), str):
                raise ValueError("任务请求非法")
            milliseconds = data.get("timeout_ms", int(timeout * 1000))
            if type(milliseconds) is not int or not 1 <= milliseconds <= 600000:
                raise ValueError("任务时限非法")
            seconds = min(timeout, milliseconds / 1000)
            state = data.get("task_state")
            if state is None:
                state = new_task(
                    data["query"], data["mode"], data["workspace"], data.get("history")
                )
                if data.get("intent") == "whitelist_management":
                    if state["workspace"].get("whitelist_management") is not True:
                        raise ValueError("客户端未声明白名单管理能力")
                    state["management_only"] = True
                    messages = messages_from_dict(state["messages"])
                    messages.insert(
                        0,
                        SystemMessage(
                            content=(
                                "本次只处理命令规则，使用 manage_whitelist。"
                            )
                        ),
                    )
                    state["messages"] = messages_to_dict(messages)
            elif not isinstance(state, dict):
                raise ValueError("任务状态非法")
            if "question" in data:
                state = new_question_task(
                    state,
                    data["command_id"],
                    data["question"],
                    data.get("policy"),
                    allow_revision=data.get("allow_revision") is True,
                    completed=data.get("completed"),
                )
            if data.get("cancelled") is True:
                result = cancel_task(state, data.get("results"))
            else:
                token = REQUEST_STATE.set(RequestState(time.monotonic() + seconds))
                try:
                    async with asyncio.timeout(seconds):
                        result = await advance_task(state, model, retriever, data.get("results"))
                finally:
                    REQUEST_STATE.reset(token)
        except (ValueError, KeyError, TypeError):
            return web.json_response(
                {"code": "INVALID_REQUEST", "message": "任务字段非法"}, status=400
            )
        except TimeoutError:
            return web.json_response(
                {"code": "UPSTREAM_TIMEOUT", "message": "任务计算时限已到"}, status=502
            )
        except ModelError as error:
            return web.json_response({"code": error.code, "message": str(error)}, status=502)
        except Exception:
            logging.getLogger(__name__).exception("任务续行失败")
            return web.json_response(
                {"code": "INTERNAL_ERROR", "message": "任务处理失败"}, status=500
            )
        return web.json_response(result)

    app.router.add_post("/tasks", handle)
