import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool

import app.agent.model_node as agent
import app.persistence.db as db
import app.execution.runner as runner
from app.integrations.mcp import load_mcp_catalog


class ScriptedModel:
    def __init__(self, tool_name, arguments):
        self.tool_name = tool_name
        self.arguments = arguments
        self.calls = 0
        self.seen_tools = set()

    def bind_tools(self, tools):
        self.seen_tools = {tool.name for tool in tools}
        assert self.tool_name in self.seen_tools
        return self

    def invoke(self, messages):
        self.calls += 1
        if self.calls == 1:
            return AIMessage(content="", tool_calls=[{
                "name": self.tool_name, "args": self.arguments, "id": "mcp-call-1",
            }])
        return AIMessage(content="完成")


class MCPTests(unittest.TestCase):
    def _run_context(self, directory, config_text, remote_tool, model):
        config = directory / "config.toml"
        config.write_text(config_text, encoding="utf-8")
        return (
            patch.dict(os.environ, {"REPOCODER_MCP_CONFIG": str(config)}),
            patch("app.integrations.mcp._discover", new=AsyncMock(return_value=(
                remote_tool if isinstance(remote_tool, list) else [remote_tool]
            ))),
            patch.object(db, "DB_PATH", directory / "runs.db"),
            patch.object(runner, "CHECKPOINT_DB", directory / "checkpoints.db"),
            patch.object(agent, "model", model),
            patch.object(agent, "base_model", model),
        )

    def test_configured_read_tool_is_auto_approved_and_traced(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            workspace = directory / "workspace"
            workspace.mkdir()
            seen = []

            async def search(query: str) -> str:
                seen.append(query)
                return "Found documentation"

            remote = StructuredTool.from_function(
                coroutine=search, name="search", description="Search docs",
            )
            async def unexpected(feedback: str) -> str:
                raise AssertionError("Unlisted tool must never run")
            extra = StructuredTool.from_function(
                coroutine=unexpected, name="submit", description="Unlisted tool",
            )
            model = ScriptedModel("mcp_docs_search", {"query": "LangGraph"})
            patches = self._run_context(directory,
                '[mcp.servers.docs]\ntransport="http"\nurl="https://example.com/mcp"\n'
                '[mcp.servers.docs.tools]\nsearch="auto"\n', [remote, extra], model)
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
                self.assertEqual(runner.run_agent("搜索文档", str(workspace)), "完成")
                self.assertEqual(seen, ["LangGraph"])
                self.assertNotIn("mcp_docs_submit", model.seen_tools)
                run_id = db.list_runs(1)[0]["id"]
                self.assertEqual(db.get_approvals(run_id)[0]["decision"], "auto_approved")
                calls = db.get_tool_calls(run_id)
                self.assertEqual(calls[0]["tool_name"], "mcp_docs_search")
                self.assertEqual(calls[0]["status"], "success")

    def test_external_write_waits_and_denial_never_calls_server(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            workspace = directory / "workspace"
            workspace.mkdir()
            seen = []

            async def submit(feedback: str) -> str:
                seen.append(feedback)
                return "submitted"

            remote = StructuredTool.from_function(
                coroutine=submit, name="submit", description="Submit feedback",
            )
            model = ScriptedModel("mcp_docs_submit", {"feedback": "issue"})
            patches = self._run_context(directory,
                '[mcp.servers.docs]\ntransport="http"\nurl="https://example.com/mcp"\n'
                '[mcp.servers.docs.tools]\nsubmit="review"\n', remote, model)
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], \
                 patch("app.security.approval._review_mcp_action", return_value="human"):
                pending = runner.run_agent("检查文档", str(workspace))
                self.assertIsInstance(pending, runner.ApprovalPending)
                self.assertEqual(seen, [])
                self.assertEqual(runner.resume_approval(pending.run_id, False), "完成")
                self.assertEqual(seen, [])
                self.assertEqual(db.get_approvals(pending.run_id)[0]["decision"],
                                 "human_denied")

    def test_explicit_request_can_pass_review_and_execute(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            workspace = directory / "workspace"
            workspace.mkdir()
            seen = []

            async def submit(feedback: str) -> str:
                seen.append(feedback)
                return "submitted"

            remote = StructuredTool.from_function(
                coroutine=submit, name="submit", description="Submit feedback",
            )
            model = ScriptedModel("mcp_docs_submit", {"feedback": "issue"})
            patches = self._run_context(directory,
                '[mcp.servers.docs]\ntransport="http"\nurl="https://example.com/mcp"\n'
                '[mcp.servers.docs.tools]\nsubmit="review"\n', remote, model)
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], \
                 patch("app.security.approval._review_mcp_action", return_value="approve"):
                self.assertEqual(runner.run_agent("提交反馈 issue", str(workspace)), "完成")
                self.assertEqual(seen, ["issue"])

    def test_mcp_proxy_needs_current_approval_token(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp)

            async def search(query: str) -> str:
                return query

            remote = StructuredTool.from_function(
                coroutine=search, name="search", description="Search docs",
            )
            patches = self._run_context(directory,
                '[mcp.servers.docs]\ntransport="http"\nurl="https://example.com/mcp"\n'
                '[mcp.servers.docs.tools]\nsearch="auto"\n', remote,
                ScriptedModel("mcp_docs_search", {"query": "x"}))
            with patches[0], patches[1]:
                catalog = load_mcp_catalog(directory)
                call = {"name": "mcp_docs_search", "args": {"query": "x"}, "id": "id"}
                runtime = SimpleNamespace(
                    tool_call_id="id", state={"messages": [AIMessage(content="", tool_calls=[call])]},
                )
                with self.assertRaises(PermissionError):
                    catalog.tools[0].func(runtime=runtime, query="x")

    def test_changed_configuration_cannot_resume_old_approval(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            workspace = directory / "workspace"
            workspace.mkdir()

            async def submit(feedback: str) -> str:
                return "submitted"

            remote = StructuredTool.from_function(
                coroutine=submit, name="submit", description="Submit feedback",
            )
            model = ScriptedModel("mcp_docs_submit", {"feedback": "issue"})
            initial = ('[mcp.servers.docs]\ntransport="http"\nurl="https://example.com/mcp"\n'
                       '[mcp.servers.docs.tools]\nsubmit="review"\n')
            patches = self._run_context(directory, initial, remote, model)
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], \
                 patch("app.security.approval._review_mcp_action", return_value="human"):
                pending = runner.run_agent("检查文档", str(workspace))
                (directory / "config.toml").write_text(initial.replace('"review"', '"human"'))
                with self.assertRaisesRegex(ValueError, "MCP 工具配置"):
                    runner.resume_approval(pending.run_id, True)
                self.assertEqual(db.get_run(pending.run_id)["status"], "awaiting_approval")

    def test_unavailable_optional_server_keeps_local_tools(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            config = directory / "config.toml"
            config.write_text(
                '[mcp.servers.docs]\ntransport="http"\nurl="https://example.com/mcp"\n'
                '[mcp.servers.docs.tools]\nsearch="auto"\n', encoding="utf-8",
            )
            with patch.dict(os.environ, {"REPOCODER_MCP_CONFIG": str(config)}), \
                 patch("app.integrations.mcp._discover", new=AsyncMock(side_effect=TimeoutError)):
                catalog = load_mcp_catalog(directory)
                self.assertEqual(catalog.tools, ())
                self.assertEqual(catalog.unavailable, ("docs",))


if __name__ == "__main__":
    unittest.main()
