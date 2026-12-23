"""Deterministic regression scenarios. Never send inputs to the real desktop."""
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, call
from importlib.util import find_spec

from app.computer import session, targets
from app.computer.takeover import Intent


def calculator():
    nodes = []
    for i, name in enumerate(["一","二","三","四","五","六","七","八","加","乘以","等于"]):
        nodes.append(dict(ref=f"b{i}", role="ButtonControl", name=name, enabled=True,
                          box=[i*10, 10, i*10+10, 20]))
        if i < 8:
            nodes.append(dict(ref=f"t{i}", role="TextControl", parent=f"b{i}",
                              name=str(i+1), enabled=True, box=[i*10, 10, i*10+8, 20]))
    return nodes


class Arbitration(unittest.TestCase):
    def test_physical_input(self):
        stream = Intent()
        stream.mouse((0, 0), move=True, own=True)
        stream.mouse((1, 1), move=True, own=False)
        stream.mouse((4, 0), move=True, own=False)
        self.assertFalse(stream.poll())
        stream.mouse((5, 0), move=True, own=False)
        self.assertEqual(stream.poll(), "pointer_move")
        stream.mouse((5, 0), move=False, own=False)
        self.assertEqual(stream.poll(), "pointer_button_or_wheel")
        stream.keyboard(escape=False, down=True, own=False)
        self.assertEqual(stream.poll(), "keyboard")
        self.assertEqual(stream.jitter, 2)

    def test_double_escape_not_repeat(self):
        s = Intent()
        for own in [True, False]:
            for down in [True, True, False]:
                s.keyboard(escape=True, down=down, own=own)
            self.assertEqual(s.poll(), "" if own else "escape")
        s.keyboard(escape=True, down=True, own=False)
        self.assertEqual(s.poll(), "double_escape")

    def test_ocr_comparison(self):
        from app.computer.readback import compare_lines
        words = [{"text":"1,929","center":[4,80],"score":.96},
                 {"text":"1357×246=333,822","center":[4,20],"score":.99}]
        result = compare_lines(words,["1357 × 246 = 333,822","1,929","1,929","---"])
        self.assertEqual(result["matched"],[1,2])
        self.assertEqual(result["unconfirmed"],[3,4])
        self.assertFalse(result["spacing_checked"])

    def test_readback_scope(self):
        from app.computer.readback import repeated_readback
        from langchain_core.messages import AIMessage, HumanMessage
        def ask(name):
            return AIMessage(content="",tool_calls=[{"name":"mcp_desktop_"+name,"args":{},"id":"id"}])
        messages = [ask("act")]+[ask("observe")]*4
        self.assertTrue(repeated_readback(messages))
        self.assertFalse(repeated_readback(messages[:-1]))
        self.assertFalse(repeated_readback(messages+[HumanMessage(content="新要求")]))

    def test_cross_window_evidence(self):
        from app.agent.workflow.review import desktop_evidence
        records = [dict(tool_name="mcp_desktop_"+kind,tool_call_id=str(i),arguments={},
                        status="success",result='{"ocr":[{"text":"done"}]}')
                   for i,kind in enumerate(["act","observe","observe","act","observe"])]
        self.assertEqual(desktop_evidence(records),["1","4"])
        records.append(dict(records[0],tool_name="mcp_desktop_window",arguments={"action":"focus"}))
        records.extend([dict(records[i%2],tool_call_id=str(i)) for i in range(6,26)])
        self.assertEqual(desktop_evidence(records),["1","4","19","21","23","25"])

    def test_aliases(self):
        nodes = calculator()
        self.assertEqual(len(targets.compact(nodes)), 11)
        self.assertEqual(targets.match(nodes, "1", "button"), "b0")
        self.assertEqual(targets.match(nodes, "×", "ButtonControl"), "b9")
        with self.assertRaises(ValueError):
            targets.match(nodes + [dict(nodes[0], ref="other")], "1", "button")

    def test_workbench_session(self):
        from fastapi.testclient import TestClient
        from app.execution.runner import start_task
        from app.gui.server import create_app
        with TemporaryDirectory() as tmp, patch("app.persistence.db.DB_PATH", Path(tmp)/"r.db"), TestClient(
            create_app(), base_url="http://localhost", headers={"X-RepoCoder-Workbench":"1"}
        ) as client:
            root = Path(tmp)/"repo"
            root.mkdir()
            task = start_task(str(root), "桌面测试")
            base = f"/api/tasks/{task}"
            link = session.Channel(task, "one")
            link.open()
            for state, command in [("running","pause"),("paused","resume"),("running","stop")]:
                link.sync(state, "")
                self.assertEqual(client.get(base).json()["desktop"]["status"], state)
                response = client.post(base+"/desktop", json={"session":"one", "action":command})
                self.assertEqual(response.status_code, 202, response.text)
                self.assertEqual(link.sync(state, ""), command)
                self.assertEqual(link.sync(state, ""), "")
            session.Channel(task, "two").open()
            with self.assertRaises(ValueError):
                session.request(task,"one","stop")


