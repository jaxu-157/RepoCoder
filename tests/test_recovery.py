"""Exercise the checkpoint boundary around a real LangGraph ToolNode."""

import tempfile
import unittest
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from app.agent.workflow.recovery import recover_pending_tools


class RecoveryBoundaryTests(unittest.TestCase):
    def _workflow(self, checkpointer, marker: Path, executions: list[int], crash: list[bool]):
        @tool
        def append_marker() -> str:
            """Append one marker to a file in the temporary test directory."""
            executions.append(1)
            with marker.open("a", encoding="utf-8") as file:
                file.write("X")
            if crash[0]:
                crash[0] = False
                raise KeyboardInterrupt("simulated stop after the file write")
            return "written"

        def model(state: MessagesState) -> dict:
            if isinstance(state["messages"][-1], ToolMessage):
                return {"messages": [AIMessage(content="done")]}
            return {"messages": [AIMessage(content="", tool_calls=[{
                "name": "append_marker", "args": {},
                "id": "call-1", "type": "tool_call",
            }])]}

        workflow = StateGraph(MessagesState)
        workflow.add_node("model", model)
        workflow.add_node("tools", ToolNode([append_marker], handle_tool_errors=True))
        workflow.add_edge(START, "model")
        workflow.add_conditional_edges(
            "model", tools_condition, {"tools": "tools", "__end__": END}
        )
        workflow.add_edge("tools", "model")
        return workflow.compile(checkpointer=checkpointer)

    def test_resume_before_tool_executes_it_once(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            database = path / "checkpoints.db"
            marker = path / "marker.txt"
            executions, crash = [], [False]
            config = {"configurable": {"thread_id": "before-tool"}}

            with SqliteSaver.from_conn_string(str(database)) as saver:
                graph = self._workflow(saver, marker, executions, crash)
                stream = graph.stream(
                    {"messages": [HumanMessage(content="write")]},
                    config=config, stream_mode="updates",
                )
                next(stream)  # Model result is checkpointed; tools have not run.
                stream.close()
                self.assertEqual(graph.get_state(config).next, ("tools",))
                self.assertFalse(marker.exists())

            with SqliteSaver.from_conn_string(str(database)) as saver:
                graph = self._workflow(saver, marker, executions, crash)
                result = graph.invoke(None, config=config)

            self.assertEqual(marker.read_text(encoding="utf-8"), "X")
            self.assertEqual(len(executions), 1)
            self.assertEqual(result["messages"][-1].content, "done")

    def test_resume_after_effect_before_checkpoint_reexecutes_tool(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            database = path / "checkpoints.db"
            marker = path / "marker.txt"
            executions, crash = [], [True]
            config = {"configurable": {"thread_id": "after-effect"}}

            with SqliteSaver.from_conn_string(str(database)) as saver:
                graph = self._workflow(saver, marker, executions, crash)
                with self.assertRaises(KeyboardInterrupt):
                    graph.invoke(
                        {"messages": [HumanMessage(content="write")]},
                        config=config,
                    )
                self.assertEqual(marker.read_text(encoding="utf-8"), "X")
                self.assertEqual(graph.get_state(config).next, ("tools",))

            with SqliteSaver.from_conn_string(str(database)) as saver:
                graph = self._workflow(saver, marker, executions, crash)
                result = graph.invoke(None, config=config)

            self.assertEqual(marker.read_text(encoding="utf-8"), "XX")
            self.assertEqual(len(executions), 2)
            self.assertEqual(result["messages"][-1].content, "done")

    def test_guard_skips_uncertain_write_and_keeps_tool_call_matched(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            database = path / "checkpoints.db"
            marker = path / "marker.txt"
            executions, crash = [], [True]
            config = {"configurable": {"thread_id": "guarded"}}

            with SqliteSaver.from_conn_string(str(database)) as saver:
                graph = self._workflow(saver, marker, executions, crash)
                with self.assertRaises(KeyboardInterrupt):
                    graph.invoke(
                        {"messages": [HumanMessage(content="write")]},
                        config=config,
                    )

            with SqliteSaver.from_conn_string(str(database)) as saver:
                graph = self._workflow(saver, marker, executions, crash)
                snapshot = graph.get_state(config)
                self.assertTrue(recover_pending_tools(graph, config, snapshot))
                self.assertEqual(graph.get_state(config).next, ("model",))
                guarded_state = graph.get_state(config).values
                self.assertIsInstance(guarded_state["messages"][-1], ToolMessage)
                self.assertEqual(guarded_state["messages"][-1].status, "error")
                self.assertEqual(guarded_state["messages"][-1].tool_call_id, "call-1")
                result = graph.invoke(None, config=config)

            self.assertEqual(marker.read_text(encoding="utf-8"), "X")
            self.assertEqual(len(executions), 1)
            self.assertEqual(result["messages"][-1].content, "done")


if __name__ == "__main__":
    unittest.main()
