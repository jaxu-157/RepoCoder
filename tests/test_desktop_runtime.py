"""Mock input and capture. Exercise real MCP transport, SQLite and the child worker."""
import json
import os
import time
import unittest
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from langchain.messages import AIMessage, ToolMessage
from app.agent.context.window import model_view
from app.computer.held import HeldKeys
from app.computer.context import only_desktop
from app.computer.background import Background
from tests.test_desktop_control import calculator


class FastLoop(unittest.TestCase):
    def test_help_preserves_frame(self):
        view = ToolMessage(name="mcp_desktop_observe",tool_call_id="o",content='{"frame":"fresh"}')
        call = AIMessage(content="",tool_calls=[dict(name="mcp_desktop_window",id="w",args={"action":"manual"})])
        help_result = ToolMessage(name="mcp_desktop_window",tool_call_id="w",content="help")
        self.assertIn("fresh",model_view([view,call,help_result])[0].content)
        call.tool_calls[0]["args"]["action"]="focus"
        self.assertNotIn("fresh",model_view([view,call,help_result])[0].content)

    def test_stage_recovery(self):
        from app.computer.stages import advice
        def view(text,missing=None):
            data = dict(hwnd=99,ocr=[dict(text=text,score=.98)])
            if missing:
                data["readback"]=dict(matched=[1],unconfirmed=missing)
            return ToolMessage(name="mcp_desktop_observe",tool_call_id="x",content=json.dumps(data))
        def action(keys):
            return AIMessage(content="",tool_calls=[dict(id="t",name="mcp_desktop_act",
                args={"actions":[{"kind":"keys","keys":keys}]})])
        self.assertIn("一个字符",advice([view("abc"),action(["Ctrl+Z"]),view("ab")]))
        self.assertIn("保留其余内容",advice([view("a",[2])]))
        self.assertIn("重建",advice([view("a",[2,3])]))
        self.assertIn("单步",advice([action(["tab"]),view("a"),action(["tab"])]))

    def test_exact_apps_only(self):
        from contextlib import nullcontext
        from app.computer import apps
        item = Mock(Name="计算器")
        with patch.object(apps,"catalog",return_value=nullcontext([item])):
            with self.assertRaises(ValueError):
                apps.activate("calc.exe /example",lambda:None)
            item.InvokeVerb.assert_not_called()
            self.assertEqual(apps.activate("Calculator",lambda:None),"计算器")
            item.InvokeVerb.assert_called_once_with()

    def test_watchdog_and_direction(self):
        released = Event()
        calls = []
        def send(code, up=False):
            calls.append((code,up))
            if code == 2 and up:
                released.set()

        with HeldKeys(send,lambda:None,lambda:False) as held:
            held.hold([1],300)
            held.hold([1],300)
            held.hold([2],30)
            self.assertTrue(released.wait(1))
        self.assertEqual(calls,[(1,False),(1,True),(2,False),(2,True)])

    def test_interrupt_without_frame(self):
        release, stop = Event(), Event()
        with HeldKeys(lambda key,up=False:release.set() if up else None,lambda:None,stop.is_set) as held:
            held.hold([1],300)
            stop.set()
            self.assertTrue(release.wait(.2))

    def test_event_filter(self):
        b = Background()
        b.id, b.state = "x","running"
        b.emit("tracking")
        start = time.monotonic()
        b.command("x","wait",0,.05,None,True)
        self.assertGreaterEqual(time.monotonic()-start,.04)
        b.emit("lost")
        self.assertEqual(b.command("x","wait",1,.3,None,True)["events"][0]["kind"],"lost")

    def test_view(self):
        data = dict(controls=[*calculator(),dict(name="显示为 579",role="TextControl")],frame="stale")
        msg = ToolMessage(name="mcp_desktop_observe",tool_call_id="first",
                          content=[dict(type="text",text=json.dumps(data,ensure_ascii=False))])
        newer = ToolMessage(name=msg.name,tool_call_id="next",content='{"frame":"new"}')
        old, new = model_view([msg,newer])
        self.assertIn("579",old.content)
        self.assertNotIn("stale",old.content)
        self.assertIn("new",new.content)
        self.assertIn("stale",msg.content[0]["text"])
        self.assertTrue(only_desktop("请仅通过桌面操作 Windows 计算器"))
        self.assertFalse(only_desktop("边跑测试边操作计算器"))

    def test_worker_restart(self):
        from app.computer.controls import Worker, inspect
        from queue import Empty
        worker = Worker()
        with patch.object(worker,"query",side_effect=[Empty(), []]), patch.object(worker,"close") as close:
            with self.assertRaises(RuntimeError):
                inspect(1,[0,0,100,100], worker=worker)
            close.assert_called_once()
            self.assertEqual(inspect(1,[0,0,100,100],worker=worker),[])


