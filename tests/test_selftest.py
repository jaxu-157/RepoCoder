"""Real local commands, scripted model, no provider or Docker."""

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent import model_node
from app.agent.context import WorkspaceContext
from app.agent.workflow.graph import build_workflow
from app.agent.workflow.selftest import completing, evaluate, kind, nonempty
from app.persistence.trace import extract_tool_calls


def call(name, cid, **args):
    return AIMessage(content="", tool_calls=[{"name": name, "id": cid, "args": args}])


class SelfTestFlow(unittest.TestCase):
    def test_real_failure_fix_and_freshness(self):
        model = Mock()
        model.bind_tools.return_value = model
        argv = [sys.executable, "-B", "-m", "unittest", "test_calc"]
        model.invoke.side_effect = [
            call(
                "create_file",
                "new",
                relative_path="calc.py",
                content="def double(n):\n    return n + 1\n",
            ),
            AIMessage(content="premature"),
            call("run_command", "bad", argv=argv),
            AIMessage(content="premature again"),
            call(
                "replace_text",
                "fix",
                relative_path="calc.py",
                old_text="n + 1",
                new_text="n * 2",
            ),
            call("run_command", "good", argv=argv),
            AIMessage(content="verified"),
        ]
        with (
            TemporaryDirectory() as folder,
            patch.object(model_node, "model", model),
            patch.object(model_node, "base_model", model),
        ):
            root = Path(folder).resolve()
            (root / "test_calc.py").write_text(
                "import unittest, calc\nclass Check(unittest.TestCase):\n    def test_double(self): self.assertEqual(calc.double(3),6)\n",
                encoding="utf8",
            )
            result = build_workflow().invoke(
                {"messages": [HumanMessage(content="实现 double")], "model_calls": 0},
                config={"recursion_limit": 50},
                context=WorkspaceContext(root=root, permission_mode="full"),
            )
            records = extract_tool_calls(result["messages"])
            self.assertEqual(
                [r["status"] for r in records],
                ["success", "failed", "success", "success"],
                records,
            )
            self.assertEqual(result["messages"][-1].content, "verified")
            self.assertEqual(result["self_test"]["evidence"], "good")
            self.assertNotIn("premature", [m.content for m in result["messages"]])
            self.assertIn(
                "test_calc.py", model.invoke.call_args_list[1].args[0][0].content
            )
            (root / "calc.py").write_text("def double(n): return 0\n", encoding="utf8")
            self.assertEqual(evaluate(result, root).status, "stale")

    def test_opt_out_and_empty_results(self):
        state = {
            "messages": [
                HumanMessage(content="改代码，先不要运行测试"),
                call("create_file", "edit", relative_path="a.py", content="pass"),
                ToolMessage(content="ok", tool_call_id="edit"),
            ]
        }
        self.assertEqual(evaluate(state, Path.cwd()).status, "skipped")
        self.assertTrue(
            completing(
                [
                    {
                        "name": "update_plan",
                        "args": {"plan": [{"step": "改代码", "status": "completed"}]},
                    }
                ],
                [],
            )
        )
        self.assertFalse(nonempty("Ran 2 tests\nOK (skipped=2)"))
        self.assertFalse(nonempty("0 passed"))
        self.assertFalse(kind(["echo", "pytest", "1 passed"]))
        self.assertFalse(kind(["pytest", "--collect-only"]))
        self.assertEqual(
            kind(["python", "-c", "from calc import double; assert double(2)==4"]),
            "smoke",
        )
