import importlib.util
import json
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.messages import AIMessage

from app.agent.context import WorkspaceContext
from app.agent.workflow.verification import verify
from app.computer import vision
from app.integrations.mcp import MCPCatalog, mcp_run, with_desktop
from app.security.approval import fingerprint


class DesktopTests(unittest.TestCase):
    @patch.dict(
        os.environ,
        REPOCODER_VISION_BASE_URL="",
        REPOCODER_VISION_API_KEY="",
        REPOCODER_VISION_MODEL="",
        REPOCODER_API_KEY="main",
    )
    @patch("openai.OpenAI")
    def test_independent_vision(self, client):
        with self.assertRaises(ValueError):
            vision.describe(None, "test")
        client.assert_not_called()
        if not importlib.util.find_spec("PIL"):
            self.skipTest("optional Pillow")
        from PIL import Image

        os.environ.update(
            REPOCODER_VISION_BASE_URL="https://vision.invalid/v1",
            REPOCODER_VISION_API_KEY="second",
            REPOCODER_VISION_MODEL="test-model",
        )
        api = client.return_value.__enter__.return_value.chat.completions.create
        api.return_value.choices[0].message.content = "test"
        result = vision.describe(Image.new("RGB", (2880, 1200)), "test")
        self.assertEqual(result["size"], [1920, 800])
        self.assertEqual(client.call_args.kwargs["api_key"], "second")
        self.assertEqual(
            client.call_args.kwargs["base_url"], "https://vision.invalid/v1"
        )
        self.assertEqual(api.call_args.kwargs["model"], "test-model")

    def test_verification(self):
        records = [
            {
                "tool_name": "mcp_desktop_" + name,
                "tool_call_id": name,
                "arguments": {},
                "result": '{"ocr":[{"text":"Done"}]}' if name == "observe" else "{}",
                "status": "success",
            }
            for name in ("act", "observe")
        ]
        check = SimpleNamespace(evidence_ids=["act"], passed=True, reason="ok")
        self.assertIn("unverified", str(verify("完成操作", check, records, {"act"})))
        check.evidence_ids = ["observe"]
        self.assertIn("passed", str(verify("完成操作", check, records, {"observe"})))

    @unittest.skipUnless(
        os.name == "nt"
        and importlib.util.find_spec("fastmcp")
        and importlib.util.find_spec("cv2")
        and importlib.util.find_spec("PIL"),
        "Windows desktop dependencies",
    )
    @patch.dict(os.environ, REPOCODER_COMPUTER_USE="1")
    @patch("app.computer.controller.native")
    def test_mcp(self, native):
        from PIL import Image

        native.capture.return_value = Image.new("RGB", (100, 100), "red")
        native.source.return_value.__enter__.return_value = native.capture
        native.physical_input.return_value.__enter__.return_value.return_value = False
        native.foreground.return_value = 7
        native.dpi.return_value = 96
        native.bounds.return_value = (10, 20, 210, 220)
        native.emergency.return_value = False
        native.keycode.return_value = 87
        ctx = WorkspaceContext(root=Path.cwd(), permission_mode="full")
        empty = MCPCatalog((), {}, "")
        from tempfile import TemporaryDirectory

        native.identity.return_value = (7, "Test")
        with (
            TemporaryDirectory() as folder,
            patch("app.persistence.db.DB_PATH", Path(folder) / "sample.db"),
            mcp_run(),
        ):
            for options in ({}, {"permission_mode": "full", "readonly": True}):
                self.assertIs(
                    with_desktop(empty, WorkspaceContext(root=Path.cwd(), **options)),
                    empty,
                )
            catalog = with_desktop(empty, ctx)
            self.assertEqual(len(catalog.tools), 6)

            def invoke(method, **args):
                name = "mcp_desktop_" + method
                tool = next(t for t in catalog.tools if t.name == name)
                msg = AIMessage(
                    content="", tool_calls=[{"name": name, "args": args, "id": name}]
                )
                runtime = SimpleNamespace(
                    context=ctx,
                    tool_call_id=name,
                    state={
                        "messages": [msg],
                        "approved_actions": {name: fingerprint(msg.tool_calls[0])},
                    },
                )
                reply = tool.func(runtime=runtime, **args)
                return json.loads(reply.content[0]["text"])

            def see():
                return invoke(
                    "observe", mode="geometry", region=[5, 8, 105, 108], points=[[1, 1]]
                )

            state = see()
            self.assertEqual(state["pixels"], [[255, 0, 0]])
            self.assertEqual(
                invoke(
                    "act",
                    frame=state["frame"],
                    actions=[{"kind": "click", "x": 5, "y": 2}],
                )["executed"],
                1,
            )
            native.move.assert_called_once_with(20, 30)
            node = {
                "role": "ButtonControl",
                "ref": "abc",
                "name": "Save",
                "enabled": True,
                "box": [5, 6, 25, 26],
            }
            with (
                patch("app.computer.controller.controls.inspect", return_value=[node]),
                patch(
                    "app.computer.vision.recognize",
                    return_value=[{"text": "Save", "box": [6, 7, 24, 25], "score": 1}],
                ) as ocr,
            ):
                short = invoke("observe", mode="uia")
                self.assertEqual(short["controls"][0]["ref"], "u1")
                response = invoke("act", frame=short["frame"], clicks=["Save","Save"])
                self.assertEqual(response["executed"], 2)
                view = invoke("observe", mode="ground", region=[0, 0, 100, 100])
                ident = view["elements"][0]["id"]
                self.assertEqual(view["elements"][0]["sources"], ["uia", "ocr"])
                delta = invoke(
                    "observe", mode="ground", incremental=True, region=[0, 0, 100, 100]
                )
                self.assertFalse(delta["delta"]["added"])
                self.assertEqual(ocr.call_count, 1)
                invoke(
                    "act",
                    frame=delta["frame"],
                    actions=[{"kind": "click", "element_id": ident}],
                )
                native.move.assert_called_with(25, 36)
            result = invoke(
                "react",
                frame=see()["frame"],
                rules=[{"x": 0, "y": 0, "rgb": [255, 0, 0], "stop": True}],
            )
            self.assertEqual(result["stop_rule"], 0)
            native.keyboard.assert_not_called()
            preview = invoke(
                "react",
                frame=see()["frame"],
                seconds=0.35,
                dry_run=True,
                policy={"mode": "follow", "target": {"rgb": [255, 0, 0]}, "anchor": 20},
            )
            self.assertEqual(preview["last_proposal"]["keys"], ["right"])
            self.assertEqual(preview["executed"], 0)
            program = invoke(
                "react",
                frame=see()["frame"],
                seconds=1,
                dry_run=True,
                policy={
                    "mode": "program",
                    "target": {"rgb": [255, 0, 0]},
                    "anchor": 20,
                    "transitions": [
                        {
                            "state": 0,
                            "zone": [30, 30, 70, 70],
                            "when": "positive",
                            "next_state": 1,
                        },
                        {"state": 1, "keys": ["space"]},
                    ],
                },
            )
            self.assertEqual(program["reason"], "program_complete")
            self.assertEqual(program["transitions"], 2)
            self.assertEqual(program["last_proposal"]["keys"], ["space"])
            python = {
                "mode": "python",
                "source": "def decide():\n    state = state + 1\n    return 1 if x > 10 else 0",
                "target": {"rgb": [255, 0, 0]},
            }
            replay = invoke("history", action="replay", policy=python)
            self.assertEqual(replay["events"][0]["proposal"]["keys"], ["right"])
            started = invoke(
                "controller",
                action="start",
                frame=see()["frame"],
                seconds=0.5,
                policy=python,
            )
            import time

            deadline = time.monotonic() + 3
            result = started
            while result["status"] == "running" and time.monotonic() < deadline:
                result = invoke(
                    "controller",
                    action="wait",
                    job=started["job"],
                    after=result["cursor"],
                )
            self.assertEqual(result["status"], "done", result)
            self.assertTrue(invoke("history", action="trace"))
            native.keyboard.assert_not_called()

            from app.integrations.mcp import desktop_interruption

            native.physical_input.return_value.__enter__.return_value.return_value = (
                True
            )
            deadline = time.monotonic() + 1
            while not desktop_interruption() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIn("接管", desktop_interruption())
        self.assertFalse(desktop_interruption())

    @unittest.skipUnless(
        os.name == "nt"
        and importlib.util.find_spec("cv2")
        and importlib.util.find_spec("PIL"),
        "desktop extras",
    )
    @patch("app.computer.controller.controls.inspect")
    @patch("app.computer.controller.native")
    def test_stale_guard_uia_and_queue(self, native, inspect):
        from PIL import Image

        from app.computer.controller import Action, Desktop, Expect

        native.foreground.return_value = 1
        native.bounds.return_value = (100, 20, 200, 120)
        native.dpi.return_value = 96
        native.emergency.return_value = False
        native.physical_input.return_value.__enter__.return_value.return_value = False
        native.source.return_value.__enter__.return_value = native.capture
        native.capture.return_value = Image.new("RGB", (100, 100), "white")
        desk = Desktop()
        try:
            token = desk.observe("geometry")["frame"]
            native.capture.return_value = Image.new("RGB", (100, 100), "blue")
            with self.assertRaisesRegex(RuntimeError, "画面已变化"):
                desk.act(token, [Action(kind="click", x=50, y=50)])
            native.mouse.assert_not_called()
            node = {
                "ref": "save",
                "name": "保存",
                "role": "ButtonControl",
                "enabled": True,
                "box": [10, 10, 30, 30],
            }
            inspect.side_effect = [[node], [dict(node, box=[20, 30, 40, 50])]]
            token = desk.observe("uia")["frame"]
            response = desk.act(
                token,
                [
                    Action(
                        kind="click",
                        ref="save",
                        expect=Expect(kind="pixel", point=(2, 2), rgb=(0, 0, 255)),
                    )
                ],
            )
            native.move.assert_called_once_with(130, 60)
            self.assertTrue(response["checks"][0]["matched"])
            token = desk.observe("geometry")["frame"]
            response = desk.act(
                token,
                [
                    Action(
                        kind="wait", ms=0, expect=Expect(kind="changed", timeout_ms=150)
                    ),
                    Action(kind="keys", keys=["enter"]),
                ],
            )
            self.assertEqual(response["cancelled"], 1)
            native.keyboard.assert_not_called()
            token = desk.observe("geometry")["frame"]
            from app.computer.tracking import Policy

            result = desk.react(
                token,
                policy=Policy(mode="follow", target={"rgb": [255, 0, 0]}, lost_ms=80),
                seconds=1,
            )
            self.assertEqual(result["reason"], "target_lost")
            native.keyboard.assert_not_called()
        finally:
            desk.close()

    @unittest.skipUnless(
        importlib.util.find_spec("cv2") and importlib.util.find_spec("PIL"),
        "desktop extras",
    )
    def test_template_and_reference(self):
        from PIL import Image

        from app.computer.tracking import Controller, Policy

        first = Image.new("RGB", (90, 80))
        first.paste("red", (5, 10, 12, 17))
        second = Image.new("RGB", first.size)
        second.paste("red", (55, 10, 62, 17))
        second.paste("blue", (20, 70, 35, 77))
        controller = Controller(
            Policy(
                mode="follow",
                target={"template": [3, 8, 14, 19]},
                reference={"rgb": [0, 0, 255], "region": [0, 60, 90, 80]},
            ),
            first,
        )
        state, action = controller.decide(second)
        self.assertEqual(state["target"], (58, 13))
        self.assertEqual(action["keys"], ["right"])
        self.assertEqual(controller.decide(first), (None, None))

    @unittest.skipUnless(os.name == "nt", "Windows desktop")
    @patch("app.computer.controller.native")
    def test_stop(self, native):
        from app.computer.controller import Action, Desktop

        desk = Desktop()
        desk.hwnd, desk.rect = 1, (0, 0, 30, 30)
        desk.dpi = native.dpi.return_value = 96
        native.bounds.return_value = desk.rect
        native.emergency.return_value = False
        native.keycode.return_value = 87
        native.keyboard.side_effect = lambda *args: desk.stop.set()
        with self.assertRaises(RuntimeError):
            desk.play(Action(kind="keys", keys=["w"]))
        native.keyboard.assert_called_with(87, True)
