"""Regression tests for Harness autonomy upgrades (Run #44-#47 failure modes)."""
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.messages import AIMessage, ToolMessage

from app.agent.workflow import strategy
from app.computer import context, experience, readback, resources, skills


class HarnessAutonomyTests(unittest.TestCase):
    def test_resources_preserves_tab_state_across_ocr_and_overlays(self):
        res = resources.Resources()
        key = (101, (4321, "Chrome_WidgetWin_1"))
        initial_nodes = [
            {"ref": "t1", "role": "TabItemControl", "name": "RepoCoder 工作台", "selected": True},
            {"ref": "b1", "role": "ButtonControl", "name": "打开新的标签页", "enabled": True},
        ]
        info = res.observe(key, initial_nodes, title="RepoCoder 工作台 - Google Chrome")
        self.assertEqual(info["selected"], "existing")

        # Opening a new tab via Chrome's actual button name succeeds preflight.
        click_new = SimpleNamespace(kind="click", ref="b1", name="打开新的标签页", keys=[], text="")
        self.assertTrue(res.preflight(key, initial_nodes, [click_new], "RepoCoder 工作台 - Google Chrome"))
        res.pending[key] = set(resources.tabs(initial_nodes))

        after_new = [
            {"ref": "t1", "role": "TabItemControl", "name": "RepoCoder 工作台", "selected": False},
            {"ref": "t2", "role": "TabItemControl", "name": "新标签页", "selected": True},
        ]
        info2 = res.observe(key, after_new, title="新标签页 - Google Chrome")
        self.assertEqual(info2["selected"], "created")

        # Subsequent OCR-only observation (no UIA tabs) preserves cached tab ownership.
        ocr_info = res.observe(key, [], title="Download Python - Google Chrome")
        self.assertEqual(ocr_info["selected"], "created")
        self.assertEqual(ocr_info["state"], "cached_from_last_uia")
        status, base_tab, ov = res.classify(key, [], title="Download Python - Google Chrome")
        self.assertEqual((status, base_tab, ov), ("stale_unobserved", "t2", "none"))

        # Opening Ctrl+F find bar hides TabItems but inherits owned tab ownership.
        find_nodes = [
            {"ref": "e1", "role": "EditControl", "name": "查找", "focused": True, "enabled": True},
            {"ref": "b2", "role": "ButtonControl", "name": "关闭查找栏", "enabled": True},
        ]
        find_info = res.observe(key, find_nodes, title="Download Python - Google Chrome")
        self.assertEqual(find_info["overlay"], "find_bar")
        self.assertEqual(find_info["selected"], "created")
        status, base_tab, ov = res.classify(key, find_nodes, title="Download Python - Google Chrome")
        self.assertEqual((status, base_tab, ov), ("transient_overlay", "t2", "find_bar"))
        self.assertTrue(resources.safe_overlay_input(ov, SimpleNamespace(kind="text", text="3.13.3", keys=[])))
        self.assertFalse(resources.safe_overlay_input(ov, SimpleNamespace(kind="keys", text="", keys=["ctrl", "l"])))

    def test_stalled_respects_recovery_watermark(self):
        msgs = []
        for i in range(5):
            msgs.append(AIMessage(content="", tool_calls=[{"name": "mcp_desktop_act", "args": {"i": i}, "id": f"c{i}"}]))
            msgs.append(ToolMessage(content="输入目标标签已改变", tool_call_id=f"c{i}", name="mcp_desktop_act", status="error"))
        self.assertEqual(readback.stalled(msgs), 2)

        # Advance watermark on recovery pivot; a follow-up read-only observe must not re-trigger depth=2.
        watermark = len(msgs)
        msgs.append(AIMessage(content="", tool_calls=[{"name": "mcp_desktop_observe", "args": {"mode": "uia"}, "id": "obs1"}]))
        msgs.append(ToolMessage(content='{"frame":"f1","controls":[]}', tool_call_id="obs1", name="mcp_desktop_observe", status="success"))
        self.assertEqual(readback.stalled(msgs, after_index=watermark), 0)

    def test_strategy_pivot_and_verified_facts(self):
        # Two different calls failing on the same strategic route (in_page_find) trigger a strategy pivot.
        m1 = [
            AIMessage(content="", tool_calls=[{"name": "mcp_desktop_act", "args": {"actions": [{"kind": "keys", "keys": ["ctrl", "f"]}]}, "id": "a1"}]),
            ToolMessage(content="查找栏聚焦失败", tool_call_id="a1", name="mcp_desktop_act", status="error"),
        ]
        s1 = strategy.track_strategies([], m1)
        m2 = m1 + [
            AIMessage(content="", tool_calls=[{"name": "mcp_desktop_act", "args": {"actions": [{"kind": "text", "text": "3.13"}]}, "id": "a2"}]),
            ToolMessage(content="查找框焦点已改变", tool_call_id="a2", name="mcp_desktop_act", status="error"),
        ]
        s2 = strategy.track_strategies(s1, m2)
        self.assertEqual(s2[0]["route"], "in_page_find")
        self.assertEqual(s2[0]["failures"], 2)

        # Verified facts are extracted from successful desktop observations and surfaced in guidance.
        obs_payload = json.dumps({
            "frame": "f9",
            "hwnd": 77,
            "page": {"url": "https://www.python.org/downloads/"},
            "ocr": [
                {"text": "Python 3.13.3", "center": [100, 200], "box": [40, 188, 160, 212], "score": 0.99},
                {"text": "April 8, 2025", "center": [300, 204], "box": [240, 192, 360, 216], "score": 0.98},
            ],
        }, ensure_ascii=False)
        m3 = m2 + [
            AIMessage(content="", tool_calls=[{"name": "mcp_desktop_observe", "args": {"mode": "ocr"}, "id": "o9"}]),
            ToolMessage(content=obs_payload, tool_call_id="o9", name="mcp_desktop_observe", status="success"),
        ]
        facts = strategy.extract_facts([], m3)
        self.assertEqual(len(facts), 1)
        self.assertIn("https://www.python.org/downloads/", facts[0]["summary"])
        self.assertIn("Python 3.13.3 | April 8, 2025", facts[0]["summary"])

        text = strategy.guidance([], s2, facts, ["核对 Python 稳定版本及发布日期"])
        self.assertIn("策略级纠错", text)
        self.assertIn("放弃当前查找路线", text)
        self.assertIn("已核实的阶段性事实", text)

        with patch.dict(os.environ, {"REPOCODER_MAX_RECOVERY_ATTEMPTS": "0"}):
            self.assertGreaterEqual(strategy.max_recovery_attempts(), 10**9)

    def test_adaptive_ocr_rows_high_dpi(self):
        # At 150%-200% DPI, boxes are ~24px tall and centers on the same row can differ by 8px.
        items = [
            {"text": "Python 3.13.3", "center": [120, 100], "box": [20, 88, 220, 112], "score": 0.99},
            {"text": "April 8, 2025", "center": [380, 108], "box": [300, 96, 460, 120], "score": 0.98},
            {"text": "Python 3.12.9", "center": [120, 145], "box": [20, 133, 220, 157], "score": 0.99},
            {"text": "Feb. 4, 2025", "center": [380, 148], "box": [300, 136, 460, 160], "score": 0.98},
        ]
        rows = context.ocr_rows(items)
        self.assertEqual(rows, ["Python 3.13.3 | April 8, 2025", "Python 3.12.9 | Feb. 4, 2025"])

    def test_browser_skill_and_pitfall_experience(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "repocoder.db"
            with patch("app.persistence.db.DB_PATH", db_path):
                self.assertEqual(skills.canonical("Google Chrome"), "browser")
                guide = skills.lookup("chrome", "tabs")
                self.assertEqual(guide["app"], "browser")
                self.assertTrue(guide["tips"])

                sig = skills.signature(
                    [{"ref": "t1", "role": "TabItemControl", "name": "Python.org - Google Chrome", "selected": True}],
                    (1234, "Chrome_WidgetWin_1"),
                )
                self.assertEqual(sig[:2], ("browser", "tabs"))

                # Record both a winning recipe and a repeated failing pitfall.
                experience.save("网页", {"uia tab read": True, "ocr find field read": False})
                experience.save("网页", {"uia tab read": True, "ocr find field read": False})
                tip = experience.advice("打开浏览器查询 Python 官网版本")
                self.assertIn("同类任务已验证的操作片段", tip)
                self.assertIn("高频失败的操作路径", tip)

    def test_desktop_indicator_and_workbench_handback(self):
        from app.computer import controller, indicator
        from app.integrations.mcp import _desktop_lifecycle

        self.assertIn("Esc 暂停", indicator.RUNNING_TEXT)
        self.assertIn("双击 Esc 急停", indicator.RUNNING_TEXT)

        class FakeIndicator:
            def __init__(self):
                self.events = []

            def start(self, state="running", text=None):
                self.events.append(("start", state))
                return True

            def update(self, state, text=None):
                self.events.append(("update", state))

            def close(self):
                self.events.append(("close", None))

        class FakeChannel:
            def __init__(self):
                self.synced = []

            def sync(self, status, reason=""):
                self.synced.append((status, reason))

        # 1. Normal completion returns focus to RepoCoder workbench and closes indicator.
        desk = controller.Desktop(task_id=None, root=None)
        desk._used_desktop = True
        desk.workbench_hwnd = 9001
        desk.indicator = FakeIndicator()
        desk.channel = FakeChannel()
        desk.task_thread = SimpleNamespace(join=lambda *a, **k: None)
        focused = []
        with patch.object(controller.native, "focus", side_effect=lambda h, m: focused.append((h, m))):
            desk.close()
        self.assertEqual(focused, [(9001, "focus")])
        self.assertEqual(desk.channel.synced[-1], ("closed", "completed"))

        # 2. Exception during run (e.g. token/API error) records run_error and returns to workbench.
        desk2 = controller.Desktop(task_id=None, root=None)
        desk2._used_desktop = True
        desk2.workbench_hwnd = 9002
        ind2 = FakeIndicator()
        desk2.indicator = ind2
        desk2.channel = FakeChannel()
        desk2.task_thread = SimpleNamespace(join=lambda *a, **k: None)
        focused2 = []
        with patch.object(controller.native, "focus", side_effect=lambda h, m: focused2.append((h, m))):
            with self.assertRaises(RuntimeError):
                with _desktop_lifecycle(desk2):
                    raise RuntimeError("insufficient_quota")
        self.assertEqual(focused2, [(9002, "focus")])
        self.assertEqual(desk2.channel.synced[-1], ("stopped", "run_error:RuntimeError"))
        self.assertIn(("close", None), ind2.events)

        # 3. User takeover (Esc / Ctrl+Alt+F12 / mouse move) does NOT steal focus back to workbench.
        desk3 = controller.Desktop(task_id=None, root=None)
        desk3._used_desktop = True
        desk3.workbench_hwnd = 9003
        desk3.cause = "double_escape"
        desk3.indicator = FakeIndicator()
        desk3.channel = FakeChannel()
        desk3.task_thread = SimpleNamespace(join=lambda *a, **k: None)
        focused3 = []
        with patch.object(controller.native, "focus", side_effect=lambda h, m: focused3.append((h, m))):
            desk3.close()
        self.assertEqual(focused3, [])
        self.assertEqual(desk3.channel.synced[-1], ("stopped", "double_escape"))

        # 4. Mixed-task computer_use subagent finish (transfer(None)) hides indicator & returns to workbench.
        desk4 = controller.Desktop(task_id=None, root=None)
        desk4._used_desktop = True
        desk4.workbench_hwnd = 9004
        desk4.delegate = 7
        ind4 = FakeIndicator()
        desk4.indicator = ind4
        desk4.channel = FakeChannel()
        desk4.task_thread = SimpleNamespace(join=lambda *a, **k: None)
        focused4 = []
        with patch.object(controller.native, "focus", side_effect=lambda h, m: focused4.append((h, m))):
            desk4.transfer(None)
        self.assertEqual(focused4, [(9004, "focus")])
        self.assertIn(("update", "hidden"), ind4.events)
        self.assertEqual(desk4.channel.synced[-1], ("closed", "delegate_done"))

        # 5. Browser-hosted workbench switches back to the RepoCoder Workbench tab when on another tab.
        desk5 = controller.Desktop(task_id=None, root=None)
        desk5._used_desktop = True
        desk5.workbench_hwnd = 9005
        clicks = []
        fake_tabs = [
            {"ref": "t1", "role": "TabItemControl", "name": "RepoCoder 工作台", "selected": False, "box": [20, 10, 180, 40]},
            {"ref": "t2", "role": "TabItemControl", "name": "Node.js 26.15.1 (LTS)", "selected": True, "box": [190, 10, 360, 40]},
        ]
        with patch.object(controller.native, "focus"), \
             patch.object(controller.native, "title", return_value="Node.js — Node.js 26.15.1 (LTS) - Google Chrome"), \
             patch.object(controller.native, "bounds", return_value=(100, 50, 1300, 900)), \
             patch.object(controller.controls, "inspect", return_value=fake_tabs), \
             patch.object(controller.native, "move", side_effect=lambda x, y: clicks.append(("move", x, y))), \
             patch.object(controller.native, "mouse", side_effect=lambda f: clicks.append(("mouse", f))):
            desk5.close()
        self.assertEqual(clicks, [("move", 200, 75), ("mouse", 2), ("mouse", 4)])

    def test_verification_ignores_brand_names_like_nodejs_in_desktop_criteria(self):
        from app.agent.workflow import verification

        criterion = (
            "通过桌面操作浏览器，搜索并打开 Node.js 官方网站，找到当前最新的 LTS 版本号及发布说明链接，"
            "再打开记事本新建一个标签页，将查询结果整理成结构化笔记。禁止通过命令行、Python 脚本或文件读写工具完成。"
        )
        records = [
            {
                "tool_call_id": "obs_1",
                "tool_name": "mcp_desktop_observe",
                "arguments": {"mode": "ocr"},
                "result": json.dumps({"frame": "f1", "hwnd": 1247086, "ocr": [{"text": "Node.js v26.15.1"}]}),
                "status": "success",
            }
        ]
        check = SimpleNamespace(passed=True, reason="已核对官网和记事本内容", evidence_ids=["obs_1"])
        res = verification.verify(criterion, check, records, {"obs_1"})
        self.assertEqual(res["status"], "passed")

    def test_self_learning_broadened_and_explorer_preflight(self):
        from app.computer import manuals

        self.assertTrue(manuals.permitted("通过桌面操作浏览器，禁止通过命令行或文件读写工具完成"))
        self.assertFalse(manuals.permitted("离线完成，不要联网"))
        self.assertFalse(manuals.permitted("仅通过桌面操作记事本"))

        self.assertEqual(skills.canonical("另存为"), "explorer")
        with TemporaryDirectory() as tmp:
            with patch("app.persistence.db.DB_PATH", Path(tmp) / "repocoder.db"):
                guide = skills.lookup("explorer", "standard")
                self.assertEqual(guide["app"], "explorer")
                self.assertTrue(any("%USERPROFILE%" in t for t in guide["tips"]))

        res = resources.Resources()
        key = (202, (5555, "CabinetWClass"))
        nav_action = SimpleNamespace(kind="keys", ref="", name="", keys=["ctrl", "l"], text="")
        self.assertFalse(res.preflight(key, [], [nav_action], "桌面 - 文件资源管理器"))

    def test_realtime_tracker_ignores_static_same_color_hud_and_diagnoses_missing_ref(self):
        from PIL import Image, ImageDraw
        from app.computer import tracking

        def make_frame(ball_pos, include_paddle=True):
            img = Image.new("RGB", (400, 300), (15, 23, 42))
            draw = ImageDraw.Draw(img)
            # Static yellow HUD button with the EXACT same RGB (250, 204, 21) as the ball!
            draw.rectangle([280, 10, 360, 34], fill=(250, 204, 21))
            # Moving yellow falling ball
            bx, by = ball_pos
            draw.ellipse([bx - 12, by - 12, bx + 12, by + 12], fill=(250, 204, 21))
            if include_paddle:
                draw.rectangle([160, 260, 240, 276], fill=(56, 189, 248))
            return img

        f0 = make_frame((120, 60))
        policy = tracking.Policy(
            mode="follow",
            target=tracking.Target(rgb=(250, 204, 21), tolerance=20, region=(0, 0, 400, 250)),
            reference=tracking.Target(rgb=(56, 189, 248), tolerance=20, region=(0, 240, 400, 300)),
            axis="x",
            deadband=4,
        )
        ctrl = tracking.Controller(policy, f0)
        # Frame 0: static HUD button is larger than the ball, so initial lock lands on the static HUD button (320, 22).
        obs0, _ = ctrl.decide(f0, 0.0)
        self.assertIsNotNone(obs0)
        self.assertGreater(obs0["target"][0], 250)

        # Frame 1: ball moves to (122, 80) while HUD button stays completely static -> tracker breaks lock and tracks moving ball!
        f1 = make_frame((122, 80))
        obs1, prop1 = ctrl.decide(f1, 0.033)
        self.assertIsNotNone(obs1)
        self.assertAlmostEqual(obs1["target"][0], 122, delta=3)
        self.assertAlmostEqual(obs1["target"][1], 80, delta=3)
        self.assertEqual(prop1["keys"], ["left"])

        # Frame 2: paddle missing -> Controller.last_miss explicitly pinpoints reference_found=False, target_found=True.
        f2 = make_frame((124, 100), include_paddle=False)
        obs2, _ = ctrl.decide(f2, 0.066)
        self.assertIsNone(obs2)
        self.assertTrue(ctrl.last_miss["target_found"])
        self.assertFalse(ctrl.last_miss["reference_found"])

    def test_2d_python_controller_obstacle_avoidance_and_error_diagnostics(self):
        from PIL import Image, ImageDraw
        from app.computer import decisions, tracking

        img = Image.new("RGB", (400, 300), (15, 23, 42))
        draw = ImageDraw.Draw(img)
        # Snake head (blue) at (120, 140)
        draw.rectangle([104, 124, 136, 156], fill=(56, 189, 248))
        # Food (yellow) to the right at (240, 140)
        draw.ellipse([228, 128, 252, 152], fill=(250, 204, 21))
        # Green obstacle directly to the right of head at (160, 140)
        draw.rectangle([144, 124, 176, 156], fill=(34, 197, 94))
        # Second green obstacle above head at (120, 100)
        draw.rectangle([104, 84, 136, 116], fill=(34, 197, 94))

        source = """
def decide():
    blocked_right = False
    blocked_up = False
    for o in obstacles:
        ox = o[0]
        oy = o[1]
        if abs(ox - (ref_x + 40)) < 20 and abs(oy - ref_y) < 20:
            blocked_right = True
        if abs(ox - ref_x) < 20 and abs(oy - (ref_y - 40)) < 20:
            blocked_up = True
    if dx > 20 and not blocked_right:
        return "right"
    if not blocked_up:
        return "up"
    return "down"
"""
        policy = tracking.Policy(
            mode="python",
            source=source,
            target=tracking.Target(rgb=(250, 204, 21), tolerance=20),
            reference=tracking.Target(rgb=(56, 189, 248), tolerance=20),
            obstacles=tracking.Target(rgb=(34, 197, 94), tolerance=20),
        )
        ctrl = tracking.Controller(policy, img)
        worker = decisions.Decisions(policy.source)
        ctrl.worker = worker
        try:
            obs, prop = ctrl.decide(img, 0.1)
            self.assertIsNotNone(obs)
            self.assertEqual(obs["action"], "down")
            self.assertEqual(prop["keys"], ["down"])
            self.assertEqual(len(ctrl.obstacles.find_all(img)), 2)
        finally:
            worker.close()

        # Unknown variable error surfaces available variable list instead of bare KeyError
        bad_worker = decisions.Decisions("def decide():\n    return refy\n")
        try:
            with self.assertRaises(ValueError) as ctx:
                bad_worker.ask({"x": 10, "y": 20, "ref_x": 5, "ref_y": 5, "obstacles": []})
            self.assertIn("ref_y", str(ctx.exception))
            self.assertIn("head_dx", str(ctx.exception))
            self.assertIn("reg_x1", str(ctx.exception))
        finally:
            bad_worker.close()

    def test_2d_heading_persistence_region_bounds_and_realtime_strategy_pivot(self):
        from PIL import Image, ImageDraw
        from langchain_core.messages import AIMessage, ToolMessage
        from app.agent.workflow import strategy
        from app.computer import decisions, tracking

        def frame_at(hx, hy):
            img = Image.new("RGB", (500, 400), (15, 23, 42))
            draw = ImageDraw.Draw(img)
            draw.rectangle([hx - 12, hy - 12, hx + 12, hy + 12], fill=(56, 189, 248))
            draw.ellipse([340 - 10, 200 - 10, 340 + 10, 200 + 10], fill=(250, 204, 21))
            return img

        source = """
def decide():
    state = [head_dx, head_dy, ref_moved, reg_x1, reg_x2]
    if head_dx == 1 and ref_x + 40 >= reg_x2:
        return "down"
    return "right"
"""
        f0 = frame_at(120, 200)
        policy = tracking.Policy(
            mode="python",
            source=source,
            target=tracking.Target(rgb=(250, 204, 21), tolerance=20, region=(60, 40, 440, 360)),
            reference=tracking.Target(rgb=(56, 189, 248), tolerance=20, region=(60, 40, 440, 360)),
        )
        ctrl = tracking.Controller(policy, f0)
        worker = decisions.Decisions(policy.source)
        ctrl.worker = worker
        try:
            ctrl.decide(f0, 0.0)
            # Frame 1: head moves right (+40px) -> head_dx=1, ref_moved=1
            obs1, _ = ctrl.decide(frame_at(160, 200), 0.18)
            self.assertEqual(obs1["state"], [1, 0, 1, 60, 440])
            # Frame 2: zero-velocity frame (still at 160, 200) -> ref_moved=0, head_dx STILL 1!
            obs2, _ = ctrl.decide(frame_at(160, 200), 0.213)
            self.assertEqual(obs2["state"], [1, 0, 0, 60, 440])
            # Frame 3: near right wall (410 + 40 >= 440) -> turns down using reg_x2!
            obs3, prop3 = ctrl.decide(frame_at(410, 200), 0.39)
            self.assertEqual(obs3["action"], "down")
            self.assertEqual(prop3["keys"], ["down"])
        finally:
            worker.close()

        # Strategy pivot triggers after 2 manual act + game-over OCR loops with 0 controller calls
        msgs = [
            AIMessage(content="", tool_calls=[{"id": "c1", "name": "mcp_desktop_act", "args": {"actions": [{"kind": "keys", "keys": ["space"]}]}}]),
            ToolMessage(content='{"executed":1}', tool_call_id="c1", name="mcp_desktop_act", status="success"),
            AIMessage(content="", tool_calls=[{"id": "c2", "name": "mcp_desktop_observe", "args": {"mode": "ocr"}}]),
            ToolMessage(content='{"ocr":[{"text":"游戏失败（撞墙）·得分0/10"}]}', tool_call_id="c2", name="mcp_desktop_observe", status="success"),
        ]
        s1 = strategy.track_strategies([], msgs)
        s2 = strategy.track_strategies(s1, msgs)
        text = strategy.guidance([], failed_strategies=s2)
        self.assertIn("realtime_manual_loop", text)
        self.assertIn("start_keys", text)

    def test_python_policy_static_ast_diagnostics(self):
        from app.computer import decision_worker, decisions

        blocked_cases = [
            ("def decide():\n    r = ref(10, 20, 1, 1)\n    return 'right'\n", ["第 2 行", "ref", "policy.target"]),
            ("import os\ndef decide():\n    return 'right'\n", ["第 1 行", "import", "deque"]),
            ("def decide():\n    x = ().__class__\n    return 'right'\n", ["第 2 行", "__class__"]),
            ("def decide():\n    open('a')\n    return 'right'\n", ["第 2 行", "open"]),
            ("def decide(x):\n    return 'right'\n", ["不接受参数"]),
        ]
        for src, expected in blocked_cases:
            with self.assertRaises(ValueError) as ctx:
                decision_worker.program(src)
            msg = str(ctx.exception)
            for token in expected:
                self.assertIn(token, msg, f"Expected {token!r} in {msg!r}")

        # Standard Python features (dict, set, list.append, deque BFS, helper def, persistent dict state) work
        bfs_src = """
def dist(a, b):
    return abs(a[0] - b[0]) + abs(a[1] - b[1])

def decide():
    if state == 0:
        state = {'seen': 0, 'hist': []}
    state['seen'] += 1
    q = deque([(0, 0)])
    visited = {(0, 0)}
    while q:
        cur = q.popleft()
        if dist(cur, (1, 0)) == 0:
            state['hist'].append(cur[0])
            break
        nxt = (cur[0] + 1, cur[1])
        if nxt not in visited:
            visited.add(nxt)
            q.append(nxt)
    return 'right' if len(state['hist']) > 0 else 'down'
"""
        worker = decisions.Decisions(bfs_src)
        try:
            r1 = worker.ask({"x": 100, "y": 50, "ref_x": 20, "ref_y": 50, "obstacles": []})
            r2 = worker.ask({"x": 100, "y": 50, "ref_x": 20, "ref_y": 50, "obstacles": []})
            self.assertEqual(r1["action"], "right")
            self.assertEqual(r2["state"]["seen"], 2)
            self.assertEqual(len(r2["state"]["hist"]), 2)
        finally:
            worker.close()

    def test_windows_keyboard_populates_hardware_scancode(self):
        from unittest.mock import patch
        from app.computer import windows

        sent = []
        with patch.object(windows, "emit", side_effect=sent.append):
            windows.keyboard(windows.keycode("space"))
            windows.keyboard(windows.keycode("right"), up=True)
            windows.keyboard(0, unit=ord("A"))
        self.assertEqual(len(sent), 3)
        # Space (VK=0x20) must carry hardware scancode 0x39 so Chromium sets KeyboardEvent.code='Space'
        self.assertEqual(sent[0].payload.key.vk, 32)
        self.assertEqual(sent[0].payload.key.scan, 0x39)
        self.assertEqual(sent[0].payload.key.flags, 0)
        # ArrowRight (VK=39) carries scancode + EXTENDEDKEY(1) | KEYUP(2)
        self.assertEqual(sent[1].payload.key.vk, 39)
        self.assertGreater(sent[1].payload.key.scan, 0)
        self.assertEqual(sent[1].payload.key.flags, 3)
        # Unicode text path preserves unit and KEYEVENTF_UNICODE(4)
        self.assertEqual(sent[2].payload.key.vk, 0)
        self.assertEqual(sent[2].payload.key.scan, ord("A"))
        self.assertEqual(sent[2].payload.key.flags, 4)


if __name__ == "__main__":
    unittest.main()
