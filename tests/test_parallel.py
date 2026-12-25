import os
import time
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from threading import Event
from unittest.mock import Mock, patch

from langchain.messages import AIMessage

from app.agent import assistants, model_node, supervisor
from app.agent.context import WorkspaceContext
from app.agent.workflow import review
from app.execution import runner
from app.execution.jobs import Job, drain, job_info
from app.integrations.mcp import MCPCatalog
from app.persistence import db
from app.persistence.coordination import control, rows
from app.security.sandbox.resources import command_access, file_writes, resource
from app.tools.builtin import edit
from app.tools.builtin.shell import run_command


def call(name, **args):
    return AIMessage(content="",tool_calls=[dict(name=name,args=args,id=name)])


class ParallelTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.root = folder/"project"
        self.root.mkdir()
        self.enterContext(patch.object(db,"DB_PATH",folder/"run.db"))
        self.enterContext(patch.object(runner,"CHECKPOINT_DB",folder/"checkpoints.db"))
        self.enterContext(patch.object(runner,"load_mcp_catalog",return_value=MCPCatalog((),{},"")))
        self.task = db.create_task(str(self.root),"test",25)

    def test_consumption_stops_before_next_call_and_can_resume(self):
        model = Mock()
        model.bind_tools.return_value = model
        model.invoke.side_effect = [call("search_text", keyword=f"missing{i}") for i in range(12)] + [
            AIMessage(content="[[answer]]\n已收到新线索")]
        with patch.object(model_node, "base_model", model):
            self.assertIn("持续低产出", runner.run_task_turn(self.task))
            self.assertEqual(model.invoke.call_count, 12)
            self.assertEqual(db.get_task(self.task)["status"], "waiting")
            self.assertIn("8 批", model.invoke.call_args_list[8].args[0][0].content)
            self.assertIn("已收到", runner.run_task_turn(self.task, instruction="先解释原因"))

    def test_child_budget_and_stall(self):
        db.increase_task_budget(self.task, 0)
        rid = db.start_task_run(self.task, str(self.root), "delegate")
        ctx = WorkspaceContext(self.root, task_id=self.task, run_id=rid)
        model = Mock()
        model.bind_tools.return_value = model
        model.invoke.side_effect = [call("search", keyword=f"missing{i}") for i in range(12)]
        with patch.object(assistants, "create_model", return_value=model):
            try:
                with self.assertRaises(ValueError):
                    assistants.spawn(ctx, "test", "readonly", assistants.MAX_CHILD_MODEL_CALLS + 1)
                info = assistants.spawn(ctx, "test", "readonly", assistants.MAX_CHILD_MODEL_CALLS)
            finally:
                drain(rid)
        self.assertEqual(info["budget"], assistants.MAX_CHILD_MODEL_CALLS)
        child = assistants.child(ctx, info["agent_id"])
        self.assertEqual(child["used"], 12)
        self.assertEqual(child["status"], "paused")
        self.assertIn("持续低产出", child["error"])

    def test_delegate_through_graph_and_supervise(self):
        parent,agent,watch = Mock(),Mock(),Mock()
        for model in (parent,agent,watch):
            model.bind_tools.return_value=model
        agent.invoke.side_effect=[call("files"),AIMessage(content="found it")]
        parent.invoke.side_effect=[call("spawn_agent",task="list files",sandbox="readonly"),
                                   call("wait_agent",agent_id=3),AIMessage(content="checked")]
        watch.invoke.side_effect=[call("files"),AIMessage(content="inspected")]
        verdict=review.ReviewResult(decision="blocked",progress_summary="done",blocker="test",
                                     checks=[],next_action="")
        with patch.object(model_node,"base_model",parent),patch.object(assistants,"create_model",return_value=agent), \
             patch.object(review,"review_model",Mock(invoke=Mock(return_value=verdict))), \
             patch.object(supervisor,"create_model",return_value=watch):
            self.assertEqual(runner.run_task_turn(self.task),"checked")
            self.assertEqual(supervisor.ask(self.task,"check"),"inspected")
        self.assertEqual(db.get_task(self.task)["model_calls_used"],6)
        self.assertEqual(supervisor.snapshot(self.task)["used"],2)
        self.assertEqual(assistants.children(self.task)[0]["result"],"found it")
        self.assertIn("found it",parent.invoke.call_args.args[0][-1].content)
        for m in (watch,agent):
            names = {t.name for t in m.bind_tools.call_args.args[0]}
            self.assertFalse(names & {"write_new","edit_text","spawn_agent","install_dependency"})

    def test_limit_interrupt_and_message(self):
        rid=db.start_task_run(self.task,str(self.root),"delegate")
        ctx=WorkspaceContext(self.root,task_id=self.task,run_id=rid)
        release=Event()
        def respond(messages):
            if len(messages)==2:
                release.wait(5)
                return call("files")
            return AIMessage(content=messages[-1].content)
        model=Mock()
        model.bind_tools.return_value=model
        model.invoke.side_effect=respond
        with patch.object(assistants,"create_model",return_value=model):
            try:
                ids=[assistants.spawn(ctx,"check","inherit",5)["agent_id"] for _ in range(6)]
                with self.assertRaises(ValueError):
                    assistants.spawn(ctx,"seventh","inherit",5)
                assistants.notify_child(ctx,ids[0])
                assistants.notify_child(ctx,ids[1],"new direction")
                with self.assertRaises(ValueError):
                    assistants.child(replace(ctx,run_id=rid+99),ids[1])
            finally:
                release.set()
                drain(rid)
        self.assertEqual(assistants.child(ctx,ids[0])["status"],"paused")
        self.assertIn("new direction",assistants.child(ctx,ids[1])["answer"])

    @unittest.skipUnless(os.name=="nt","Windows AppContainer")
    def test_concurrent_read_only_reuse_and_cancel(self):
        from app.security.sandbox.pool import close_scope
        self.addCleanup(close_scope)
        rid=db.start_task_run(self.task,str(self.root),"jobs")
        def start(key,code,readonly):
            ctx=WorkspaceContext(self.root,task_id=self.task,run_id=rid,readonly=readonly)
            argv=["powershell.exe","-NoProfile","-Command",code]
            job=Job(SimpleNamespace(context=ctx,tool_call_id=key),argv)
            return job.execute(run_command,self.root,argv,50,0 if not readonly else 20000)
        try:
            flag=self.root/"flag.txt"
            a=start("writer",f"Set-Content '{flag}' working -Encoding ASCII\nStart-Sleep 35",False)
            end=time.monotonic()+12
            while not flag.exists() and time.monotonic()<end:
                time.sleep(.1)
            self.assertTrue(flag.exists())
            edit.create_file(self.root, "report.txt", "draft")
            edit.replace_text(self.root, "report.txt", "draft", "ready")
            self.assertEqual((self.root/"report.txt").read_bytes(), b"ready")
            other = self.root/"other.txt"
            start("writer2", f"Set-Content '{other}' ready -Encoding ASCII", False)
            end = time.monotonic() + 8
            while not other.exists() and time.monotonic() < end:
                time.sleep(.1)
            self.assertTrue(other.exists())
            b=start("reader",f"Get-Content '{flag}'\nSet-Content '{self.root}/bad.txt' fail",True)
            self.assertIn("working",b["stdout"])
            self.assertFalse((self.root/"bad.txt").exists())
            self.assertEqual(job_info(self.task,a["job_id"])["status"],"running")
            control(self.task,a["job_id"],"stop")
            self.assertEqual(start("reuse","Write-Output done",True)["exit_code"],0)
            drain(rid)
            self.assertEqual(job_info(self.task,a["job_id"])["status"],"cancelled")
            self.assertEqual(rows("SELECT COUNT(DISTINCT sandbox) n FROM jobs")[0]["n"],2)
        finally:
            drain(rid,cancel=True)

    @unittest.skipUnless(os.name=="nt","Windows AppContainer")
    def test_capacity_and_release(self):
        from contextlib import ExitStack
        from app.security.sandbox import pool, windows
        from app.security.sandbox.resources import scope
        launcher=windows._launcher_path()
        self.addCleanup(pool.close_scope)
        with ExitStack() as stack:
            def lease(name):
                tmp=Path(stack.enter_context(TemporaryDirectory()))
                token=scope.set(name)
                try:
                    return stack.enter_context(pool.acquire(launcher,{self.root:"RX"},tmp,True))
                finally:
                    scope.reset(token)
            first=[lease("one")[0] for _ in range(4)]
            self.assertEqual(len(set(first)),1)
            for name in ["two","three","four"]:
                lease(name)
            def cannot_start(name):
                scratch=Path(stack.enter_context(TemporaryDirectory()))
                with windows._sandbox_lock():
                    self.assertIsNone(pool._admit(launcher,name,{str(self.root):"RX"},True,scratch,True))
            cannot_start("five")
            cannot_start("one")
            lease("two")
            cannot_start("three")

    def test_resource_boundaries(self):
        first, second = self.root/"a", self.root/"b"
        with file_writes(self.root, [first]):
            edit.create_file(self.root, "b", "x")
            with self.assertRaises(TimeoutError), resource("file", first, wait=0):
                pass
        with file_writes(self.root, [second, first, second]) as order:
            self.assertEqual(order, [first, second])
        with command_access(self.root, ["git", "-C", ".", "checkout", "main"]):
            with self.assertRaises(TimeoutError), resource("write", self.root, shared=True, wait=0):
                pass
        with command_access(self.root, ["python", "train.py"]):
            with command_access(self.root, ["git", "status"]):
                with self.assertRaises(TimeoutError), resource("environment", self.root, wait=0):
                    pass
        with command_access(self.root, ["python", "-m", "pip", "install", "example"]):
            with self.assertRaises(TimeoutError), resource("environment", self.root, shared=True, wait=0):
                pass

    def test_batch_detects_external_writer_before_commit(self):
        a, b = self.root/"a", self.root/"b"
        a.write_bytes(b"old\r\n")
        b.write_bytes(b"old")
        edits = [dict(relative_path=name, old_text="old", new_text="new") for name in ("a","b")]
        original = edit._replace_once
        def external_write(*args, **kwargs):
            b.write_bytes(b"external")
            return original(*args, **kwargs)
        with patch.object(edit, "_replace_once", side_effect=external_write):
            with self.assertRaisesRegex(ValueError, "已变化"):
                edit.apply_edits(self.root, edits[::-1])
        self.assertEqual(a.read_bytes(), b"old\r\n")
        self.assertEqual(b.read_bytes(), b"external")
        edits[1]["old_text"] = "external"
        edits.append(dict(relative_path="a", old_text="new", new_text="ok"))
        self.assertEqual(edit.apply_edits(self.root, edits), ["a", "b"])
        self.assertEqual(a.read_bytes(), b"ok\r\n")
        self.assertEqual(b.read_bytes(), b"new")

    def test_async_tool_result_is_collected_before_review(self):
        parent=Mock()
        parent.bind_tools.return_value=parent
        parent.invoke.side_effect=[
            call("run_command",argv=["cmd","/c","echo","hello"],yield_time_ms=0,readonly=True),
            AIMessage(content="premature"),call("wait_job",job_id=1),AIMessage(content="seen")]
        verdict=review.ReviewResult(decision="blocked",progress_summary="done",blocker="test",
                                     checks=[],next_action="")
        with patch.object(model_node,"base_model",parent), \
             patch.object(review,"review_model",Mock(invoke=Mock(return_value=verdict))):
            self.assertEqual(runner.run_task_turn(self.task),"seen")
        self.assertIn("hello",parent.invoke.call_args.args[0][-1].content)
        self.assertEqual(job_info(self.task,1)["status"],"completed")
