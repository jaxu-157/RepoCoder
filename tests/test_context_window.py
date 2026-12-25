import os
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent.context import window as context_window
from app.agent.context import WorkspaceContext


class ContextWindowTests(unittest.TestCase):
    def test_tool_output_is_bounded_only_in_model_view(self):
        original = ToolMessage(content="x" * 100, tool_call_id="call-1")

        with patch.object(context_window, "MAX_TOOL_RESULT_CHARS", 20):
            viewed = context_window.model_view([original])[0]

        self.assertEqual(original.content, "x" * 100)
        self.assertLess(len(viewed.content), 100)
        self.assertEqual(viewed.tool_call_id, "call-1")

    def test_compaction_boundary_keeps_tool_call_with_its_result(self):
        messages = [
            HumanMessage(content="old"),
            AIMessage(content="", tool_calls=[{
                "name": "read_file", "args": {"relative_path": "a.py"},
                "id": "call-1", "type": "tool_call",
            }]),
            ToolMessage(content="result", tool_call_id="call-1"),
        ]

        with patch.object(context_window, "COMPACT_AT_TOKENS", 1), patch.object(
            context_window, "KEEP_RECENT_TOKENS", 1
        ):
            cut = context_window.choose_compaction_boundary(messages, 0)

        self.assertEqual(cut, 1)

    def test_compaction_advances_past_complete_tool_batch_when_tail_is_large(self):
        messages = [
            AIMessage(content="", tool_calls=[{
                "name": "read_file", "args": {"relative_path": "a.py"},
                "id": "call-1", "type": "tool_call",
            }]),
            ToolMessage(content="a" * 100, tool_call_id="call-1"),
            AIMessage(content="", tool_calls=[{
                "name": "read_file", "args": {"relative_path": "b.py"},
                "id": "call-2", "type": "tool_call",
            }]),
            ToolMessage(content="b" * 100, tool_call_id="call-2"),
        ]
        with patch.object(context_window, "COMPACT_AT_TOKENS", 1), patch.object(
            context_window, "KEEP_RECENT_TOKENS", 10000
        ):
            cut = context_window.choose_compaction_boundary(messages, 0)
        self.assertEqual(cut, 2)

    def test_full_request_over_budget_triggers_another_compaction(self):
        from app.agent import model_node as agent

        class FakeModel:
            def __init__(self):
                self.request = None

            def invoke(self, messages):
                self.request = messages
                return AIMessage(content="done")

        fake = FakeModel()
        state = {
            "messages": [HumanMessage(content="old"), HumanMessage(content="new")],
            "model_calls": 0, "task_mode": True,
            "context_summary": "", "summarized_message_count": 0,
        }
        runtime = SimpleNamespace(context=WorkspaceContext(
            root=Path("."), max_model_calls=10, objective="goal"
        ))

        def count(messages, tools=None):
            return 100 if len(messages) > 2 else 10

        with patch.object(agent, "model", fake), patch.object(
            agent, "estimated_tokens", side_effect=count
        ), patch.object(agent, "MAX_MODEL_INPUT_TOKENS", 50), patch.object(
            agent, "choose_compaction_boundary", side_effect=[0, 1]
        ) as choose, patch.object(agent, "summarize_history", return_value="old summary"):
            result = agent.call_model(state, runtime)

        self.assertTrue(choose.call_args_list[-1].kwargs["force"])
        self.assertEqual(result["summarized_message_count"], 1)
        self.assertEqual(result["model_calls"], 2)
        self.assertIn("old summary", fake.request[0].content)
        self.assertEqual(fake.request[1].content, "new")

    def test_model_receives_summary_and_recent_messages_only(self):
        # Model objects are created when app.agent.model_node is imported; no network call is needed.
        with patch.dict(os.environ, {
            "REPOCODER_MODEL": "test-model",
            "REPOCODER_API_KEY": "test-key",
            "REPOCODER_BASE_URL": "http://127.0.0.1:1",
            "ALL_PROXY": "",
            "HTTP_PROXY": "",
            "HTTPS_PROXY": "",
        }):
            from app.agent import model_node as agent

        class FakeModel:
            def __init__(self):
                self.request = None

            def invoke(self, messages):
                self.request = messages
                return AIMessage(content="done")

        fake = FakeModel()
        messages = [HumanMessage(content="old"), HumanMessage(content="new")]
        state = {
            "messages": messages,
            "model_calls": 0,
            "task_mode": True,
            "context_summary": "",
            "summarized_message_count": 0,
        }
        runtime = SimpleNamespace(context=WorkspaceContext(
            root=Path("."), max_model_calls=10, objective="goal"
        ))

        with patch.object(agent, "model", fake), patch.object(
            agent, "choose_compaction_boundary", return_value=1
        ), patch.object(agent, "summarize_history", return_value="old summary"):
            result = agent.call_model(state, runtime)

        self.assertEqual(result["context_summary"], "old summary")
        self.assertEqual(result["summarized_message_count"], 1)
        self.assertEqual(result["model_calls"], 2)
        self.assertEqual(messages[0].content, "old")
        self.assertEqual(fake.request[1].content, "new")
        self.assertNotIn("old", str(fake.request[1:]))
        self.assertIn("old summary", fake.request[0].content)

    def test_review_sends_only_recent_evidence(self):
        with patch.dict(os.environ, {
            "REPOCODER_MODEL": "test-model",
            "REPOCODER_API_KEY": "test-key",
            "REPOCODER_BASE_URL": "http://127.0.0.1:1",
            "ALL_PROXY": "",
            "HTTP_PROXY": "",
            "HTTPS_PROXY": "",
        }):
            from app.agent.workflow import review

        class FakeReviewModel:
            def __init__(self):
                self.request = None

            def invoke(self, messages):
                self.request = messages
                return review.ReviewResult(
                    decision="continue", checks=[], progress_summary="",
                    next_action="继续检查",
                )

        records = [
            {
                "tool_call_id": f"call-{i}", "tool_name": "read_file",
                "arguments": {}, "result": "x" * 5000, "status": "success",
            }
            for i in range(30)
        ]
        fake = FakeReviewModel()
        state = {
            "messages": [AIMessage(content="answer")],
            "model_calls": 1,
            "acceptance_criteria": [],
            "evidence_ids": [],
        }
        runtime = SimpleNamespace(context=WorkspaceContext(
            root=Path("."), max_model_calls=10, objective="goal"
        ))

        with patch.object(review, "review_model", fake), patch.object(
            review, "extract_tool_calls", return_value=records
        ):
            review.review_task(state, runtime)

        sent = json.loads(fake.request[1].content)["tool_calls"]
        self.assertEqual(len(sent), review.MAX_RECENT_EVIDENCE)
        self.assertEqual(sent[0]["tool_call_id"], f"call-{len(records) - review.MAX_RECENT_EVIDENCE}")
        self.assertLess(len(sent[0]["result"]), 5000)


if __name__ == "__main__":
    unittest.main()
