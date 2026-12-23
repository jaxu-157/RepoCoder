import io
import sqlite3
import time
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage

import cli
from app.agent import model_node as agent
from app.persistence import db
from app.persistence.history import run_history
from app.execution import runner
from app.agent.context import WorkspaceContext
from app.security.external_files import grant_external_files, restore_external_files
from app.gui.server import create_app
from app.integrations.mcp import MCPCatalog
from app.tools.reference import create_reference_file, read_reference_file, replace_reference_text
from app.agent.workflow import review


class ApprovalModel:
    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        if isinstance(messages[-1], ToolMessage):
            return AIMessage(content="已收到审批结果")
        return AIMessage(content="", tool_calls=[{
            "name": "install_dependency", "args": {"package": "test-package"},
            "id": "gui-approval-test",
        }])


class FeedbackModel:
    def bind_tools(self, tools):
        return self

    def invoke(self, messages):
        return AIMessage(content="已检查：" + str(messages[-1].content))


class WorkbenchTests(unittest.TestCase):
    def test_permission_mode_can_change_between_runs_and_is_recorded(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp).resolve()
            root = directory / "workspace"
            root.mkdir()
            with patch.object(db, "DB_PATH", directory / "runs.db"), \
                 TestClient(create_app(), base_url="http://localhost",
                            headers={"X-RepoCoder-Workbench": "1"}) as client:
                task_id = runner.start_task(str(root), "测试权限切换")
                base = f"/api/tasks/{task_id}"
                self.assertEqual(db.get_task(task_id)["permission_mode"], "ask")
                changed = client.post(base + "/permissions", json={"permission_mode": "full"})
                self.assertEqual(changed.status_code, 200, changed.text)
                self.assertEqual(changed.json()["permission_mode"], "full")
                run_id = db.start_task_run(task_id, str(root), "测试权限切换")
                self.assertEqual(db.get_run(run_id)["permission_mode"], "full")
                changed = client.post(base + "/permissions", json={"permission_mode": "ask"})
                self.assertEqual(changed.status_code, 200, changed.text)
                self.assertEqual(db.get_run(run_id)["permission_mode"], "full")
                self.assertEqual(db.get_task(task_id)["permission_mode"], "ask")

    @patch.object(agent, "base_model")
    def test_pause_and_converse(self, model):
        from app.persistence.coordination import inbox, stop_requested
        with TemporaryDirectory() as temp:
            directory = Path(temp).resolve()
            root = directory / "workspace"
            root.mkdir()
            with patch.object(db, "DB_PATH", directory / "runs.db"), \
                 patch.object(runner, "CHECKPOINT_DB", directory / "checkpoint.db"), \
                 TestClient(create_app(), base_url="http://localhost",
                            headers={"X-RepoCoder-Workbench": "1"}) as client:
                task_id = runner.start_task(str(root), "完善导出")
                base = f"/api/tasks/{task_id}"
                with runner._task_execution(task_id):
                    run_id = db.start_task_run(task_id, str(root), "完善导出")
                    response = client.post(base + "/continue", json={"instruction":"再处理空表"})
                    self.assertEqual(response.json()["status"], "queued")
                    with patch("app.agent.supervisor.ask", return_value="还在处理") as watch:
                        client.post(base + "/supervisor", json={"instruction":"到哪了"})
                        watch.assert_called_once_with(task_id, "到哪了")
                    self.assertEqual(client.post(base + "/stop", json={}).status_code, 200)
                    self.assertTrue(stop_requested(task_id))
                    model.assert_not_called()
                    db.fail_run(run_id, "已暂停", paused=True)
                self.enterContext(patch.object(runner, "load_mcp_catalog", return_value=MCPCatalog((), {}, "")))
                reviewer = self.enterContext(patch.object(review, "review_model"))
                model.bind_tools.return_value = model
                model.invoke.side_effect = [
                    AIMessage(content="[[answer]]\n原因待核实"),
                    AIMessage(content="[[new_goal]]"),
                    AIMessage(content="[[answer]]\n已回答"),
                ]
                response = client.post(base + "/continue", json={"instruction":"为什么重跑了？"})
                self.assertEqual(response.status_code, 202, response.text)
                self.wait_for(client, "done")
                self.assertEqual(db.get_task(task_id)["status"], "paused")
                last = run_history(task_id)[-1]
                self.assertEqual(last["trigger_type"], "user")
                self.assertEqual(last["answer"], "原因待核实")
                self.assertEqual(model.invoke.call_count, 1)
                names = {t.name for t in model.bind_tools.call_args.args[0]}
                self.assertTrue({"run_command", "create_file"} <= names)
                self.assertEqual([m["body"] for m in inbox(task_id)], ["再处理空表"])
                response = client.post(base + "/continue", json={"instruction":"另做一个搜索功能"})
                self.assertEqual(response.status_code, 202, response.text)
                new_id = self.wait_for(client, "done")["task_id"]
                self.assertNotEqual(new_id, task_id)
                self.assertEqual(run_history(task_id)[-1]["next_task_id"], new_id)
                self.assertEqual(db.get_task(new_id)["thread_id"], db.get_task(task_id)["thread_id"])
                self.assertEqual(db.get_task(new_id)["objective"], "另做一个搜索功能")
                self.assertEqual(db.get_task(task_id)["status"], "paused")
                reviewer.invoke.assert_not_called()
                model.invoke.side_effect = [AIMessage(content="[[pause]]\n已收到排队请求")]
                response = client.post(base + "/continue", json={})
                self.assertEqual(response.status_code, 202, response.text)
                self.wait_for(client, "done")
                self.assertEqual(model.invoke.call_args.args[0][-1].content, "再处理空表")
                self.assertFalse(inbox(task_id))

    def test_finished_task_accepts_feedback_in_same_history(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            root = directory / "workspace"
            root.mkdir()
            review_result = review.ReviewResult(
                decision="blocked", checks=[], progress_summary="本轮已检查",
                next_action="", blocker="等待进一步要求",
            )
            with patch.object(db, "DB_PATH", directory / "runs.db"), \
                 patch.object(runner, "CHECKPOINT_DB", directory / "checkpoint.db"), \
                 patch.object(agent, "base_model", FeedbackModel()), \
                 patch.object(runner, "load_mcp_catalog", return_value=MCPCatalog((), {}, "")), \
                 patch.object(review, "review_model", Mock(invoke=Mock(return_value=review_result))), \
                 TestClient(create_app(), base_url="http://localhost",
                            headers={"X-RepoCoder-Workbench": "1"}) as client:
                started = client.post("/api/start", json={
                    "repo_path": str(root), "prompt": "先检查项目", "budget": 10,
                    "criteria": ["检查旧要求"],
                })
                self.assertEqual(started.status_code, 202, started.text)
                task_id = started.json()["task_id"]
                self.wait_for(client, "done")
                self.assertEqual(db.get_task(task_id)["status"], "blocked")
                self.assertEqual(client.post(
                    f"/api/tasks/{task_id}/continue", json={"instruction": " "},
                ).status_code, 409)

                feedback = "请重新检查真实数据的使用"
                continued = client.post(
                    f"/api/tasks/{task_id}/continue", json={"instruction": feedback},
                )
                self.assertEqual(continued.status_code, 202, continued.text)
                self.wait_for(client, "done")
                runs = run_history(task_id)
                self.assertEqual(len(runs), 2)
                self.assertEqual(runs[-1]["question"], feedback)
                self.assertIn(feedback, runs[-1]["answer"])
                task = db.get_task(task_id)
                self.assertEqual(task["objective"], "先检查项目")
                self.assertEqual(task["user_criteria"], [feedback])
                self.assertEqual(task["acceptance_criteria"], [feedback])
                self.assertEqual(task["model_calls_used"], 4)

                with closing(sqlite3.connect(db.DB_PATH)) as connection:
                    connection.execute("UPDATE tasks SET status = 'completed' WHERE id = ?", (task_id,))
                    connection.commit()
                session = cli.InteractiveSession(str(root))
                session.task_id = task_id
                with redirect_stdout(io.StringIO()):
                    session._run("再检查一次输出")
                runs = run_history(task_id)
                self.assertEqual(len(runs), 3)
                self.assertEqual(runs[-1]["question"], "再检查一次输出")
                self.assertEqual(db.get_task(task_id)["model_calls_used"], 6)

    def test_history_and_approval_resume_through_http(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            root = directory / "workspace"
            root.mkdir()
            reference = directory / "reference"
            reference.mkdir()
            model = ApprovalModel()
            verdict = review.ReviewResult(
                decision="blocked", checks=[], progress_summary="等待补充资料",
                next_action="", blocker="缺少资料",
            )
            with patch.object(db, "DB_PATH", directory / "runs.db"), \
                 patch.object(runner, "CHECKPOINT_DB", directory / "checkpoint.db"), \
                 patch.object(agent, "base_model", model), \
                 patch.object(runner, "load_mcp_catalog", return_value=MCPCatalog((), {}, "")), \
                 patch.object(review, "review_model", Mock(invoke=Mock(return_value=verdict))), \
                 patch("app.security.approval._review_install", return_value="human"), \
                 patch("app.tools.dependencies.install_dependency") as installer, \
                 TestClient(create_app(), base_url="http://localhost",
                            headers={"X-RepoCoder-Workbench": "1"}) as client:
                created = client.post("/api/start", json={
                    "repo_path": str(root), "prompt": "检查项目", "materials": [
                        {"path": str(reference), "kind": "directory", "mode": "write"},
                    ],
                })
                self.assertEqual(created.status_code, 202, created.text)
                task_id = created.json()["task_id"]
                pending = self.wait_for(client, "awaiting_approval")
                run_id = pending["run_id"]
                detail = client.get(f"/api/tasks/{task_id}").json()
                self.assertEqual(detail["task"]["external_files"][0]["mode"], "write")
                self.assertEqual(detail["runs"][0]["approval_request"]["calls"][0]["name"],
                                 "install_dependency")
                self.assertEqual(client.post(f"/api/runs/{run_id}/approval",
                                             json={"approved": False}).status_code, 202)
                self.wait_for(client, "done")
                item = client.get(f"/api/runs/{run_id}").json()
                self.assertEqual(item["run"]["status"], "completed")
                self.assertEqual(item["approvals"][0]["decision"], "human_denied")
                installer.assert_not_called()

    def wait_for(self, client, status):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            job = client.get("/api/home").json()["job"]
            if job["status"] == status:
                return job
            if job["status"] == "failed":
                self.fail(job["error"])
            time.sleep(0.04)
        self.fail(f"没有进入 {status}，最后的状态是 {job}")

    def test_directory_permission_is_enforced_by_the_tool(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            root = directory / "workspace"
            root.mkdir()
            reference = directory / "reference"
            reference.mkdir()
            (reference / "notes.md").write_text("original", encoding="utf-8")
            grants = grant_external_files(root, [
                {"path": str(reference), "kind": "directory", "mode": "read"},
            ])
            context = WorkspaceContext(root=root, external_files=grants)
            runtime = SimpleNamespace(context=context)
            self.assertIn("original", str(read_reference_file.func(runtime, 0, "notes.md")))
            with self.assertRaises(PermissionError):
                replace_reference_text.func(runtime, 0, "notes.md", "original", "updated")
            writable = restore_external_files([{**grants[0].as_record(), "mode": "write"}])
            runtime.context = WorkspaceContext(root=root, external_files=writable)
            replace_reference_text.func(runtime, 0, "notes.md", "original", "updated")
            create_reference_file.func(runtime, 0, "new.txt", "created")
            with self.assertRaises(ValueError):
                create_reference_file.func(runtime, 0, "../escape.txt", "escaped")
            self.assertEqual((reference / "notes.md").read_text(encoding="utf-8"), "updated")
            self.assertEqual((reference / "new.txt").read_text(encoding="utf-8"), "created")
