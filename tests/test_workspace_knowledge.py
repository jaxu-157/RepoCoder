"""Offline coverage of workspace recovery, scoped context and retrieval."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from langchain.messages import AIMessage, ToolMessage

from app.agent import model_node
from app.agent.context import WorkspaceContext, artifacts, memory, window
from app.agent.context.index import navigate
from app.agent.context.retrieval import search
from app.execution import runner, snapshots
from app.gui.server import create_app
from app.integrations.mcp import MCPCatalog
from app.persistence import db
from app.tools.builtin.edit import replace_text, create_file
from app.tools.knowledge import for_child


class WorkspaceKnowledgeTests(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = base / "project"
        self.root.mkdir()
        self.enterContext(patch.object(db, "DB_PATH", base / "runs.db"))
        self.enterContext(patch.object(runner, "CHECKPOINT_DB", base / "checkpoint.db"))
        self.enterContext(patch.object(runner, "load_mcp_catalog", return_value=MCPCatalog((), {}, "")))

    def test_real_turn_and_ui_undo_protect_local_edits(self):
        root = self.root
        original = b"# dirty\r\nx = 7\r\n"
        path = root/"file.py"
        path.write_bytes(original)
        memory.change(root,"add",body="Language: zh")
        model = Mock()
        model.invoke.side_effect = [
            AIMessage(content="",tool_calls=[dict(name="replace_text",id="edit",args={
                "relative_path":"file.py","old_text":"x = 7","new_text":"x = 9"})]),
            AIMessage(content="done")]
        with patch.object(model_node, "model", model):
            runner.run_agent("edit",str(root))
        self.assertIn("Language: zh",str(model.invoke.call_args.args[0]))
        with TestClient(create_app(detached=True),base_url="http://localhost",
                        headers={"X-RepoCoder-Workbench":"1"}) as api:
            rows = api.get("/api/runs/1/snapshot").json()["files"]
            self.assertEqual(rows[0]["actors"],[1])
            self.assertFalse(rows[0]["candidate"])
            self.assertIn("x = 9",api.get("/api/runs/1/snapshot?path=file.py").json()["patch"])
            current = path.read_bytes()
            path.write_text("user change")
            self.assertEqual(api.post("/api/runs/1/undo",json={}).status_code,400)
            self.assertEqual(path.read_text(),"user change")
            path.write_bytes(current)
            response = api.post("/api/runs/1/undo",json={})
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(path.read_bytes(),original)

    def test_new_files_deletion_and_unattributed_commands(self):
        root=self.root
        (root/"old.txt").write_bytes(b"old")
        with snapshots.capture(root,9):
            create_file(root,"made.txt","made")
            (root/"old.txt").unlink()
        with self.assertRaises(ValueError):
            snapshots.restore(root,9)
        self.assertTrue((root/"made.txt").exists())
        snapshots.restore(root,9,"old.txt",allow_candidate=True)
        self.assertEqual((root/"old.txt").read_bytes(),b"old")
        snapshots.restore(root,9)
        self.assertFalse((root/"made.txt").exists())

    def test_long_log_middle_and_stale_file(self):
        ctx=WorkspaceContext(root=self.root,task_id=12,run_id=18)
        log = "before\n"*3000+"unique-error-51\n"+"after\n"*3000
        with patch.object(artifacts,"owner") as current:
            current.get.return_value = ctx
            result=artifacts.command_output(Mock(stdout=log,stderr="",returncode=0))
        ref = result["artifact_id"]
        self.assertIn("unique-error-51", artifacts.read(ctx,ref,keyword="unique-error")["text"])
        with self.assertRaises(ValueError):
            artifacts.read(WorkspaceContext(root=self.root,task_id=13),ref)
        p=self.root/"old.py"
        p.write_text("old")
        m=ToolMessage(content="old",tool_call_id="read")
        artifacts.annotate(ctx,[{"id":"read","name":"read_file","args":{"relative_path":"old.py"}}],{"messages":[m]})
        p.write_text("new")
        self.assertNotIn("版本",m.content)
        self.assertIn("失效",window.model_view([m],self.root)[0].content)

    def test_hybrid_navigation_refresh_and_child_scope(self):
        root=self.root
        file=root/"auth.py"
        file.write_text("class Account:\n def login(self): return 7\nclass Other:\n def login(self): return 8")
        (root/"client.jsx").write_text("export const LoginPage = () => <div/>")
        (root/"README.md").write_text("# Access\nPassword authentication for account login.")
        (root/".gitignore").write_text("hidden.py\n")
        (root/"hidden.py").write_text("def login_secret(): pass")
        ctx=WorkspaceContext(root=root)
        child={t.name:t for t in for_child(ctx)}
        result=child["code_symbol"].invoke({"symbol":"Account.login","action":"definition"})
        self.assertEqual(result["total"],1)
        self.assertEqual(navigate(root,"definition","LoginPage")["total"],1)
        hits=search(root,"authentication",limit=10)["results"]
        self.assertIn("auth.py",{h["path"] for h in hits if "lsa" in h["ranks"]})
        self.assertNotIn("hidden.py",{h["path"] for h in navigate(root,"map")["matches"]})
        with snapshots.capture(root,10):
            replace_text(root,"auth.py","Account","Updated")
        self.assertEqual(navigate(root,"definition","Account.login")["total"],0)
        snapshots.restore(root,10)
        self.assertEqual(navigate(root,"definition","Updated.login")["total"],0)

    def test_preference_correction_isolation_and_candidate(self):
        root=self.root
        memory.change(root,"add","global","environment: base")
        memory.change(root,"add","project","environment: ml")
        local=memory.recall(root,"base")
        self.assertEqual([r["body"] for r in local],["environment: ml"])
        self.assertEqual(memory.recall(root.parent,"environment")[0]["body"],"environment: base")
        memory.change(root,"edit",body="environment: test",identifier=local[0]["id"])
        self.assertEqual(memory.recall(root,"environment")[0]["body"],"environment: test")
        memory.learn(root,10,[dict(tool_name="run_command",arguments={"argv":["pytest"]},
                                   status="success",result={"exit_code":0,"stdout":"1 passed"})])
        item = next(r for r in memory.listing(root)["items"] if r["state"]=="candidate")
        self.assertNotIn("pytest",str(memory.recall(root,"pytest")))
        memory.change(root,"accept",identifier=item["id"])
        self.assertIn("pytest",str(memory.recall(root,"pytest")))
        memory.change(root,"delete",identifier=item["id"])
        memory.change(root,"disable","project")
        self.assertNotIn("environment: test",str(memory.recall(root,"pytest")))
        self.assertNotIn("pytest",str(memory.listing(root)))