@unittest.skipUnless(os.name=="nt" and find_spec("fastmcp") and find_spec("PIL"),"desktop extras")
class Delegation(unittest.TestCase):
    def setUp(self):
        from app.persistence import db
        from PIL import Image
        from app.agent.context import WorkspaceContext
        from app.integrations.mcp import with_desktop, MCPCatalog, mcp_run, active_desktop
        tmp = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(db,"DB_PATH",tmp/"test.db"))
        self.enterContext(patch.dict(os.environ, REPOCODER_COMPUTER_USE="1"))
        self.enterContext(patch("app.computer.controller.controls.inspect",return_value=calculator()+[
            dict(name="显示为 579",role="TextControl",ref="result",enabled=True,box=[1,1,3,5])]))
        n = self.native = self.enterContext(patch("app.computer.controller.native"))
        n.foreground.return_value = 7
        n.bounds.return_value = (0,0,120,50)
        n.identity.return_value = (98,"Calculator")
        n.emergency.return_value = False
        n.dpi.return_value = 96
        n.physical_input.return_value.__enter__.return_value.return_value = False
        n.capture.return_value = Image.new("RGB",(120,50),"black")
        n.source.return_value.__enter__.return_value = n.capture
        tid = db.create_task(str(tmp),"test",30)
        rid = db.start_task_run(tid,str(tmp),"desktop")
        ctx = WorkspaceContext(tmp, task_id=tid,run_id=rid,permission_mode="full")
        self.enterContext(mcp_run())
        catalog = with_desktop(MCPCatalog((),{},""),ctx)
        self.ctx = replace(ctx,mcp_tools=catalog.tools,mcp_policies=catalog.policies)
        self.desk = active_desktop()

    def test_monitor_grace_and_cutoff(self):
        desk = self.desk
        with patch("app.computer.controller.monotonic",return_value=10):
            desk.monitor_tick = 8.5
            with self.assertRaisesRegex(RuntimeError,"心跳延迟"):
                desk.guard_control()
            self.assertFalse(desk.stop.is_set())
            self.assertTrue(desk.needs_observation)
            desk.monitor_tick = 10
            desk.guard_control()
            with self.assertRaisesRegex(ValueError,"失效"):
                desk.begin("previous")
            desk.monitor_tick = 4
            with self.assertRaisesRegex(RuntimeError,"monitor_stalled"):
                desk.guard_control()
            self.assertTrue(desk.stop.is_set())

    def test_recovery_invalidates_batch(self):
        desk = self.desk
        frame = desk.observe("uia")["frame"]
        def gap(flags):
            if flags == 2:
                desk.monitor_gaps += 1
                desk.needs_observation = True
        self.native.mouse.side_effect = gap
        with self.assertRaisesRegex(RuntimeError,"监听曾延迟"):
            desk.act(frame,clicks=["1","2"])
        self.assertFalse(desk.stop.is_set())
        self.assertEqual(self.native.mouse.call_count,2)
        self.assertTrue(desk.observe("uia")["controls"])
        self.assertFalse(desk.needs_observation)

    def test_open_reuse_and_wait(self):
        n,d = self.native,self.desk
        found = [{"id":7,"title":"Calculator","active":True}]
        n.windows.side_effect = [[],[],found] + [found]*15
        with patch("app.computer.apps.activate",return_value="计算器") as start:
            self.assertEqual(d.window("launch",app="计算器")["windows"],found)
            self.assertEqual(d.window("launch",app="计算器")["status"],"existing")
            self.assertEqual(d.window("wait",app="计算器")["status"],"found")
            start.assert_called_once()
        n.windows.side_effect = None
        n.windows.return_value = []
        self.assertEqual(d.window("wait",app="计算器",timeout=.1)["status"],"timeout")

    def test_close_preserves_dialog(self):
        n,d = self.native,self.desk
        frame = d.observe("uia")["frame"]
        with self.assertRaises(ValueError):
            d.window("close",hwnd=8,frame=frame)
        with self.assertRaisesRegex(ValueError,"归属"):
            d.window("close",hwnd=7,frame=frame)
        n.request_close.assert_not_called()
        d.resources.created_windows.add((7,n.identity(7)))
        n.request_close.side_effect = lambda *args:setattr(n.foreground,"return_value",9)
        self.assertEqual(d.window("close",hwnd=7,frame=frame)["status"],"needs_observation")
        self.assertTrue(d.pending_readback)
        n.keyboard.assert_not_called()

    def test_start_menu(self):
        n,d = self.native,self.desk
        n.keycode.return_value = 91
        d.window("start_menu")
        self.assertEqual(n.keyboard.call_count,2)
        n.keyboard.assert_called_with(91,True)

    def test_direct_desktop_profile(self):
        from app.agent import model_node
        from types import SimpleNamespace
        from langchain.messages import HumanMessage
        request = "请仅通过桌面操作计算器"
        ctx = replace(self.ctx, objective=request)
        model = Mock()
        model.bind_tools.return_value = model
        model.invoke.return_value = AIMessage(content="done")
        with patch.object(model_node,"base_model",model):
            model_node.call_model({"messages":[HumanMessage(content=request)],"model_calls":0},
                                  SimpleNamespace(context=ctx))
        self.assertEqual({t.name for t in model.bind_tools.call_args.args[0]},
                         {"mcp_desktop_observe","mcp_desktop_act","mcp_desktop_window","update_plan"})

    def test_notepad_skill_after_readback(self):
        from app.computer.controller import Action
        from app.computer.skills import directory
        self.native.identity.return_value = (98,"Notepad")
        self.native.menus.return_value = []
        self.native.hit.return_value = 7
        nodes = [
            dict(role="TabItemControl",ref="original",name="private",enabled=True,box=[0,0,30,25]),
            dict(role="ButtonControl",ref="create",name="添加新标签页",enabled=True,box=[40,0,60,25])]
        d = self.desk
        with patch("app.computer.controller.controls.inspect",return_value=nodes):
            frame = d.observe("uia")
            self.assertEqual(frame["new_tab_ref"],"u2")
            d.act(frame["frame"],actions=[Action(kind="click",ref=frame["new_tab_ref"])])
            self.assertFalse(directory().exists())
            nodes.append(dict(role="TabItemControl",ref="new",name="无标题",enabled=True,
                              selected=True,box=[60,0,90,25]))
            self.assertTrue(d.observe("uia")["skill_check"]["observed"])
            self.assertIn("new-tab-button",d.window("guide",app="记事本")["steps"])
            with self.assertRaises(ValueError):
                d.act(frame["frame"],clicks=["1"])

    def test_button_alias_and_document(self):
        from app.computer.controller import Action
        from app.computer.stages import Entry
        d = self.desk
        nodes = [dict(role="ButtonControl",ref="btn",enabled=True,box=[0,0,20,25],name="Add"),
                 dict(role="DocumentControl",ref="doc",enabled=True,box=[25,0,100,40],name="Editor",focused=True)]
        with patch("app.computer.controller.controls.inspect",return_value=nodes):
            frame = lambda:d.observe("uia")["frame"]
            d.act(frame(),clicks=["u1"])
            d.act(frame(),actions=[Action(kind="click",ref="u1",name="Add",role="Button")])
            self.native.mouse.reset_mock()
            with self.assertRaises(ValueError):
                d.act(frame(),actions=[Action(kind="click",ref="u2",name="Add")])
            doc = Entry(ref="u2",text="one\ntwo")
            self.assertEqual(d.act(frame(),fields=[doc])["executed"],1)
            self.native.mouse.assert_not_called()
            self.native.keyboard.reset_mock()
            nodes[1]["focused"]=False
            with self.assertRaises(ValueError):
                d.act(frame(),fields=[doc])
            nodes[1]["role"]="EditControl"
            with self.assertRaises(ValueError):
                d.act(frame(),fields=[doc])
            self.native.keyboard.assert_not_called()

    def test_form_batch_focus(self):
        from app.computer.stages import Entry
        nodes = [dict(role="EditControl",name=str(i),ref=f"field{i}",enabled=True,
                      focused=True,box=[i*30,0,i*30+20,25]) for i in range(3)]
        d = self.desk
        with patch("app.computer.controller.controls.inspect",return_value=nodes):
            fields = [Entry(ref="u1",text="a"),Entry(ref="u2",text="b"),Entry(ref="u3",text="c")]
            result = d.act(d.observe("uia")["frame"],fields=fields)
            self.assertEqual(result["executed"],6)
            self.assertFalse(result["verified"])
            self.native.keyboard.reset_mock()
            nodes[1]["focused"]=False
            with self.assertRaisesRegex(RuntimeError,"焦点"):
                d.act(d.observe("uia")["frame"],fields=fields)
            self.assertEqual(self.native.keyboard.call_count,2)
            self.native.mouse.reset_mock()
            with self.assertRaises(ValueError):
                d.act(d.observe("uia")["frame"],fields=fields+[fields[0]])
            self.native.mouse.assert_not_called()

    def test_batch_and_final_check(self):
        d = self.desk
        frame = d.observe("auto",focus_hwnd=7)["frame"]
        reply = d.act(frame,clicks=list("123+456=×78="),read_after=[8])
        self.assertIn("显示为 579",reply["checks"][0]["lines"])
        self.assertTrue(d.pending_readback)
        with self.assertRaises(RuntimeError):
            d.transfer(5)
        d.observe("geometry")
        self.assertTrue(d.pending_readback)
        d.observe("uia")
        self.assertFalse(d.pending_readback)

    def test_child_evidence_and_exclusion(self):
        from app.agent import assistants
        from app.execution.jobs import drain
        from app.agent.workflow.review import include_desktop_delegates, desktop_evidence
        from app.persistence import db
        model = Mock()
        model.bind_tools.return_value = model
        gate, started = Event(), Event()
        def answer(messages):
            if len(messages)==2:
                started.set()
                gate.wait(4)
                return AIMessage(content="",tool_calls=[dict(id="view",name="mcp_desktop_observe",args={"mode":"uia"})])
            return AIMessage(content="观察完毕")

        model.invoke.side_effect = answer
        with patch.object(assistants,"create_model",return_value=model):
            with self.assertRaises(PermissionError):
                assistants.spawn(self.ctx,"read","readonly",4,"computer_use")
            info = assistants.spawn(self.ctx,"read","inherit",4,"computer_use")
            try:
                self.assertTrue(started.wait(3))
                self.assertEqual(self.desk.delegate,info["agent_id"])
                with self.assertRaises(ValueError):
                    assistants.spawn(self.ctx,"second","inherit",4,"computer_use")
            finally:
                gate.set()
                drain(self.ctx.run_id)
        self.assertIsNone(self.desk.delegate)
        record = assistants.child(self.ctx,info["agent_id"])
        self.assertEqual(record["status"],"completed",record)
        self.assertIn("579",record["last_observation"])
        self.assertEqual(len(db.get_approvals(info["run_id"])),1)
        from evaluations.desktop import report
        stats = report(self.ctx.run_id)
        self.assertGreater(stats["events"],0)
        self.assertEqual(stats["desktop"][0]["calls"],1)
        bound = model.bind_tools.call_args.args[0]
        self.assertTrue(len(bound)==6 and all(t.name.startswith("mcp_desktop_") for t in bound))
        wait = dict(tool_name="wait_agent", arguments={"agent_id":info["agent_id"]},
                    tool_call_id="wait",status="success",result=json.dumps(record))
        merged = include_desktop_delegates([wait],self.ctx.run_id)
        self.assertEqual(len(desktop_evidence(merged)),1)
        self.assertEqual(include_desktop_delegates([wait],self.ctx.run_id+1),[wait])
        self.native.mouse.assert_not_called()
