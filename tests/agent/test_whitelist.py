"""白名单内部控制的模式授权、提案和真实结果回填，不调用外部模型。"""

import unittest
from langchain_core.messages import AIMessage, ToolMessage
from ragent.tasks import advance_task, cancel_task, new_task, whitelist_request


class ManagementModel:
    def __init__(self, action=None, mixed=False):
        self.action = action or {"action": "show"}
        self.mixed = mixed
        self.allowed = []
        self.calls = 0

    async def ainvoke(self, messages, allowed):
        self.calls += 1
        self.allowed.append(list(allowed))
        if isinstance(messages[-1], ToolMessage):
            return AIMessage(content="白名单操作已完成。")
        calls = [{"name": "manage_whitelist", "args": self.action, "id": "manage-1"}]
        if self.mixed:
            calls.append({"name": "run_command", "args": {"command": "pwd"}, "id": "cmd-1"})
        return AIMessage(content="", tool_calls=calls)


class WhitelistTaskTests(unittest.IsolatedAsyncioTestCase):
    def state(self, supported=True):
        workspace: dict = {"name": "fixture"}
        if supported:
            workspace["whitelist_management"] = True
        return new_task("移除git的宿主机观察资格", "agent", workspace)

    async def test_capability_is_required(self):
        model = ManagementModel()
        result = await advance_task(self.state(False), model)
        self.assertEqual(result["status"], "failed")
        self.assertNotIn("manage_whitelist", model.allowed[0])
        self.assertEqual(model.calls, 1)

    async def test_management_does_not_mix_with_shell(self):
        result = await advance_task(self.state(), ManagementModel(mixed=True))
        self.assertEqual(result["status"], "failed")
        self.assertNotIn("commands", result)
        self.assertNotIn("management", result)

    async def test_proposal_and_result_scope(self):
        model = ManagementModel({"action": "update", "remove": ["git"]})
        proposal = await advance_task(self.state(), model)
        self.assertEqual(proposal["kind"], "whitelist_proposal")
        self.assertNotIn("commands", proposal)
        state = proposal["state"]
        outcome = {
            "id": "manage-1",
            "scope": "client_configuration",
            "status": "success",
            "effect": "committed",
            "text": "git已移除",
        }
        final = await advance_task(state, model, results=[outcome])
        self.assertEqual(final["status"], "completed")
        self.assertFalse(state.get("writes_completed", False))
        self.assertEqual(final["actions"][0]["tool"], "manage_whitelist")
        self.assertNotIn("manage_whitelist", model.allowed[-1])
        with self.assertRaises(ValueError):
            await advance_task(state, model, results=[outcome])

    async def test_forged_result_scope_rejected(self):
        proposal = await advance_task(self.state(), ManagementModel())
        result = {"id": "manage-1", "status": "success", "effect": "none", "text": "ok"}
        with self.assertRaises(ValueError):
            await advance_task(proposal["state"], ManagementModel(), results=[result])

    async def test_refusal_ends_without_retry(self):
        model = ManagementModel({"action": "reset"})
        proposal = await advance_task(self.state(), model)
        result = cancel_task(
            proposal["state"],
            [
                {
                    "id": "manage-1",
                    "scope": "client_configuration",
                    "status": "cancelled",
                    "effect": "none",
                    "text": "已取消",
                }
            ],
        )
        self.assertEqual(result["status"], "cancelled")
        self.assertIn("白名单未修改", result["text"])
        self.assertEqual(model.calls, 1)

    async def test_failed_management_does_not_retry(self):
        model = ManagementModel()
        proposal = await advance_task(self.state(), model)
        result = await advance_task(
            proposal["state"],
            model,
            results=[
                {
                    "id": "manage-1",
                    "scope": "client_configuration",
                    "status": "failed",
                    "effect": "none",
                    "text": "配置冲突，未覆盖",
                }
            ],
        )
        self.assertEqual(result["status"], "failed")
        self.assertEqual(model.calls, 1)

    async def test_restricted_management_has_no_shell_tools(self):
        state = self.state()
        state["management_only"] = True
        model = ManagementModel()
        await advance_task(state, model)
        self.assertEqual(model.allowed[0], ["manage_whitelist"])

    def test_invalid_management_parameters(self):
        for args in (
            {"action": "update", "add": ["/usr/bin/ls"]},
            {"action": "update", "add": ["ls -a"]},
            {"action": "update", "add": ["ls;pwd"]},
            {"action": "update", "add": ["ls"], "remove": ["ls"]},
            {"action": "reset", "approved": True},
            {"action": "show", "add": ["ls"]},
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                whitelist_request(args)
