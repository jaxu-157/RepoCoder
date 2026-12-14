import os
import sys
import sqlite3
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from langchain.messages import AIMessage

from app.agent import model_node, supervisor
from app.agent.workflow import review
from app.execution import background, runner
from app.execution.jobs import Job, current_job
from app.gui.server import create_app
from app.integrations.mcp import MCPCatalog
from app.persistence import db
from app.persistence.coordination import active_jobs, connection, control, rows
from app.persistence.history import run_history, task_index


class AgentTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(db, "DB_PATH", self.root / "runs.db"))
        self.enterContext(patch.object(runner, "CHECKPOINT_DB", self.root / "checkpoints.db"))
        self.enterContext(patch.object(runner, "load_mcp_catalog", return_value=MCPCatalog((), {}, "")))
        self.tid = db.create_task(str(self.root), "训练", 10)

    def test_supervision_while_busy_and_delivery(self):
        tid = self.tid
        model = Mock()
        model.bind_tools.return_value = model
        model.invoke.return_value = AIMessage(content="仍在执行")
        with runner._task_execution(tid), patch.object(supervisor, "create_model", return_value=model), \
                TestClient(create_app(detached=True), base_url="http://localhost",
                           headers={"X-RepoCoder-Workbench":"1"}) as client:
            rid = db.start_task_run(tid, str(self.root), "执行")
            base = f"/api/tasks/{tid}"
            self.assertTrue(client.get(base).json()["monitor"]["running"])
            self.assertEqual(client.post(base+"/supervisor", json={"instruction":"进度？"}).json(),
                             {"answer":"仍在执行"})
            self.assertEqual(client.post(base+"/continue", json={"instruction":"使用真实数据"}).json()["status"],
                             "queued")
            self.assertEqual(db.get_task(tid)["model_calls_used"], 0)
            self.assertEqual(task_index()[0]["run_status"], "running")
            self.assertEqual(run_history(tid)[0]["id"], rid)
            self.assertEqual(len(run_history(tid, role="supervisor")), 1)
            self.assertEqual(client.get(base).json()["monitor"]["used"], 1)
        model.bind_tools.return_value = model
        model.invoke.return_value = AIMessage(content="已读取")
        result = review.ReviewResult(decision="blocked", progress_summary="缺资料", blocker="未下载",
                                     checks=[], next_action="")
        with patch.object(model_node, "base_model", model), \
             patch.object(review, "review_model", Mock(invoke=Mock(return_value=result))):
            runner.run_task_turn(tid)
        self.assertEqual(model.invoke.call_args.args[0][-1].content, "使用真实数据")
        self.assertEqual(rows("SELECT status FROM messages")[0]["status"], "blocked")
        self.assertEqual([r["purpose"] for r in rows("SELECT purpose FROM model_calls ORDER BY id")],
                         ["supervisor", "execution", "review"])

    def test_discussion_then_regular_message_can_write(self):
        failed = db.start_task_run(self.tid, str(self.root), "原始目标")
        db.fail_run(failed, "HTTP 400 insufficient tool messages")
        discussion = Mock()
        discussion.bind_tools.return_value = discussion
        discussion.invoke.return_value = AIMessage(content="建议修正说明")
        with patch("app.execution.turns.create_model", return_value=discussion):
            runner.run_task_turn(self.tid, "为什么失败", mode="discuss")
        tools = {t.name for t in discussion.bind_tools.call_args.args[0]}
        self.assertFalse({"write_new", "edit_text", "shell"} & tools)
        self.assertIn("HTTP 400", discussion.invoke.call_args.args[0][1].content)
        model = Mock()
        model.bind_tools.return_value = model
        model.invoke.side_effect = [
            AIMessage(content="", tool_calls=[dict(id="write", name="create_file",
                      args={"relative_path": "notes.txt", "content": "已修正"})]),
            AIMessage(content="已更新说明"),
        ]
        with patch.object(model_node, "base_model", model), patch.object(review, "review_model") as reviewer:
            reviewer.invoke.return_value = review.ReviewResult(decision="waiting")
            runner.run_task_turn(self.tid, "按刚才的方案改")
            reviewer.invoke.assert_called_once()
        prompt = model.invoke.call_args_list[0].args[0][0].content
        self.assertIn("HTTP 400", prompt)
        self.assertIn("建议修正说明", prompt)
        self.assertEqual((self.root / "notes.txt").read_text(encoding="utf-8"), "已修正")
        self.assertEqual([r["trigger_type"] for r in run_history(self.tid)], ["user", "discuss", "user"])

    def test_malformed_batch_corrected_before_dispatch(self):
        model = Mock()
        model.bind_tools.return_value = model
        valid = dict(name="run_command", args={"argv":["demo"]}, id="valid")
        bad = dict(name="run_command", args='{"timeout_seconds"}', id="bad", error="invalid")
        model.invoke.side_effect = [
            AIMessage(content="", tool_calls=[valid], invalid_tool_calls=[bad]),
            AIMessage(content="", tool_calls=[valid]),
            AIMessage(content="[[answer]]\n核对完成"),
        ]
        result = SimpleNamespace(returncode=0, stdout="ok", stderr="")
        with patch.object(model_node, "base_model", model), \
             patch.object(review, "review_model") as reviewer, \
             patch("app.tools.builtin.shell.run_process", return_value=result) as run:
            self.assertEqual(runner.run_task_turn(self.tid), "核对完成")
            run.assert_called_once()
            reviewer.invoke.assert_not_called()
        notice = model.invoke.call_args_list[1].args[0][-1]
        self.assertIn("本批操作均未执行", notice.content)
        self.assertIn("timeout_seconds", notice.content)
        self.assertFalse(notice.invalid_tool_calls or notice.tool_calls)
        self.assertEqual(db.get_task(self.tid)["model_calls_used"], 3)
        self.assertEqual(len(db.get_tool_calls(run_history(self.tid)[0]["id"])), 1)

    def test_repeated_invalid_call_waits_and_can_continue(self):
        model = Mock()
        model.bind_tools.return_value = model
        bad = dict(name="run_command", args="{", id="bad", error="invalid")
        model.invoke.side_effect = [AIMessage(content="", invalid_tool_calls=[bad]) for _ in range(3)]
        with patch.object(model_node, "base_model", model), patch.object(review, "review_model") as reviewer:
            self.assertIn("本批未执行", runner.run_task_turn(self.tid))
            self.assertEqual(model.invoke.call_count, 3)
            self.assertEqual(db.get_task(self.tid)["status"], "waiting")
            model.invoke.side_effect = [AIMessage(content="[[answer]]\n恢复成功")]
            self.assertEqual(runner.run_task_turn(self.tid), "恢复成功")
            reviewer.invoke.assert_not_called()

    def test_request_repair_preserves_results_and_original(self):
        from langchain.messages import ToolMessage, HumanMessage
        from app.agent.context.protocol import paired_history
        first = AIMessage(content="", tool_calls=[
            dict(name="files", args={}, id=i) for i in ("a", "b")],
            invalid_tool_calls=[dict(name="run_command", args="{}", id="c", error="invalid")],
            additional_kwargs={"tool_calls":[{"id":"c"}]})
        reply = ToolMessage(content="ok", tool_call_id="b")
        orphan = ToolMessage(content="?", tool_call_id="x")
        question = HumanMessage(content="继续")
        fixed = paired_history([orphan, first, reply, reply, question])
        self.assertEqual(len(fixed), 4)
        self.assertTrue(first.invalid_tool_calls and first.additional_kwargs)
        self.assertFalse(fixed[0].invalid_tool_calls or fixed[0].additional_kwargs)
        self.assertEqual([m.tool_call_id for m in fixed[1:3]], ["a", "b"])
        self.assertEqual(fixed[1].status, "error")
        self.assertIs(fixed[2], reply)
        self.assertIs(fixed[3], question)

    def job(self):
        run_id = db.start_task_run(self.tid, str(self.root), "示例")
        runtime = SimpleNamespace(context=SimpleNamespace(task_id=self.tid, run_id=run_id),
                                  tool_call_id="job")
        return Job(runtime, ["demo"])

    def test_extend_and_stop(self):
        job = self.job()
        with ThreadPoolExecutor() as pool:
            future = pool.submit(job.launch, [sys.executable, "-c", "import time;print(123);time.sleep(8)"],
                                 cwd=self.root, env=os.environ, timeout=5)
            end = time.monotonic()+4
            while time.monotonic() < end:
                active = active_jobs(self.tid)
                if active and "123" in active[0]["tail"]:
                    break
                time.sleep(.05)
            self.assertIn("123", active[0]["tail"])
            control(self.tid, job.id, "extend", 40)
            self.assertEqual(active_jobs(self.tid)[0]["deadline"], active[0]["deadline"]+40)
            control(self.tid, job.id, "stop")
            future.result(timeout=4)
        self.assertEqual(job.status, "cancelled")
        self.assertFalse(active_jobs(self.tid))
        with self.assertRaises(ValueError):
            control(self.tid, job.id, "stop")

    def test_timeout_preserves_log(self):
        job = self.job()
        result = job.launch([sys.executable, "-c", "import time; print('step'); time.sleep(5)"],
                            cwd=self.root, env=os.environ, timeout=1)
        self.assertEqual(job.status, "timed_out")
        self.assertIn("step", result.stdout)

    def test_wait_wakes_once_per_deadline_and_can_extend(self):
        from app.tools.parallel import wait_job, extend_job
        job = self.job()
        job.register()
        ctx = SimpleNamespace(task_id=self.tid, run_id=job.run)
        runtime = SimpleNamespace(context=ctx)
        with connection(write=True) as conn:
            now = time.time()
            conn.execute("""UPDATE jobs SET started=?,deadline=?,status='running' WHERE id=?""",
                         (now-3300, now+300, job.id))
        warning = wait_job.func(job.id, runtime, seconds=1)
        self.assertEqual(warning["wake_reason"], "deadline_near")
        self.assertEqual(warning["status"], "running")
        self.assertEqual(wait_job.func(job.id, runtime, 0)["wake_reason"], "wait_elapsed")
        extend_job.func(job.id, 3600, runtime)
        self.assertFalse(wait_job.func(job.id, runtime, 0)["deadline_near"])
        with connection(write=True) as conn:
            conn.execute("UPDATE jobs SET deadline=? WHERE id=?", (time.time()+300, job.id))
        self.assertEqual(wait_job.func(job.id, runtime, 1)["wake_reason"], "deadline_near")

    def test_timeout_is_recoverable_but_not_blindly_replayed(self):
        from app.execution.jobs import recovery_context, job_info
        from app.tools.builtin.shell import _command_timeout
        with patch.dict(os.environ, {"REPOCODER_COMMAND_TIMEOUT_SECONDS":""}):
            self.assertEqual(_command_timeout(None), 14400)
            self.assertEqual(_command_timeout(259200), 259200)
            with self.assertRaises(ValueError):
                _command_timeout(259201)
        job = self.job()
        result = job.execute(lambda *_: dict(exit_code=None, timed_out=True, stdout="saved"),
                             self.root, ["demo"], 600)
        self.assertIn("断点", result["recovery"])
        self.assertNotIn("command_key", job_info(self.tid, job.id))
        with connection(write=True) as conn:
            conn.execute("UPDATE jobs SET started=finished-600 WHERE id=?", (job.id,))
        new_job = self.job()
        self.assertEqual(recovery_context(self.tid, new_job.run)[0]["status"], "timed_out")
        with self.assertRaisesRegex(ValueError, "断点"):
            new_job.check_retry("")
        new_job.check_retry("已核对恢复路径，程序会读取上次进度")

    def test_model_timeout_keeps_async_work_and_resume_uses_result(self):
        from app.execution.jobs import JobStopped
        model = Mock()
        model.bind_tools.return_value = model
        model.invoke.side_effect = [
            AIMessage(content="", tool_calls=[{"name":"run_command","args":{
                "argv":["demo"], "yield_time_ms":0},"id":"demo-job"}]),
            TimeoutError("model unavailable"),
            AIMessage(content="[[pause]]\n核对完成"),
        ]

        def demo(argv, cwd, timeout, **kwargs):
            return current_job.get().launch([sys.executable,"-c","import time;time.sleep(.4);print(123)"],
                                             cwd=cwd, timeout=timeout, env=os.environ)
        with patch.object(model_node,"base_model",model), \
             patch.object(review, "review_model", Mock(invoke=Mock(side_effect=AssertionError("unexpected review")))), \
             patch("app.tools.builtin.shell.run_process", side_effect=demo) as run:
            with self.assertRaisesRegex(JobStopped, "模型请求超时"):
                runner.run_task_turn(self.tid)
            self.assertEqual(db.get_task(self.tid)["status"], "paused")
            self.assertEqual(rows("SELECT status FROM jobs")[0]["status"], "completed")
            self.assertEqual(rows("SELECT status FROM model_calls ORDER BY id DESC")[0]["status"], "timed_out")
            self.assertEqual(runner.run_task_turn(self.tid), "核对完成")
            self.assertIn("超时恢复记录", model.invoke.call_args.args[0][0].content)
            self.assertEqual(run.call_count, 1)

    def test_resume_only_retries_timed_out_review(self):
        from app.execution.jobs import JobStopped
        model = Mock()
        model.bind_tools.return_value = model
        model.invoke.return_value = AIMessage(content="已完成检查")
        reviewer = Mock()
        reviewer.invoke.side_effect = [TimeoutError("review"), review.ReviewResult(
            decision="blocked", blocker="缺数据", checks=[], next_action="", progress_summary="已检查")]
        with patch.object(model_node, "base_model", model), patch.object(review, "review_model", reviewer):
            with self.assertRaisesRegex(JobStopped, "模型请求超时"):
                runner.run_task_turn(self.tid)
            self.assertEqual(runner.run_task_turn(self.tid), "已完成检查")
            self.assertEqual(model.invoke.call_count, 1)
            self.assertEqual(reviewer.invoke.call_count, 2)
            self.assertEqual(db.get_task(self.tid)["status"], "blocked")

    def test_upgrade_preserves_existing_task_and_old_writer(self):
        old = self.root / "v0.db"
        with sqlite3.connect(old) as conn:
            conn.executescript("""
                CREATE TABLE tasks(id INTEGER PRIMARY KEY,repo_path TEXT,objective TEXT,
                  status TEXT,max_model_calls INTEGER,model_calls_used INTEGER,progress_summary TEXT,
                  created_at TEXT,updated_at TEXT,acceptance_criteria TEXT DEFAULT '[]');
                INSERT INTO tasks VALUES(2,'repo','test','active',300,12,'','','','[]');
                CREATE TABLE runs(id INTEGER PRIMARY KEY,task_id INTEGER,repo_path TEXT,question TEXT,
                  answer TEXT,status TEXT,model_calls INTEGER,error TEXT,created_at TEXT,finished_at TEXT);
                INSERT INTO runs(id,task_id,status) VALUES(8,2,'running');
            """)
        conn.close()
        with patch.object(db, "DB_PATH", old):
            db.init_db()
            db.init_db()
            self.assertEqual(len(rows("SELECT id FROM agents WHERE task_id=2")), 2)
            self.assertEqual(db.get_task(2)["max_model_calls"], 300)
            self.assertEqual(run_history(2)[0]["id"], 8)
            self.assertEqual(run_history(2)[0]["role"], "executor")
            rid = db.start_run("repo", "test", 2)
            self.assertEqual(run_history(2)[-1]["id"], rid)

    def test_stop_is_checkpointed_and_not_replayed(self):
        model = Mock()
        model.bind_tools.return_value = model
        model.invoke.side_effect = [
            AIMessage(content="", tool_calls=[{"name":"run_command","args":{"argv":["demo"]},"id":"example"}]),
            AIMessage(content="恢复")
        ]
        result = review.ReviewResult(decision="blocked", progress_summary="已停止", blocker="用户要求",
                                     checks=[], next_action="")
        def demo(argv, cwd, timeout, **kwargs):
            return current_job.get().launch([sys.executable,"-c","import time;time.sleep(7)"],
                                             cwd=cwd, timeout=timeout, env=os.environ)
        with patch.object(model_node,"base_model",model), patch("app.tools.builtin.shell.run_process",side_effect=demo) as run, \
             patch.object(review,"review_model",Mock(invoke=Mock(return_value=result))), ThreadPoolExecutor() as pool, \
             TestClient(create_app(detached=True), base_url="http://localhost",
                        headers={"X-RepoCoder-Workbench":"1"}) as client:
            future = pool.submit(runner.run_task_turn, self.tid)
            end = time.monotonic()+4
            while time.monotonic() < end:
                jobs = active_jobs(self.tid)
                if jobs and jobs[0]["status"] == "running":
                    response = client.post(f"/api/tasks/{self.tid}/stop", json={})
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertTrue(client.get(f"/api/tasks/{self.tid}").json()["monitor"]["stopping"])
                    break
                time.sleep(.05)
            with self.assertRaisesRegex(RuntimeError,"用户已停止"):
                future.result(timeout=6)
            self.assertEqual(model.invoke.call_count, 1)
            self.assertEqual(run_history(self.tid)[0]["status"], "paused")
            self.assertEqual(db.get_tool_calls(run_history(self.tid)[0]["id"])[0]["status"],"cancelled")
            self.assertEqual(runner.run_task_turn(self.tid), "恢复")
            self.assertEqual(run.call_count, 1)

    def test_stop_during_model_call_prevents_next_tool(self):
        entered, release = Event(), Event()
        model = Mock()
        model.bind_tools.return_value = model

        def respond(_):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("model test timed out")
            return AIMessage(content="", tool_calls=[{
                "name": "run_command", "args": {"argv": ["unused"]}, "id": "next-tool"}])

        model.invoke.side_effect = respond
        with patch.object(model_node, "base_model", model), ThreadPoolExecutor() as pool, \
             TestClient(create_app(detached=True), base_url="http://localhost",
                        headers={"X-RepoCoder-Workbench":"1"}) as client:
            future = pool.submit(runner.run_task_turn, self.tid)
            self.assertTrue(entered.wait(5))
            response = client.post(f"/api/tasks/{self.tid}/stop", json={})
            self.assertEqual(response.status_code, 200, response.text)
            release.set()
            with self.assertRaisesRegex(RuntimeError, "用户已停止"):
                future.result(timeout=5)
        self.assertEqual(run_history(self.tid)[-1]["status"], "paused")
        self.assertFalse(db.get_tool_calls(run_history(self.tid)[-1]["id"]))

    def test_launch_in_isolated_profile(self):
        profile = self.root / "profile"
        data = profile / "RepoCoder" / "data"
        data.mkdir(parents=True)
        with patch.dict(os.environ, LOCALAPPDATA=str(profile)), \
                patch.object(db, "DB_PATH", data/"repocoder.db"), \
                patch.object(runner, "CHECKPOINT_DB", data/"checkpoints.db"):
            tid = db.create_task(str(self.root), "无需调用模型", 3)
            db.update_task_usage(tid, 3)
            background.launch(tid)
            end = time.monotonic()+30
            while time.monotonic() < end and background.busy(tid):
                time.sleep(.1)
            events = rows("SELECT detail FROM events")
            self.assertTrue(events)
            self.assertIn("预算", events[0]["detail"])
