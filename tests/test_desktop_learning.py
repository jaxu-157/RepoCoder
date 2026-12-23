import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock,patch

from langchain.messages import HumanMessage,ToolMessage

from app.computer import apps, skills, manuals, readback, context
from app.persistence import db


class LearningTests(TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(db,"DB_PATH",tmp/"local.db"))
        self.key = (7,(13,"Notepad"))
        self.tabs = [{"name":"private","role":"TabItemControl","ref":"s"}]

    def test_new_tab_cross_run(self):
        learner = skills.Learning()
        learner.observed(self.key,self.tabs,{},None)
        learner.sent([SimpleNamespace(kind="keys",keys=["ctrl","n"],ref=None)],self.tabs)
        self.assertFalse(skills.directory().exists())
        new = self.tabs+[dict(name="无标题. 未修改。",role="TabItemControl",ref="new",selected=True)]
        result = {}
        learner.observed(self.key,new,result,None)
        self.assertTrue(result["skill_check"]["observed"])
        body = next(skills.directory().rglob("SKILL.md"))
        self.assertNotIn("private",body.read_text("utf8"))
        body.write_text("UNTRUSTED","utf8")
        fresh = {}
        skills.Learning().observed((9,(25,"Notepad")),new,fresh,None)
        self.assertIn("Ctrl+N",fresh["guide"][0])
        self.assertNotIn("UNTRUSTED",str(fresh))
        skills.record("notepad","tabs","new-tab-key",False)
        self.assertNotIn("new-tab-key",skills.lookup("notepad","tabs")["steps"])

    def test_no_cross_window(self):
        l = skills.Learning()
        l.observed(self.key,self.tabs,{},None)
        l.sent([SimpleNamespace(kind="text",text="private\nsecret",ref=None)],self.tabs)
        l.observed((8,self.key[1]),[],{"readback":{"unconfirmed":[]}},["private","secret"])
        self.assertFalse(skills.directory().exists())

    def test_recipe_revision(self):
        with self.assertRaises(ValueError):
            skills.lookup("notepad","tabs",["untrusted"],"create")
        a = skills.lookup("记事本","tabs",["table"],"create")
        b = skills.lookup("notepad","tabs",["new-tab","table"],"update")
        self.assertEqual(b["revision"],a["revision"]+1)

    def test_docs_policy(self):
        with patch.dict(os.environ):
            os.environ.pop("REPOCODER_DESKTOP_DOCS", None)
            self.assertTrue(manuals.permitted("查官方资料"))
            self.assertFalse(manuals.permitted("禁止联网"))
            self.assertFalse(manuals.permitted("仅通过桌面操作记事本"))
            os.environ["REPOCODER_DESKTOP_DOCS"] = "0"
            self.assertFalse(manuals.permitted("查官方资料"))
        with patch.dict(os.environ,REPOCODER_DESKTOP_DOCS="1"):
            self.assertFalse(manuals.permitted("仅通过桌面操作记事本"))
            self.assertFalse(manuals.permitted("不要联网"))
            self.assertTrue(manuals.permitted("查官方资料"))
        with patch.object(manuals,"fetch") as fetch:
            self.assertFalse(manuals.manual("计算器")["online"])
            with self.assertRaises(ValueError):
                manuals.manual("notepad","sensitive text",online=True)
            fetch.assert_not_called()

    def test_stalled(self):
        msgs = [ToolMessage(name="mcp_desktop_act",status="error",content="fail",tool_call_id="x"),
                ToolMessage(name="read_artifact",content="...",tool_call_id="y")]
        self.assertEqual(readback.stalled(msgs*2),1)
        self.assertEqual(readback.stalled(msgs*5),2)
        self.assertEqual(readback.stalled(msgs*5+[HumanMessage(content="continue")]),0)
        self.assertTrue(context.only_desktop("请通过桌面操作完成任务\n禁止使用 Python、命令行"))

    def test_stable_launch(self):
        n,d = Mock(),Mock()
        n.identity.return_value = (4,"Calculator")
        w = dict(id=1,title="计算器",active=True)
        n.windows.side_effect = [[],[w,dict(w,id=2)],[w],[w],[w]]
        with patch.object(apps,"activate",return_value="计算器") as start, patch.object(
                apps,"perf_counter",side_effect=[0,.1,.2,.3,.41]):
            self.assertEqual(apps.open_app(n,d,"计算器",1,launch=True)["windows"],[w])
            start.assert_called_once()

    def test_menu_owner_chain(self):
        if os.name!="nt":
            self.skipTest("Windows")
        from app.computer import windows
        with patch.object(windows,"user") as u,patch.object(windows,"identity") as identity:
            u.GetWindow.return_value = 1
            u.IsWindowVisible.return_value = 1
            identity.side_effect = lambda h:(7,"#32768" if h==2 else "Notepad")
            self.assertTrue(windows.owned_menu(1,2))
            identity.side_effect = lambda h:(h,"#32768")
            self.assertFalse(windows.owned_menu(1,2))
