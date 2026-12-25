import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.agent.workflow import progress
from app.execution.jobs import Job
from app.tools.builtin.shell import _resolve_cwd, run_full_command


class ShellCwdTests(unittest.TestCase):
    def test_resolve_cwd_validates_inside_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sub = root / "click"
            sub.mkdir()

            self.assertEqual(_resolve_cwd(root, ""), root)
            self.assertEqual(_resolve_cwd(root, "."), root)
            self.assertEqual(_resolve_cwd(root, "click"), sub)

            with self.assertRaises(ValueError):
                _resolve_cwd(root, "../outside")
            with self.assertRaises(ValueError):
                _resolve_cwd(root, "does_not_exist")

    def test_run_full_command_uses_sub_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            sub = root / "click"
            sub.mkdir()

            result = run_full_command(
                root,
                [sys.executable, "-c", "import os; print(os.getcwd())"],
                15,
                cwd="click",
            )
            self.assertEqual(result["exit_code"], 0, result)
            self.assertEqual(Path(result["stdout"].strip()).resolve(), sub)

    def test_progress_action_and_job_key_distinguish_cwd(self):
        a1 = progress.action("run_command", {"argv": ["pytest"], "cwd": ""})
        a2 = progress.action("run_command", {"argv": ["pytest"], "cwd": "click"})
        self.assertNotEqual(a1, a2)

        rt = SimpleNamespace(
            context=SimpleNamespace(task_id=1, run_id=1),
            tool_call_id="call-1",
        )
        j1 = Job(rt, ["pytest"], cwd="")
        j2 = Job(rt, ["pytest"], cwd="click")
        self.assertNotEqual(j1.command_key, j2.command_key)
        self.assertTrue(j2.label.startswith("[click] "))


if __name__ == "__main__":
    unittest.main()
