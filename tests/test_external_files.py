import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf
from docx import Document
from langchain.messages import AIMessage, ToolMessage
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode
from pptx import Presentation
from pptx.util import Inches

from app.persistence import db
from app.agent.context import WorkspaceContext
from app.security.external_files import grant_external_files, restore_external_files, selected_file
from app.agent.state import AgentState
from app.tools.registry import tools_for_context


def call_tool(context: WorkspaceContext, name: str, args: dict) -> ToolMessage:
    workflow = StateGraph(AgentState, context_schema=WorkspaceContext)
    workflow.add_node(
        "tools", ToolNode(tools_for_context(context), handle_tool_errors=True)
    )
    workflow.add_edge(START, "tools")
    workflow.add_edge("tools", END)
    result = workflow.compile().invoke(
        {
            "messages": [AIMessage(content="", tool_calls=[{
                "name": name, "args": args, "id": "external-call", "type": "tool_call",
            }])],
            "model_calls": 1,
        },
        context=context,
    )
    return result["messages"][-1]


class ExternalFileTests(unittest.TestCase):
    def test_grants_are_exact_and_persist_for_resumed_tasks(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "repo"
            root.mkdir()
            external = base / "notes.txt"
            external.write_text("before", encoding="utf-8")
            other = base / "other.txt"
            other.write_text("private", encoding="utf-8")
            grants = grant_external_files(root, [
                {"path": str(external), "mode": "read"},
                {"path": str(external), "mode": "write"},
            ])
            self.assertEqual(len(grants), 1)
            self.assertTrue(grants[0].writable)
            with self.assertRaises(ValueError):
                selected_file(grants, 1)

            with patch.object(db, "DB_PATH", base / "tasks.db"):
                task_id = db.create_task(
                    str(root), "读取资料", 10,
                    external_files=[grant.as_record() for grant in grants],
                )
                restored = restore_external_files(db.get_task(task_id)["external_files"])
            self.assertEqual(restored, grants)
            self.assertEqual(restored[0].checked_path(), external)

    def test_external_grants_allow_sandbox_commands_and_block_host_access(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "repo"
            root.mkdir()
            external = base / "notes.txt"
            external.write_text("before\n", encoding="utf-8")

            read_grants = grant_external_files(root, [
                {"path": str(external), "mode": "read"},
            ])
            context = WorkspaceContext(root=root, task_id=1, external_files=read_grants)
            names = {tool.name for tool in tools_for_context(context)}
            self.assertIn("read_external_file", names)
            self.assertNotIn("replace_external_text", names)
            self.assertIn("run_command", names)
            self.assertNotIn("create_task_tool_draft", names)
            marker = base / "should_not_exist.txt"
            blocked = call_tool(context, "run_command", {
                "argv": ["python", "-c", f"open({str(marker)!r}, 'w').close()"],
                "host_access": True, "reason": "测试宿主访问限制",
            })
            self.assertEqual(blocked.status, "error")
            self.assertFalse(marker.exists())
            with self.assertRaises(PermissionError):
                selected_file(read_grants, 0, for_write=True)
            result = call_tool(context, "read_external_file", {"file_id": 0})
            self.assertEqual(result.status, "success")
            self.assertIn("before", result.content)
            escaped = call_tool(context, "read_file", {
                "relative_path": str(external),
            })
            self.assertEqual(escaped.status, "error")

            write_grants = grant_external_files(root, [
                {"path": str(external), "mode": "write"},
            ])
            write_context = WorkspaceContext(root=root, external_files=write_grants)
            result = call_tool(write_context, "replace_external_text", {
                "file_id": 0, "old_text": "before", "new_text": "after",
            })
            self.assertEqual(result.status, "success")
            self.assertEqual(external.read_text(encoding="utf-8"), "after\n")

    def test_selected_pdf_docx_and_pptx_use_existing_readers(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "repo"
            root.mkdir()
            pdf_path = base / "reference.pdf"
            document = pymupdf.open()
            document.new_page().insert_text((72, 72), "PDF evidence")
            document.save(pdf_path)
            document.close()

            docx_path = base / "reference.docx"
            word = Document()
            word.add_paragraph("DOCX evidence")
            word.save(docx_path)

            pptx_path = base / "reference.pptx"
            slides = Presentation()
            slide = slides.slides.add_slide(slides.slide_layouts[6])
            slide.shapes.add_textbox(
                Inches(1), Inches(1), Inches(4), Inches(1)
            ).text = "PPTX evidence"
            slides.save(pptx_path)

            grants = grant_external_files(root, [
                {"path": str(path), "mode": "read"}
                for path in (pdf_path, docx_path, pptx_path)
            ])
            context = WorkspaceContext(root=root, external_files=grants)
            for file_id, expected in enumerate((
                "PDF evidence", "DOCX evidence", "PPTX evidence"
            )):
                with self.subTest(expected=expected):
                    result = call_tool(context, "read_external_file", {
                        "file_id": file_id,
                    })
                    self.assertEqual(result.status, "success")
                    self.assertIn(expected, result.content)


if __name__ == "__main__":
    unittest.main()
