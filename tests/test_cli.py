import io
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit import PromptSession

import cli
from app.agent import model_node as agent
from app.persistence import db
from app.execution import runner
from app.gui.server import create_app
from app.integrations.mcp import MCPCatalog
from app.persistence.history import run_history
from app.security import approval
from app.terminal import _task_picker, command_prompt, text_prompt
from app.agent.workflow import review


class ScriptedModel:
    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        instruction = messages[-1].content
        answer = "CLI 续跑回复" if instruction == "继续检查边界" else "GUI 首轮回复"
        return AIMessage(content=answer)


class CLITests(unittest.TestCase):
    def test_permissions_command_changes_open_task_and_new_task_default(self):
        with TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            workspace = base / "workspace"
            workspace.mkdir()
            with patch.object(db, "DB_PATH", base / "runs.db"), redirect_stdout(io.StringIO()):
                session = cli.InteractiveSession(str(workspace))
                session._handle("/permissions full")
                self.assertEqual(session.permission_mode, "full")
                task_id = runner.start_task(str(workspace), "核对权限")
                session.task_id = task_id
                session._handle("/permissions full")
                self.assertEqual(db.get_task(task_id)["permission_mode"], "full")
                session._handle("/permissions ask")
                self.assertEqual(db.get_task(task_id)["permission_mode"], "ask")

    def test_free_text_paste_keeps_newlines_until_explicit_send(self):
        with create_pipe_input() as user_input:
            with patch("app.terminal._toolkit_available", return_value=True), \
                 patch("prompt_toolkit.PromptSession", side_effect=lambda **options: PromptSession(
                     input=user_input, output=DummyOutput(), **options
                 )):
                user_input.send_text("第一行\r第二行")
                user_input.send_bytes(b"\x1b\r")
                self.assertEqual(text_prompt("任务目标："), "第一行\n第二行")

    def test_main_prompt_keeps_pasted_newlines_and_enter_runs_commands(self):
        with create_pipe_input() as user_input:
            with patch("app.terminal._toolkit_available", return_value=True), \
                 patch("prompt_toolkit.PromptSession", side_effect=lambda **options: PromptSession(
                     input=user_input, output=DummyOutput(), **options
                 )):
                prompt = command_prompt(cli.COMMANDS)
                user_input.send_text("第一行\r第二行")
                user_input.send_bytes(b"\x1b\r")
                self.assertEqual(prompt("RepoCoder > "), "第一行\n第二行")
                user_input.send_text("/help\r")
                self.assertEqual(prompt("RepoCoder > "), "/help")

    def test_quick_question_can_be_paused_and_approved_by_run_id_in_another_session(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            workspace = directory / "workspace"
            workspace.mkdir()
            model = Mock()
            model.bind_tools.return_value = model
            model.invoke.side_effect = [
                AIMessage(content="", tool_calls=[{
                    "id": "example-call", "name": "install_dependency",
                    "args": {"package": "example"},
                }]),
                AIMessage(content="已处理审批"),
            ]
            output = io.StringIO()
            with patch.object(db, "DB_PATH", directory / "runs.db"), \
                 patch.object(runner, "CHECKPOINT_DB", directory / "checkpoints.db"), \
                 patch.object(agent, "model", model), \
                 patch.object(runner, "load_mcp_catalog", return_value=MCPCatalog((), {}, "")), \
                 patch.object(approval, "_review_install", return_value="human"), \
                 redirect_stdout(output):
                with patch("builtins.input", side_effect=["", "", "", ""]):
                    cli.InteractiveSession(str(workspace))._handle("/ask 说明依赖")
                run = run_history()[0]
                run_id = run["id"]
                self.assertEqual(run["question"], "说明依赖")
                self.assertEqual(run["status"], "awaiting_approval")
                self.assertIn(f"/approve {run_id}", output.getvalue())

                with patch("builtins.input", return_value="n"):
                    cli.InteractiveSession(None)._handle(f"/approve {run_id}")
                run = db.get_run(run_id)
                self.assertEqual(run["answer"], "已处理审批")
                self.assertEqual(run["status"], "completed")
                self.assertEqual(db.get_approvals(run_id)[0]["decision"], "human_denied")

    def test_attach_saves_read_and_write_grants_to_the_open_task(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            workspace = directory / "workspace"
            workspace.mkdir()
            spec = directory / "rule.docx"
            notes = directory / "notes draft.md"
            for path in (spec, notes):
                path.touch()
            with patch.object(db, "DB_PATH", directory / "runs.db"), redirect_stdout(io.StringIO()):
                first = db.create_task(str(workspace), "第一个任务", 10)
                second = db.create_task(str(workspace), "第二个任务", 10)
                session = cli.InteractiveSession(None)
                session.open_task(first)
                with patch("builtins.input", side_effect=[str(spec), str(notes)]):
                    session._handle("/attach")
                grants = db.get_task(first)["external_files"]
                self.assertEqual({item["path"]: item["mode"] for item in grants},
                                 {str(spec): "read", str(notes): "write"})
                self.assertEqual(db.get_task(second)["external_files"], [])

    def test_gui_task_can_be_found_and_continued_in_terminal(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            workspace = directory / "workspace"
            workspace.mkdir()
            model = ScriptedModel()
            first_review = review.ReviewResult(
                decision="continue", checks=[], progress_summary="先完成首轮",
                next_action="检查边界",
            )
            last_review = review.ReviewResult(
                decision="blocked", checks=[], progress_summary="已收到续跑指令",
                next_action="", blocker="测试到此结束",
            )
            with patch.object(db, "DB_PATH", directory / "runs.db"), \
                 patch.object(runner, "CHECKPOINT_DB", directory / "checkpoints.db"), \
                 patch.object(agent, "base_model", model), \
                 patch.object(agent, "model", model), \
                 patch.object(runner, "load_mcp_catalog", return_value=MCPCatalog((), {}, "")), \
                 patch.object(review, "review_model",
                              Mock(invoke=Mock(side_effect=[first_review, last_review]))):
                with TestClient(create_app(), base_url="http://localhost",
                                headers={"X-RepoCoder-Workbench": "1"}) as client:
                    response = client.post("/api/start", json={
                        "repo_path": str(workspace), "prompt": "核对导出接口", "budget": 3,
                    })
                    self.assertEqual(response.status_code, 202, response.text)
                    task_id = response.json()["task_id"]
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        job = client.get("/api/home").json()["job"]
                        if job["status"] != "running":
                            break
                        time.sleep(0.04)
                    self.assertEqual(job["status"], "done", job)
                    self.assertEqual(db.get_task(task_id)["status"], "budget_limited")

                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(cli.main(["task", "list"]), 0)
                self.assertIn("核对导出接口", output.getvalue())

                with runner._task_execution(task_id):
                    with self.assertRaisesRegex(RuntimeError, "另一个窗口运行"):
                        runner.run_task_turn(task_id, "不得接管")

                interaction = iter(["/resume", "导出接口", str(task_id),
                                    "/budget 8", "继续检查边界", "/exit"])

                def reply(prompt):
                    line = next(interaction)
                    if line == "/budget 8":
                        self.assertEqual(len(run_history(task_id)), 1)
                        self.assertIn("GUI 首轮回复", output.getvalue())
                    return line

                with patch("builtins.input", side_effect=reply), \
                     patch("app.terminal._toolkit_available", return_value=False), \
                     redirect_stdout(output):
                    self.assertEqual(cli.main([]), 0)
                runs = run_history(task_id)
                self.assertEqual(len(runs), 2)
                self.assertEqual(runs[-1]["question"], "继续检查边界")
                self.assertEqual(runs[-1]["answer"], "CLI 续跑回复")

    def test_interactive_picker_search_and_arrow_selection(self):
        tasks = [
            {"id": 1, "objective": "docs first", "repo_path": "docs", "status": "active"},
            {"id": 2, "objective": "docs second", "repo_path": "docs", "status": "active"},
            {"id": 3, "objective": "unrelated", "repo_path": "repo", "status": "active"},
        ]
        with create_pipe_input() as user_input:
            app = _task_picker(tasks, None, input=user_input, output=DummyOutput())
            user_input.send_text("docs")
            user_input.send_bytes(b"\x1b[B\r")
            self.assertEqual(app.run(), 2)
