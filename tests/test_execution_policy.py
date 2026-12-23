import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from types import SimpleNamespace
from langchain_core.messages import HumanMessage, AIMessage, ToolMessage

from app.agent import model_node
from app.agent.context import WorkspaceContext
from app.agent.context.window import model_view
from app.agent.workflow import strategy, review
from app.agent.workflow.relevance import retrieve
from app.agent.workflow.stages import DesktopStages
from app.computer import experience
from app.computer.resources import Resources
from app.tools.dynamic import promotion, reuse, store
from app.tools.discovery import select
from app.tools.registry import tools_for_context
from app.persistence import db


def reply(text, status="error"):
    return [AIMessage(content="",tool_calls=[dict(name="read_file",args={"relative_path":"missing.py"},id="test")]),
            ToolMessage(content=text,name="read_file",tool_call_id="test",status=status)]


def observation(i,hwnd,text):
    return dict(tool_name="mcp_desktop_observe",status="success",arguments={"mode":"ocr"},
                tool_call_id=f"id{i}",result=json.dumps(dict(hwnd=hwnd,frame=str(i),ocr=[dict(text=s) for s in text])))


class Policies(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(db,"DB_PATH",self.tmp/"test.db"))
        self.enterContext(patch.object(store,"TOOL_ROOT",self.tmp/"tools"))
        self.enterContext(patch.object(promotion,"SHARED_ROOT",self.tmp/"shared"))

    def test_recovery(self):
        messages = [HumanMessage(content="定位文件"), *reply("FileNotFoundError")]
        state = dict(messages=messages,task_mode=True,model_calls=1)
        model = Mock()
        model.bind_tools.return_value = model
        model.invoke.return_value = AIMessage(content="文件不存在，无法完成")
        runtime = SimpleNamespace(context=WorkspaceContext(self.tmp,task_id=1,objective="定位文件"))
        with patch.object(model_node,"base_model",model):
            result = model_node.call_model(state,runtime)
            self.assertEqual(result["turn_end"],"recovering")
            memory = result["failure_memory"]
            self.assertEqual(memory[0]["kind"],"location")
            self.assertNotIn("missing.py",str(memory))
            self.assertFalse(strategy.remember(memory,reply("ok","success")))
            state.update(messages=reply("操作未获批准"))
            self.assertNotEqual(model_node.call_model(state,runtime)["turn_end"],"recovering")
            state.update(messages=messages,recovery_attempts=strategy.max_recovery_attempts())
            self.assertNotEqual(model_node.call_model(state,runtime)["turn_end"],"recovering")

    def test_citation_phases(self):
        state = dict(messages=[HumanMessage(content="核对文件")],model_calls=1,task_mode=True,citation_phase="read")
        runtime = SimpleNamespace(context=WorkspaceContext(self.tmp,task_id=1,objective="核对文件"))
        model = Mock()
        model.bind_tools.return_value = model
        model.invoke.return_value = reply("ok")[0]
        with patch.object(model_node,"base_model",model):
            result = model_node.call_model(state,runtime)
            self.assertEqual(result.get("citation_phase"),"report")
            state.update(citation_phase="report")
            model.invoke.return_value = AIMessage(content="",tool_calls=[
                dict(name="run_command",args={"argv":["python"]},id="bad")])
            result = model_node.call_model(state,runtime)
            self.assertFalse(result["messages"][-1].tool_calls)
            model.invoke.return_value = AIMessage(content="[[answer]]\ndone")
            self.assertEqual(model_node.call_model(state,runtime)["turn_end"],"")

    def test_source(self):
        rows=[observation(0,1,["header"]),observation(1,1,["Release 3.19.2","Nov. 1, 2030"]),
              observation(2,1,["footer"])]
        rows.extend(observation(i,2,["3.19.2 Nov. 1, 2030"]) for i in range(3,45))
        _, found = retrieve(rows,["查询版本"],"Release 3.19.2 on Nov. 1, 2030",DesktopStages(rows))
        self.assertIn("2030",found["id1"])
        self.assertLessEqual(len(found),18)

    def test_read_only_repair(self):
        state = dict(messages=[AIMessage(content="done")],task_mode=True,model_calls=1,
                     plan=[dict(status="completed")],acceptance_criteria=["check"])
        runtime = SimpleNamespace(context=WorkspaceContext(self.tmp))
        with patch.object(review,"extract_tool_calls",return_value=[observation(0,1,["done"])]),patch.object(
                review,"invoke",return_value=review.ReviewResult(decision="completed")):
            result = review.review_task(state,runtime)
            self.assertEqual(result["decision"],"continue")
            self.assertEqual(result["citation_retries"],1)
            self.assertEqual(review.review_task({**state,**result},runtime)["decision"],"waiting")

    def test_replay_scope(self):
        from app.agent.workflow.recovery import uncertain_retry
        history = []
        def add(name,args,body,interrupted=False):
            ref = str(len(history))
            history.extend([AIMessage(content="",tool_calls=[dict(id=ref,name=name,args=args)]),
                            ToolMessage(name=name,content=body,tool_call_id=ref,
                                status="error" if interrupted else "success",
                                additional_kwargs={"uncertain_write":interrupted})])
        add("mcp_desktop_observe",{},observation(0,1,["input"])["result"])
        add("mcp_desktop_act",{"frame":"0"},"unknown",True)
        retry = [{"name":"mcp_desktop_act","args":{"frame":"new"}}]
        add("mcp_desktop_observe",{},observation(1,2,["other"])["result"])
        self.assertTrue(uncertain_retry(history,retry))
        add("mcp_desktop_observe",{},observation(2,1,["input"])["result"])
        self.assertFalse(uncertain_retry(history,retry))
        args = dict(directory_id=2,relative_path="data")
        add("create_reference_file",args,"unknown",True)
        retry = [{"name":"create_reference_file","args":args}]
        add("read_reference_file",dict(args,directory_id=1),"other")
        self.assertTrue(uncertain_retry(history,retry))
        add("read_reference_file",args,"current")
        self.assertFalse(uncertain_retry(history,retry))

    def test_web_document(self):
        from app.agent.workflow.verification import verify
        from app.computer.controls import page_identity
        url = "https://example.org/demo?key=private-example"
        page = page_identity(url)
        self.assertNotIn("private-example",str(page))
        row = observation(0,1,["example"])
        check = SimpleNamespace(passed=True,reason="ok",evidence_ids=["id0"])
        def result(criterion):
            return verify(criterion,check,[row],{"id0"})["status"]
        self.assertEqual(result("打开网页 "+url),"unverified")
        row["arguments"] = {"mode":"uia"}
        row["result"] = json.dumps(dict(frame="a",hwnd=1,page=page,controls=[dict(role="Document",name="Example")]))
        self.assertEqual(result("打开网页 "+url),"passed")
        self.assertEqual(result("打开网页 "+url+"-wrong"),"unverified")
        self.assertEqual(result("用 Playwright 打开网页 "+url),"unverified")
        self.assertEqual(result("打开网页并读取页面快照 "+url),"unverified")

    def test_scroll_direction(self):
        from app.computer.controller import Action
        self.assertEqual(Action(kind="scroll",ticks=6,direction="down").wheel_ticks(),-6)
        self.assertEqual(Action(kind="scroll",ticks=-4).wheel_ticks(),-4)
        self.assertEqual(Action(kind="scroll",ticks=-4,direction="up").wheel_ticks(),4)

    def test_find_widget(self):
        from app.computer.resources import find_bar, find_input, opening
        from app.computer.controller import Action
        self.assertTrue(opening(Action(kind="click",name="打开新的标签页"),[]))
        nodes = [dict(role="EditControl",name="查找",focused=True),
                 dict(role="ButtonControl",name="关闭查找栏")]
        self.assertTrue(find_bar(nodes))
        self.assertFalse(find_bar(nodes[:1]))
        self.assertTrue(find_input(Action(kind="text",text="version")))
        self.assertFalse(find_input(Action(kind="keys",keys=["ctrl","l"])))
        nodes[0]["focused"] = False
        self.assertFalse(find_bar(nodes))

    def test_initial_schema(self):
        from app.tools.plan import initial_schema,update_plan_tool
        tool = initial_schema([update_plan_tool])[0]
        self.assertIn("criteria",tool.tool_call_schema.model_json_schema()["required"])
        self.assertNotIn("criteria",update_plan_tool.tool_call_schema.model_json_schema()["required"])

    def test_scrolling_tab_strip(self):
        r = Resources()
        key = (1,(2,"editor"))
        nodes = [dict(role="TabItemControl",ref=str(i),name="old",selected=i==12) for i in range(1,13)]
        r.pending[key] = set(map(str,range(12)))
        self.assertEqual(r.observe(key,nodes)["selected"],"existing")
        nodes[-1]["name"]="无标题. 未修改。"
        r.pending[key] = set(map(str,range(12)))
        self.assertEqual(r.observe(key,nodes)["selected"],"created")

    def test_tab(self):
        r = Resources()
        old = dict(ref="1",role="TabItemControl",name="old",selected=True)
        new = dict(old,ref="2")
        key = (3,(5,"app"))
        nav = SimpleNamespace(kind="keys",keys=["ctrl","l"],ref=None,name=None)
        r.pending[key]={"1"}
        self.assertEqual(r.observe(key,[old,dict(new,selected=False)])["selected"],"existing")
        with self.assertRaises(ValueError):
            r.preflight(key,[old],[nav],"Browser")
        r.pending[key]={"1"}
        nodes = [dict(old,selected=False),new]
        self.assertEqual(r.observe(key,nodes)["selected"],"created")
        self.assertFalse(r.preflight(key,nodes,[nav],"Browser"))
        with self.assertRaises(ValueError):
            r.preflight(key,nodes,[nav],"RepoCoder 工作台")

    def test_skill(self):
        a = observation(0,1,["private-xyz"])
        b = dict(tool_name="mcp_desktop_act",status="success",tool_call_id="id1",
                 arguments={"frame":"0","clicks":["private-xyz"]},result='{"executed":1}')
        rows = [a,b,observation(2,1,["done"])]
        experience.learn("网页",rows,set())
        self.assertEqual(experience.listing(),[])
        experience.learn("网页",rows,{"id2"})
        self.assertIn("批量",experience.advice("网站"))
        self.assertNotIn("private-xyz",str(experience.listing()))
        self.assertEqual(experience.advice("文档"),"")

    def test_old_views_only(self):
        messages = [ToolMessage(content=observation(i,1,["same"*50])["result"],name="mcp_desktop_observe",
                                tool_call_id=str(i)) for i in range(12)]
        view = model_view(messages)
        self.assertIn("差异",view[2].content)
        self.assertIn("frame",messages[2].content)
        self.assertIn("frame",view[-1].content)

    def test_discovery(self):
        tools = tools_for_context(WorkspaceContext(self.tmp,task_id=1))
        initial = select(tools,"修复测试",[])
        self.assertNotIn("read_docx",[t.name for t in initial])
        msg = AIMessage(content="",tool_calls=[dict(name="discover_tools",args={"query":"documents"},id="a")])
        self.assertIn("read_docx",[t.name for t in select(tools,"修复测试",[msg])])

    def test_workflow_experience(self):
        rows = [dict(tool_name=name,arguments={},result="ok",tool_call_id=name,status="success")
                for name in ("code_search","read_file")]
        experience.learn("查询代码",rows,{"read_file"})
        self.assertIn("搜索",experience.advice("函数",workspace=True))
        self.assertNotIn("搜索",experience.advice("桌面"))

    def test_sharing(self):
        params = dict(type="object",properties={"value":{"type":"string"}},required=["value"])
        cases = [{"args":{"value":v},"expected":v.strip()} for v in [" ab","cd "]]
        review_data = dict(parameters=params,tests=cases,source='def run(args):\n    return args["value"].strip()')
        self.assertIsNone(reuse.transform(dict(review_data,source='def run(args):\n    return open(args["value"])')))
        with patch.object(promotion,"review_task_tool",return_value=review_data),patch.object(
                store,"run_tool_in_subprocess",return_value=["ab","cd"]) as worker:
            name = reuse.publish(1,"convert")
            self.assertEqual(worker.call_args.kwargs["permission_mode"],"ask")
            self.assertEqual(promotion.shared_tool_specs()[0]["name"],name)
            self.assertFalse((promotion.SHARED_ROOT/name/"tests.json").exists())
            promotion.set_enabled(name,False)
            self.assertEqual(promotion.shared_tool_specs(),[])
            promotion.set_enabled(name,True)
            (promotion.SHARED_ROOT/name/"tool.py").write_text("changed")
            self.assertEqual(promotion.shared_tool_specs(),[])