@unittest.skipUnless(os.name=="nt" and find_spec("PIL") and find_spec("cv2"), "Windows desktop extras")
class DesktopRegression(unittest.TestCase):
    def setUp(self):
        from app.computer.controller import Desktop
        from PIL import Image
        tmp = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("app.persistence.db.DB_PATH", tmp/"sample.db"))
        self.enterContext(patch("app.persistence.coordination.stop_requested", return_value=False))
        self.native = n = self.enterContext(patch("app.computer.controller.native"))
        self.inspect = self.enterContext(patch("app.computer.controller.controls.inspect", return_value=calculator()))
        n.physical_input.return_value.__enter__.return_value.return_value = False
        n.capture.return_value = Image.new("RGB", (120, 50), "red")
        n.source.return_value.__enter__.return_value = n.capture
        n.foreground.return_value = 5
        n.bounds.return_value = (0, 0, 120, 50)
        n.identity.return_value = (123,"Calculator")
        n.dpi.return_value = 96
        n.emergency.return_value = False
        self.desk = Desktop(1, tmp)
        self.addCleanup(self.desk.close)

    def test_notepad_newlines_and_shortcuts(self):
        from app.computer.controller import Action
        from app.computer.readback import chord
        self.assertEqual(chord(["Ctrl+A"]), ["ctrl","a"])
        self.assertEqual(chord(["Escape"]), ["esc"])
        d = self.desk
        self.native.identity.return_value = (321,"Notepad")
        d.act(d.observe("uia")["frame"], [Action(kind="text", text="甲\r\n乙\n丙")])
        keys = self.native.keyboard.call_args_list
        self.assertEqual(keys.count(call(13)), 2)
        self.assertEqual(keys.count(call(13,True)), 2)
        self.native.keyboard.reset_mock()
        self.native.identity.return_value = (123,"Other")
        d.act(d.observe("uia")["frame"], [Action(kind="text",text="a\nb")])
        self.assertNotIn(call(13),self.native.keyboard.call_args_list)

    def test_vision_timeout_preserves_ocr(self):
        d = self.desk
        with patch("app.computer.vision.recognize",return_value=[
                dict(text="1,929",center=[4,4],score=1)]), patch.object(
                d.vision,"describe",side_effect=RuntimeError("timeout")):
            res = d.observe("both",expected_lines=["1,929"])
        self.assertIn("vision_error",res)
        self.assertEqual(res["readback"]["matched"],[1])

    def test_sequence(self):
        desk = self.desk
        view = desk.observe("uia")
        self.assertEqual(len(view["controls"]),11)
        result = desk.act(view["frame"], clicks=list("123+456=×78="))
        self.assertEqual(result["executed"],12)
        self.assertFalse(result["verified"])
        self.assertEqual(self.native.move.call_args_list,
                         [call(i*10+5,15) for i in (0,1,2,8,3,4,5,10,9,6,7,10)])
        self.assertEqual(self.native.mouse.call_args_list, [call(2), call(4)]*12)

    def test_preflight_and_stale(self):
        d = self.desk
        view = d.observe("uia")
        with self.assertRaisesRegex(ValueError,"第 2 步预检"):
            d.act(view["frame"], clicks=["1","不存在"])
        with self.assertRaisesRegex(ValueError,"失效"):
            d.act(view["frame"], clicks=["1"])
        self.native.mouse.assert_not_called()

    def test_mid_batch_change(self):
        d = self.desk
        view = d.observe("uia")
        changed = calculator()
        changed[2]["enabled"] = False
        self.inspect.side_effect = [calculator(),changed]
        with self.assertRaisesRegex(RuntimeError,"完整执行 1 步，第 2 步状态 not_sent"):
            d.act(view["frame"], clicks=["1","2","3"])
        self.assertEqual(self.native.mouse.call_args_list,[call(2),call(4)])

    def test_partial_click_resume(self):
        d = self.desk
        frame = d.observe("uia")["frame"]
        self.native.mouse.side_effect = lambda flags: d.interrupt("keyboard") if flags==2 else None
        with self.assertRaisesRegex(RuntimeError, "released_unverified"):
            d.act(frame, clicks=["1","2"])
        self.assertEqual(self.native.mouse.call_args_list,[call(2),call(4)])
        self.assertTrue(d.paused.is_set())
        entry = next(evt["detail"] for evt in d.journal.query("trace", "", 0) if evt["kind"]=="act")
        self.assertEqual((entry["result"],entry["phase"]), ("uncertain","released_unverified"))
        deadline = time.monotonic()+3
        while session.status(1)["status"] != "paused" and time.monotonic()<deadline:
            time.sleep(.03)
        session.request(1,d.journal.session,"resume")
        while d.paused.is_set() and time.monotonic()<deadline:
            time.sleep(.03)
        self.assertFalse(d.paused.is_set())
        with self.assertRaisesRegex(ValueError,"失效"):
            d.act(frame,clicks=["1"])
        self.native.mouse.side_effect = None
        d.act(d.observe("uia")["frame"], clicks=["2"])
        self.assertEqual(self.native.move.call_args_list,[call(5,15),call(15,15)])

    def test_workflow_pauses_at_boundary_and_hard_stop_wins(self):
        from app.integrations.mcp import _desktop, desktop_interruption
        from threading import Thread
        d = self.desk
        d.observe("uia")
        d.interrupt("pointer_move")
        def stop():
            time.sleep(.05)
            d.interrupt("double_escape", hard=True)
        thread = Thread(target=stop)
        thread.start()
        token = _desktop.set(d)
        try:
            self.assertIn("double_escape", desktop_interruption())
            self.assertFalse(d.resume())
        finally:
            _desktop.reset(token)
            thread.join()
        self.native.mouse.assert_not_called()

    def test_focus_lost(self):
        d = self.desk
        frame = d.observe("uia")["frame"]
        self.native.foreground.return_value = 99
        with self.assertRaises(RuntimeError):
            d.act(frame,clicks=["1"])
        self.assertTrue(d.paused.is_set())
        self.native.mouse.assert_not_called()

    def test_marker_loss_blocks_press(self):
        d = self.desk
        frame = d.observe("uia")["frame"]
        d.intent = Intent()
        with self.assertRaisesRegex(RuntimeError,"input_marker_missing"):
            d.act(frame,clicks=["1"])
        self.native.mouse.assert_not_called()
        self.assertTrue(d.stop.is_set())

    def test_resume_rejects_unobserved_action(self):
        from app.computer.controller import Action
        d = self.desk
        view = d.observe("uia")
        d.interrupt("escape")
        self.assertTrue(d.resume())
        with self.assertRaisesRegex(ValueError,"失效"):
            d.act(view["frame"], [Action(kind="click",ref="u1")])
        refreshed = d.observe("uia")
        d.act(refreshed["frame"], [Action(kind="click",ref="u1")])
        self.native.move.assert_called_once_with(5,15)

    def test_tracking_metrics(self):
        from app.computer.tracking import Policy
        d = self.desk
        result = d.react(d.observe("geometry")["frame"], seconds=.6, fps=15, dry_run=True,
                         policy=Policy(mode="follow",target={"rgb":[255,0,0]},anchor=15))
        self.assertGreater(result["proposed"],0)
        self.assertLessEqual(result["proposal_p95_ms"],151)
        self.native.keyboard.assert_not_called()
