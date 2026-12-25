import os
import sys
import subprocess
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from types import SimpleNamespace

from langchain_core.messages import AIMessage

import app.agent.model_node as agent
import app.persistence.db as db
import app.execution.runner as runner
from app.integrations.mcp import MCPCatalog
import app.agent.workflow.review as task_review
from app.security.approval import classify_call
from app.tools.builtin.agent_tools import run_command_tool
from app.security.sandbox.windows import run_host_process
from app.tools.builtin.web import read_webpage


class ScriptedModel:
    def __init__(self, name: str, args: dict):
        self.name = name
        self.args = args
        self.calls = 0

    def invoke(self, messages):
        self.calls += 1
        if self.calls == 1:
            return AIMessage(content="", tool_calls=[{
                "name": self.name, "args": self.args, "id": "call-approval-test",
            }])
        return AIMessage(content="已完成")

    def bind_tools(self, tools):
        return self


class ApprovalFlowTests(unittest.TestCase):
    def setUp(self):
        self.mcp_patch = patch.object(
            runner, "load_mcp_catalog", return_value=MCPCatalog((), {}, ""),
        )
        self.mcp_patch.start()
        self.addCleanup(self.mcp_patch.stop)

    def _patches(self, directory: Path, model):
        return (
            patch.object(db, "DB_PATH", directory / "runs.db"),
            patch.object(runner, "CHECKPOINT_DB", directory / "checkpoint.db"),
            patch.object(agent, "model", model),
            patch.object(agent, "base_model", model),
        )

    def test_full_mode_runs_host_command_without_per_call_approval(self):
        with TemporaryDirectory(prefix="RepoCoderFullAccessTest-") as temp:
            directory = Path(temp)
            workspace = directory / "workspace"
            workspace.mkdir()
            outside = directory / "outside.txt"
            model = ScriptedModel("run_command", {
                "argv": [sys.executable, "-c",
                         "from pathlib import Path; Path(r'" + str(outside) + "').write_text('ok')"],
            })
            patches = self._patches(directory, model)
            with patches[0], patches[1], patches[2], patches[3]:
                answer = runner.run_agent("写入测试目录中的外部文件", str(workspace),
                                          permission_mode="full")
                self.assertEqual(answer, "已完成")
                run_id = db.list_runs(1)[0]["id"]
                self.assertTrue(outside.exists(), db.get_tool_calls(run_id))
                self.assertEqual(outside.read_text(), "ok")
                self.assertEqual(db.get_run(run_id)["permission_mode"], "full")
                self.assertEqual(db.get_approvals(run_id), [])

    def test_host_command_pauses_then_runs_only_after_approval(self):
        with TemporaryDirectory(prefix="RepoCoderApprovalTest-") as temp:
            directory = Path(temp)
            workspace = directory / "workspace"
            workspace.mkdir()
            model = ScriptedModel("run_command", {
                "argv": [sys.executable, "-c",
                         "from pathlib import Path; Path('approved.txt').write_text('ok')"],
                "host_access": True, "reason": "测试审批",
            })
            patches = self._patches(directory, model)
            with patches[0], patches[1], patches[2], patches[3]:
                pending = runner.run_agent("测试审批流程", str(workspace))
                self.assertIsInstance(pending, runner.ApprovalPending)
                self.assertEqual(db.get_run(pending.run_id)["status"], "awaiting_approval")
                self.assertFalse((workspace / "approved.txt").exists())
                answer = runner.resume_approval(pending.run_id, True)
                self.assertEqual(answer, "已完成")
                self.assertEqual((workspace / "approved.txt").read_text(), "ok")
                self.assertEqual(db.get_run(pending.run_id)["status"], "completed")
                self.assertEqual(db.get_approvals(pending.run_id)[0]["decision"],
                                 "human_approved")

    def test_rejection_returns_to_model_without_running_command(self):
        with TemporaryDirectory(prefix="RepoCoderApprovalTest-") as temp:
            directory = Path(temp)
            workspace = directory / "workspace"
            workspace.mkdir()
            model = ScriptedModel("run_command", {
                "argv": [sys.executable, "-c",
                         "from pathlib import Path; Path('denied.txt').write_text('bad')"],
                "host_access": True, "reason": "测试拒绝",
            })
            patches = self._patches(directory, model)
            with patches[0], patches[1], patches[2], patches[3]:
                pending = runner.run_agent("测试拒绝流程", str(workspace))
                self.assertIsInstance(pending, runner.ApprovalPending)
                answer = runner.resume_approval(pending.run_id, False)
                self.assertEqual(answer, "已完成")
                self.assertFalse((workspace / "denied.txt").exists())
                self.assertEqual(db.get_approvals(pending.run_id)[0]["decision"],
                                 "human_denied")

    def test_auto_reviewed_install_uses_approved_tool_call(self):
        with TemporaryDirectory(prefix="RepoCoderApprovalTest-") as temp:
            directory = Path(temp)
            workspace = directory / "workspace"
            workspace.mkdir()
            model = ScriptedModel("install_dependency", {"package": "example==1.0"})
            patches = self._patches(directory, model)
            with patches[0], patches[1], patches[2], patches[3], \
                 patch("app.security.approval._review_install", return_value="approve"), \
                 patch("app.tools.dependencies.install_dependency",
                       return_value={"package": "example==1.0"}) as installer:
                answer = runner.run_agent("安装依赖", str(workspace))
                self.assertEqual(answer, "已完成")
                installer.assert_called_once_with(workspace.resolve(), "example==1.0")
                run_id = db.list_runs(1)[0]["id"]
                self.assertEqual(db.get_approvals(run_id)[0]["decision"],
                                 "auto_approved")

    def test_existing_plan_tool_still_updates_long_task(self):
        with TemporaryDirectory(prefix="RepoCoderApprovalTest-") as temp:
            directory = Path(temp)
            workspace = directory / "workspace"
            workspace.mkdir()
            model = ScriptedModel("update_plan", {
                "plan": [{"step": "检查项目", "status": "in_progress"}],
                "criteria": ["检查完成"],
            })
            review = task_review.ReviewResult(
                decision="blocked", checks=[], progress_summary="已检查",
                next_action="", blocker="等待用户提供新材料",
            )
            patches = self._patches(directory, model)
            with patches[0], patches[1], patches[2], patches[3], \
                 patch.object(task_review, "review_model",
                              Mock(invoke=Mock(return_value=review))):
                task_id = runner.start_task(str(workspace), "检查项目")
                answer = runner.run_task_turn(task_id)
                self.assertIn("证据不足",answer)
                self.assertTrue(answer.endswith("已完成"))
                task = db.get_task(task_id)
                self.assertEqual(task["status"], "blocked")
                self.assertEqual(task["acceptance_criteria"], ["检查完成"])

    def test_long_task_resumes_same_run_after_human_approval(self):
        with TemporaryDirectory(prefix="RepoCoderApprovalTest-") as temp:
            directory = Path(temp)
            workspace = directory / "workspace"
            workspace.mkdir()
            model = ScriptedModel("run_command", {
                "argv": [sys.executable, "-c",
                         "from pathlib import Path; Path('task.txt').write_text('ok')"],
                "host_access": True, "reason": "测试长任务恢复",
            })
            review = task_review.ReviewResult(
                decision="blocked", checks=[], progress_summary="已运行命令",
                next_action="", blocker="等待后续任务",
            )
            patches = self._patches(directory, model)
            with patches[0], patches[1], patches[2], patches[3], \
                 patch.object(task_review, "review_model",
                              Mock(invoke=Mock(return_value=review))):
                task_id = runner.start_task(str(workspace), "运行命令")
                pending = runner.run_task_turn(task_id)
                self.assertIsInstance(pending, runner.ApprovalPending)
                self.assertEqual(pending.task_id, task_id)
                self.assertEqual(db.get_run(pending.run_id)["status"], "awaiting_approval")
                answer = runner.resume_approval(pending.run_id, True)
                self.assertEqual(answer, "已完成")
                self.assertEqual(db.get_run(pending.run_id)["status"], "completed")
                self.assertEqual(db.get_task(task_id)["status"], "blocked")
                self.assertEqual((workspace / "task.txt").read_text(), "ok")

    def test_host_tool_cannot_run_without_gate_record(self):
        call = {"name": "run_command", "id": "unapproved",
                "args": {"argv": [sys.executable, "-c", "print('unsafe')"],
                         "host_access": True, "reason": "request"}}
        runtime = SimpleNamespace(
            tool_call_id="unapproved",
            state={"messages": [AIMessage(content="", tool_calls=[call])]},
            context=SimpleNamespace(root=Path.cwd()),
        )
        with self.assertRaises(PermissionError):
            run_command_tool.func(runtime=runtime, argv=call["args"]["argv"],
                                  host_access=True, reason="request")

    def test_private_webpage_is_rejected(self):
        self.assertEqual(classify_call({"name": "read_webpage",
                                        "args": {"url": "http://127.0.0.1/secret"}}),
                         "deny")

    def test_obvious_destructive_command_requires_approval(self):
        call = {"name": "run_command", "id": "clean",
                "args": {"argv": ["git", "clean", "-fd"]}}
        self.assertEqual(classify_call(call), "human")
        runtime = SimpleNamespace(
            tool_call_id="clean",
            state={"messages": [AIMessage(content="", tool_calls=[call])]},
            context=SimpleNamespace(root=Path.cwd()),
        )
        with self.assertRaises(PermissionError):
            run_command_tool.func(runtime=runtime, argv=call["args"]["argv"])

    def test_auto_review_uncertainty_pauses_for_user(self):
        with TemporaryDirectory(prefix="RepoCoderApprovalTest-") as temp:
            directory = Path(temp)
            workspace = directory / "workspace"
            workspace.mkdir()
            model = ScriptedModel("install_dependency", {"package": "example==1.0"})
            patches = self._patches(directory, model)
            with patches[0], patches[1], patches[2], patches[3], \
                 patch("app.security.approval._review_install", return_value="human"), \
                 patch("app.tools.dependencies.install_dependency",
                       return_value={"package": "example==1.0"}) as installer:
                pending = runner.run_agent("安装依赖", str(workspace))
                self.assertIsInstance(pending, runner.ApprovalPending)
                self.assertEqual(db.get_approvals(pending.run_id)[0]["decision"], "pending")
                self.assertEqual(runner.resume_approval(pending.run_id, True), "已完成")
                installer.assert_called_once()
                self.assertEqual(db.get_approvals(pending.run_id)[0]["decision"],
                                 "human_approved")

    def test_redirect_to_private_webpage_is_rejected(self):
        response = SimpleNamespace(
            status_code=302, headers={"location": "http://127.0.0.1/private"},
            url="https://example.com/start",
        )
        with patch("app.tools.builtin.web.public_url",
                   side_effect=lambda url: "127.0.0.1" not in url), \
             patch("app.tools.builtin.web.httpx.Client") as client:
            client.return_value.__enter__.return_value.get.return_value = response
            with self.assertRaises(ValueError):
                read_webpage("https://example.com/start")

    @unittest.skipUnless(os.name == "nt", "Windows Job Object only")
    def test_host_timeout_kills_child_process(self):
        with TemporaryDirectory(prefix="RepoCoderHostJobTest-") as temp:
            root = Path(temp)
            child_code = (
                "import time; from pathlib import Path; "
                "time.sleep(2); Path('late.txt').write_text('late')"
            )
            parent_code = (
                "import subprocess, sys, time; "
                f"subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
                "time.sleep(10)"
            )
            environment = {name: os.environ[name] for name in
                           ("SystemRoot", "PATH") if name in os.environ}
            with self.assertRaises(subprocess.TimeoutExpired):
                run_host_process([sys.executable, "-c", parent_code], root,
                                 timeout=1, environment=environment)
            time.sleep(3)
            self.assertFalse((root / "late.txt").exists())


if __name__ == "__main__":
    unittest.main()
