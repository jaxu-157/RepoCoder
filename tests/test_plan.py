import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from langchain.messages import AIMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode

from app.persistence import db
from app.agent.context import WorkspaceContext
from app.agent.state import AgentState
from app.tools.plan import update_plan_tool


class PlanTests(unittest.TestCase):
    def test_unlimited_execution_still_honors_turn_limit(self):
        from app.config import DEFAULT_TASK_MODEL_CALLS, task_exhausted
        from app.persistence.coordination import execution_limit
        with tempfile.TemporaryDirectory() as directory, patch.object(db, "DB_PATH", Path(directory) / "db"):
            tid = db.create_task(directory, "继续", DEFAULT_TASK_MODEL_CALLS)
            db.update_task_usage(tid, 501)
            self.assertFalse(task_exhausted(db.get_task(tid)))
            self.assertEqual(execution_limit(tid), float("inf"))
            db.increase_task_budget(tid, 600)
            self.assertEqual(execution_limit(tid), 600)
            db.increase_task_budget(tid, 0)
            with closing(sqlite3.connect(db.DB_PATH)) as conn:
                conn.execute("UPDATE tasks SET child_calls=2 WHERE id=?", (tid,))
                conn.execute("""INSERT INTO turns(id,thread_id,task_id,kind,question,status,budget,start_usage)
                    SELECT 1,thread_id,id,'execute','test','running',10,501 FROM tasks WHERE id=?""", (tid,))
                conn.commit()
            self.assertEqual(execution_limit(tid), 509)

    def test_exhausted_task_can_receive_a_larger_total_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "repocoder.db"
            with patch.object(db, "DB_PATH", path):
                task_id = db.create_task(directory, "继续修复", 3)
                db.update_task_usage(task_id, 3)
                db.increase_task_budget(task_id, 100)
                task = db.get_task(task_id)
                self.assertEqual(task["model_calls_used"], 3)
                self.assertEqual(task["max_model_calls"], 100)
                with self.assertRaises(ValueError):
                    db.increase_task_budget(task_id, 50)

    def test_tool_updates_checkpoint_state_and_keeps_user_criteria(self):
        workflow = StateGraph(AgentState, context_schema=WorkspaceContext)
        workflow.add_node("tools", ToolNode([update_plan_tool]))
        workflow.add_edge(START, "tools")
        workflow.add_edge("tools", END)
        graph = workflow.compile()

        result = graph.invoke(
            {
                "messages": [AIMessage(
                    content="",
                    tool_calls=[{
                        "name": "update_plan",
                        "args": {
                            "plan": [{"step": "阅读代码", "status": "in_progress"}],
                            "criteria": ["测试通过"],
                        },
                        "id": "plan-call-1",
                        "type": "tool_call",
                    }],
                )],
                "model_calls": 1,
                "task_mode": True,
                "user_criteria": ["保持已有接口"],
                "derived_criteria": [],
                "acceptance_criteria": ["保持已有接口"],
                "plan": [],
            },
            context=WorkspaceContext(root=Path(".")),
        )

        self.assertEqual(result["plan"][0]["status"], "in_progress")
        self.assertEqual(
            result["acceptance_criteria"],
            ["保持已有接口", "测试通过"],
        )
        self.assertIsInstance(result["messages"][-1], ToolMessage)
        self.assertEqual(result["messages"][-1].tool_call_id, "plan-call-1")

        revision = graph.invoke(
            {
                **result,
                "messages": [AIMessage(
                    content="",
                    tool_calls=[{
                        "name": "update_plan",
                        "args": {
                            "plan": [{"step": "阅读代码", "status": "completed"}],
                            "criteria": [],
                        },
                        "id": "plan-call-2",
                        "type": "tool_call",
                    }],
                )],
            },
            context=WorkspaceContext(root=Path(".")),
        )
        self.assertEqual(revision["acceptance_criteria"], ["保持已有接口"])
        self.assertEqual(revision["derived_criteria"], [])

    def test_existing_database_is_migrated_and_user_criteria_stay_immutable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "repocoder.db"
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("""
                    CREATE TABLE tasks (
                        id INTEGER PRIMARY KEY,
                        repo_path TEXT NOT NULL,
                        objective TEXT NOT NULL,
                        acceptance_criteria TEXT NOT NULL DEFAULT '[]',
                        status TEXT NOT NULL,
                        progress_summary TEXT NOT NULL DEFAULT '',
                        max_model_calls INTEGER NOT NULL,
                        model_calls_used INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                conn.execute(
                    "INSERT INTO tasks "
                    "(repo_path, objective, acceptance_criteria, status, max_model_calls) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (directory, "旧任务", '["旧验收项"]', "completed", 6),
                )
                conn.commit()

            with patch.object(db, "DB_PATH", path):
                db.init_db()
                self.assertEqual(db.get_task(1)["user_criteria"], ["旧验收项"])
                task_id = db.create_task(
                    directory, "修复功能", 6, ["保持已有接口"]
                )
                run_id = db.start_run(directory, "修复功能", task_id=task_id)
                db.finish_task_run(
                    run_id=run_id,
                    task_id=task_id,
                    answer="完成",
                    calls_this_run=2,
                    total_calls=2,
                    decision="completed",
                    criteria=["测试通过"],
                    progress_summary="已验证",
                )
                task = db.get_task(task_id)

            self.assertEqual(task["user_criteria"], ["保持已有接口"])
            self.assertEqual(
                task["acceptance_criteria"],
                ["保持已有接口", "测试通过"],
            )

    def test_stage_verification_requires_real_work_and_test_evidence(self):
        workflow = StateGraph(AgentState, context_schema=WorkspaceContext)
        workflow.add_node("tools", ToolNode([update_plan_tool], handle_tool_errors=True))
        workflow.add_edge(START, "tools")
        workflow.add_edge("tools", END)
        graph = workflow.compile()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "repocoder.db"
            with patch.object(db, "DB_PATH", path):
                task_id = db.create_task(directory, "实现并测试功能", 10)
                ctx = WorkspaceContext(root=Path(directory), task_id=task_id)

                # 1) Reject completing a step with no real tool execution in this stage
                blocked = graph.invoke(
                    {
                        "messages": [
                            AIMessage(
                                content="",
                                tool_calls=[{
                                    "name": "update_plan",
                                    "args": {
                                        "plan": [{"step": "实现核心逻辑", "status": "completed"}],
                                        "criteria": ["测试通过"],
                                    },
                                    "id": "p1",
                                    "type": "tool_call",
                                }],
                            )
                        ],
                        "model_calls": 1,
                        "task_mode": True,
                        "user_criteria": [],
                        "derived_criteria": [],
                        "acceptance_criteria": ["测试通过"],
                        "plan": [{"step": "实现核心逻辑", "status": "in_progress"}],
                    },
                    context=ctx,
                )
                self.assertIn("阶段验收未通过", str(blocked["messages"][-1].content))

                # 2) Reject completing a test step when no passing test command ran
                blocked_test = graph.invoke(
                    {
                        "messages": [
                            AIMessage(
                                content="",
                                tool_calls=[{"name": "read_file", "args": {"relative_path": "a.py"}, "id": "r1", "type": "tool_call"}],
                            ),
                            ToolMessage(content="ok", tool_call_id="r1"),
                            AIMessage(
                                content="",
                                tool_calls=[{
                                    "name": "update_plan",
                                    "args": {
                                        "plan": [{"step": "运行 pytest 回归测试", "status": "completed"}],
                                    },
                                    "id": "p2",
                                    "type": "tool_call",
                                }],
                            ),
                        ],
                        "model_calls": 2,
                        "task_mode": True,
                        "user_criteria": [],
                        "derived_criteria": [],
                        "acceptance_criteria": ["测试通过"],
                        "plan": [{"step": "运行 pytest 回归测试", "status": "in_progress"}],
                    },
                    context=ctx,
                )
                self.assertIn("尚未观察到通过的测试结果", str(blocked_test["messages"][-1].content))

                # 3) Pass stage check once real passing test exists, and mark stage_verified
                passed = graph.invoke(
                    {
                        "messages": [
                            AIMessage(
                                content="",
                                tool_calls=[{"name": "run_command", "args": {"argv": ["pytest", "-q"]}, "id": "c1", "type": "tool_call"}],
                            ),
                            ToolMessage(content='{"exit_code": 0, "stdout": "5 passed", "stderr": ""}', tool_call_id="c1"),
                            AIMessage(
                                content="",
                                tool_calls=[{
                                    "name": "update_plan",
                                    "args": {
                                        "plan": [{"step": "运行 pytest 回归测试", "status": "completed", "evidence": "5 passed"}],
                                    },
                                    "id": "p3",
                                    "type": "tool_call",
                                }],
                            ),
                        ],
                        "model_calls": 3,
                        "task_mode": True,
                        "user_criteria": [],
                        "derived_criteria": ["测试通过"],
                        "acceptance_criteria": ["测试通过"],
                        "plan": [{"step": "运行 pytest 回归测试", "status": "in_progress"}],
                    },
                    context=ctx,
                )
                self.assertTrue(passed["plan"][0].get("stage_verified"))
                self.assertEqual(passed["plan"][0].get("evidence"), "5 passed")
                self.assertIn("不代表用户最终验收项已通过", str(passed["messages"][-1].content))


if __name__ == "__main__":
    unittest.main()
