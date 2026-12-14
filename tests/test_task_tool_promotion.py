import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage

import cli
from app.agent import model_node
from app.agent.context import WorkspaceContext
from app.gui.server import create_app
from app.persistence import db
from app.tools.dynamic import promotion, store
from app.tools.registry import tools_for_context


SOURCE = """from pathlib import Path

def run(args):
    return Path(args["path"]).read_text(encoding="utf-8").splitlines()
"""
PARAMETERS = {"type": "object", "properties": {"path": {"type": "string"}},
              "required": ["path"]}
CASES = [
    {"files": {"docs/a.txt": "hello"}, "args": {"path": "docs/a.txt"}, "expected": ["hello"]},
    {"files": {"docs/a.txt": "world"}, "args": {"path": "docs/a.txt"}, "expected": ["world"]},
]


class TaskToolPromotionTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = root
        self.enterContext(patch.object(store, "TOOL_ROOT", root / "task_tools"))
        self.enterContext(patch.object(promotion, "SHARED_ROOT", root / "shared_tools"))
        self.enterContext(patch.object(db, "DB_PATH", root / "repocoder.db"))
        self.task_id = db.create_task(str(root), "分析文档", 10)

    def create_tool(self, cases=CASES):
        path = store.save_tool_draft(self.task_id, "lines", "读取文件行", PARAMETERS, SOURCE)
        store.save_tool_tests(self.task_id, "lines", cases)
        return path

    def test_cli_review_then_gui_publish_survives_removal_and_binds_for_quick_chat(self):
        directory = self.create_tool()
        store.activate_tool_draft(self.task_id, "lines")
        session = cli.InteractiveSession(None)
        session.task_id = self.task_id
        with patch("builtins.input", return_value="n"), patch("builtins.print") as output:
            session._handle("/promote lines")
            self.assertIn("def run(args)", str(output.call_args_list))
        self.assertEqual(promotion.shared_tool_specs(), [])

        url = f"/api/tasks/{self.task_id}/task-tools"
        headers = {"X-RepoCoder-Workbench": "1"}
        with TestClient(create_app(), base_url="http://localhost", headers=headers) as client:
            self.assertEqual(client.get(url).json(), ["lines"])
            review = client.get(url + "/lines").json()
            refused = client.post(url + "/lines/promote", json={"digest": "0" * 64})
            self.assertEqual(refused.status_code, 400)
            published = client.post(url + "/lines/promote", json={"digest": review["digest"]})
            self.assertEqual(published.status_code, 201, published.text)
            self.assertEqual(published.json()["name"], "shared_lines")
            duplicate = client.post(url + "/lines/promote", json={"digest": review["digest"]})
            self.assertEqual(duplicate.status_code, 400)

        manifest_path = promotion.SHARED_ROOT / "shared_lines" / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(set(manifest), {"name", "description", "parameters", "status"})
        shutil.rmtree(directory.parent)
        other = self.root / "other"
        other.mkdir()
        (other / "notes.txt").write_text("another task", encoding="utf-8")
        context = WorkspaceContext(root=other, task_id=self.task_id + 1)
        tools = {tool.name: tool for tool in tools_for_context(context)}
        self.assertNotIn("lines", tools)
        self.assertEqual(json.loads(tools["shared_lines"].invoke({"path": "notes.txt"})),
                         ["another task"])

        model = Mock()
        model.bind_tools.return_value.invoke.return_value = AIMessage(content="ready")
        with patch.object(model_node, "base_model", model):
            model_node.call_model({"messages": [HumanMessage(content="hi")], "model_calls": 0},
                                  SimpleNamespace(context=WorkspaceContext(root=other)))
        self.assertIn("shared_lines", [tool.name for tool in model.bind_tools.call_args.args[0]])

    def test_rejects_duplicate_inputs_and_failed_retest(self):
        directory = self.create_tool([CASES[0], CASES[0]])
        store.activate_tool_draft(self.task_id, "lines")
        with self.assertRaisesRegex(ValueError, "至少两组"):
            promotion.review_task_tool(self.task_id, "lines")

        tests_path = directory / "tests.json"
        tests_path.write_text(json.dumps([CASES[0], {**CASES[1], "expected": []}]),
                              encoding="utf-8")
        review = promotion.review_task_tool(self.task_id, "lines")
        with self.assertRaisesRegex(ValueError, "测试结果不符"):
            promotion.promote_task_tool(self.task_id, "lines", review["digest"])
        self.assertEqual(promotion.shared_tool_specs(), [])

    def test_rejects_fixture_outside_workspace(self):
        with self.assertRaisesRegex(ValueError, "无效的相对文件路径"):
            store.validate_tool_tests([{**CASES[0], "files": {"../outside.txt": "text"}}])
