import tempfile
import unittest
from pathlib import Path

from app.agent.context.index import navigate
from app.agent.workflow.ledger import evaluate_ledger, upsert_stage_entries
from app.tools.builtin.files import read_file


class StageLedgerAndReadTests(unittest.TestCase):
    def test_stage_ledger_tracks_test_functions_and_incremental_invalidation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "tests").mkdir()
            (root / "src" / "core.py").write_text("def run():\n    return 1\n", encoding="utf-8")
            (root / "tests" / "test_core.py").write_text(
                "def test_cli():\n    assert True\n\ndef test_envvar():\n    assert True\n",
                encoding="utf-8",
            )
            (root / "README.md").write_text("# Doc\n", encoding="utf-8")

            stage_records = [
                {
                    "tool_call_id": "call_edit",
                    "tool_name": "create_file",
                    "arguments": {"relative_path": "tests/test_core.py"},
                    "result": "已创建 tests/test_core.py",
                    "status": "success",
                },
                {
                    "tool_call_id": "call_core",
                    "tool_name": "replace_text",
                    "arguments": {"relative_path": "src/core.py"},
                    "result": "已修改 src/core.py",
                    "status": "success",
                },
                {
                    "tool_call_id": "call_pytest",
                    "tool_name": "run_command",
                    "arguments": {"argv": ["python", "-m", "pytest", "-q"]},
                    "result": '{"exit_code": 0, "stdout": "2 passed in 0.05s", "stderr": "", "status": "completed"}',
                    "status": "success",
                },
            ]

            ledger = upsert_stage_entries(
                [],
                [
                    {"step": "基线测试通过", "status": "completed", "evidence": "2 passed"},
                    {"step": "实现核心功能并新增测试", "status": "completed", "evidence": "2 passed"},
                ],
                stage_records,
                stage_records,
                root,
            )
            self.assertEqual(len(ledger), 2)
            self.assertTrue(ledger[0]["is_historical"])
            self.assertFalse(ledger[1]["is_historical"])
            self.assertIn("tests/test_core.py::test_envvar", ledger[1]["test_functions"])

            # Doc-only edits do not invalidate code/test stage
            (root / "README.md").write_text("# Updated doc\n", encoding="utf-8")
            evaluated = evaluate_ledger(ledger, root)
            self.assertEqual(evaluated[0]["status"], "valid")
            self.assertEqual(evaluated[1]["status"], "valid")

            # Editing tracked code invalidates code stage, while historical baseline stays valid
            (root / "src" / "core.py").write_text("def run():\n    return 2\n", encoding="utf-8")
            evaluated2 = evaluate_ledger(ledger, root)
            self.assertEqual(evaluated2[0]["status"], "valid")
            self.assertEqual(evaluated2[1]["status"], "needs_recheck")
            self.assertIn("src/core.py", evaluated2[1]["invalidated_by"])

    def test_small_file_auto_expand_and_symbol_source_line_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lines = ["def alpha():"] + [f"    x = {i}" for i in range(1, 160)] + ["    return x"]
            (root / "mod.py").write_text("\n".join(lines) + "\n", encoding="utf-8")

            # Small file (<= 250 lines) auto-expands even when caller asks for 30 lines
            out = read_file(root, "mod.py", start_line=10, max_lines=30)
            self.assertIn("# mod.py (lines 1-161 of 161)", out)
            self.assertIn("1 | def alpha():", out)
            self.assertIn("161 |     return x", out)

            # code_symbol(action="source") merges adjacent chunks and includes line numbers
            res = navigate(root, "source", symbol="alpha", path="mod.py")
            self.assertEqual(len(res["matches"]), 1)
            match = res["matches"][0]
            self.assertEqual(match["start"], 1)
            self.assertEqual(match["end"], 161)
            self.assertIn("1 | def alpha():", match["text"])
            self.assertIn("161 |     return x", match["text"])


if __name__ == "__main__":
    unittest.main()
