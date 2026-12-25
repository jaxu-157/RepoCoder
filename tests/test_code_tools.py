import tempfile
import unittest
from pathlib import Path

from langchain_core.messages import ToolMessage

from app.tools.builtin.edit import _replace_once, _suggest_similar_path
from app.tools.builtin.files import list_files, read_file, search_text
from app.tools.builtin.shell import _utf8_env


class CodeToolsTests(unittest.TestCase):
    def test_read_file_compact_and_500_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p = root / "big.py"
            p.write_text("\n".join(f"x_{i} = {i}" for i in range(1, 351)) + "\n", encoding="utf-8")

            out = read_file(root, "big.py", start_line=1, max_lines=300)
            self.assertIn("# big.py (lines 1-300 of 350)", out)
            self.assertIn("1 | x_1 = 1", out)
            self.assertIn("300 | x_300 = 300", out)
            self.assertIn("start_line=301", out)

            with self.assertRaises(ValueError):
                read_file(root, "big.py", start_line=1, max_lines=501)

    def test_search_text_filters_regex_context_and_files_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sub").mkdir()
            (root / "sub" / "a.py").write_text("alpha\ndef TargetFunc():\n    return 1\nomega\n", encoding="utf-8")
            (root / "sub" / "b.md").write_text("targetfunc in docs\n", encoding="utf-8")

            hits = search_text(root, r"def\s+target\w+", path="sub", glob="*.py", is_regex=True, case_insensitive=True, context_lines=1)
            self.assertIn("--- sub/a.py:1-3 ---", hits)
            self.assertIn(">2 | def TargetFunc():", hits)
            self.assertNotIn("b.md", hits)

            files_hit = search_text(root, "targetfunc", path="sub", case_insensitive=True, files_only=True)
            self.assertIn("sub/a.py (1 hits)", files_hit)
            self.assertIn("sub/b.md (1 hits)", files_hit)

    def test_list_files_path_and_glob(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("", encoding="utf-8")
            (root / "src" / "b.txt").write_text("", encoding="utf-8")
            self.assertEqual(list_files(root, path="src", glob="*.py"), ["src/a.py"])

    def test_edit_line_range_and_diagnostics(self):
        text = "a = 1\nb = 2\na = 1\nc = 3\n"
        # Multiple matches list line numbers
        with self.assertRaises(ValueError) as ctx:
            _replace_once(text, "a = 1", "a = 9")
        self.assertIn("1, 3", str(ctx.exception))

        # Scoping with start_line/end_line succeeds
        updated = _replace_once(text, "a = 1", "a = 9", start_line=3, end_line=4)
        self.assertEqual(updated, "a = 1\nb = 2\na = 9\nc = 3\n")

        # 0-match provides closest line hint
        with self.assertRaises(ValueError) as ctx2:
            _replace_once(text, "b = 200", "b = 3")
        self.assertIn("最接近位置", str(ctx2.exception))

    def test_suggest_similar_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "click" / "src" / "click").mkdir(parents=True)
            (root / "click" / "src" / "click" / "core.py").write_text("", encoding="utf-8")
            hint = _suggest_similar_path(root, "src/click/core.py")
            self.assertIn("click/src/click/core.py", hint)

    def test_utf8_env_defaults(self):
        env = _utf8_env({"PATH": "x"})
        self.assertEqual(env["PYTHONUTF8"], "1")
        self.assertEqual(env["PYTHONIOENCODING"], "utf-8")


if __name__ == "__main__":
    unittest.main()
