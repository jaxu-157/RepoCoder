import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from langchain.messages import AIMessage, HumanMessage

from app.integrations import skills
from app.agent.context import WorkspaceContext
from app.security.external_files import ExternalFileGrant
from app.tools.registry import tools_for_context


class SkillTests(unittest.TestCase):
    def make_skill(self, root: Path) -> None:
        directory = root / "fix-python"
        directory.mkdir()
        (directory / "SKILL.md").write_text(
            "---\nname: fix-python\n"
            "description: Fix a Python traceback.\n---\n"
            "Read the failing test before editing.\n",
            encoding="utf-8",
        )
        (directory / "references").mkdir()
        (directory / "references" / "notes.md").write_text(
            "Reference details", encoding="utf-8"
        )

    def test_catalog_is_short_and_skill_body_is_loaded_on_demand(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_skill(root)
            with patch.object(skills, "SKILLS_ROOT", root):
                catalog = skills.skill_catalog()
                self.assertIn("Fix a Python traceback", catalog)
                self.assertNotIn("Read the failing test", catalog)
                loaded = skills.load_skill("fix-python")
                self.assertIn("Read the failing test", loaded["content"])
                resource = skills.read_skill_resource(
                    "fix-python", "references/notes.md"
                )
                self.assertEqual(resource["content"], "Reference details")
                with self.assertRaises(ValueError):
                    skills.read_skill_resource("fix-python", "../../secret.txt")

    def test_task_skill_loads_through_agent_tools_and_stays_in_its_task(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            general = root / "general"
            general.mkdir()
            self.make_skill(general)
            private = root / "task_skills" / "7"
            private.mkdir(parents=True)
            self.make_skill(private)
            skill = private / "fix-python"
            (skill / "SKILL.md").write_text(
                "---\nname: fix-python\ndescription: Task release workflow.\n---\n"
                "Use the release checklist.\n", encoding="utf-8",
            )
            (skill / "references" / "notes.md").write_text("Only task 7", encoding="utf-8")

            with patch.object(skills, "SKILLS_ROOT", general), patch.object(
                skills, "TASK_SKILLS_ROOT", private.parent
            ):
                self.assertIn("Task release workflow", skills.skill_catalog(7))
                self.assertNotIn("Task release workflow", skills.skill_catalog(8))
                self.assertNotIn("Task release workflow", skills.skill_catalog())
                explicit = skills.explicitly_requested_skills([HumanMessage(content="$fix-python")], 7)
                self.assertIn("Use the release checklist", explicit[0]["content"])

                from app.agent.workflow.graph import execute_tools
                from langgraph.graph import START, StateGraph
                from app.agent.state import AgentState

                graph = StateGraph(AgentState, context_schema=WorkspaceContext)
                graph.add_node("tools", execute_tools)
                graph.add_edge(START, "tools")
                compiled = graph.compile()
                request = {"messages": [AIMessage(content="", tool_calls=[
                    {"name": "load_skill", "args": {"name": "fix-python"}, "id": "call-skill"},
                    {"name": "read_skill_resource", "args": {
                        "name": "fix-python", "relative_path": "references/notes.md",
                    }, "id": "call-resource"},
                ])]}
                for task_id, expected in ((7, "Only task 7"), (8, "Reference details")):
                    result = compiled.invoke(request, context=WorkspaceContext(root=root, task_id=task_id))
                    messages = {msg.tool_call_id: json.loads(msg.content)
                                for msg in result["messages"][1:]}
                    self.assertEqual(messages["call-resource"]["content"], expected)
                    self.assertEqual("Use the release checklist" in messages["call-skill"]["content"],
                                     task_id == 7)

    def test_model_can_create_and_read_task_skill_without_overwriting_it(self):
        from app.agent.workflow.graph import execute_tools
        from app.agent.state import AgentState
        from langgraph.graph import START, StateGraph

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            context = WorkspaceContext(root=root, task_id=7)
            self.assertNotIn("create_task_skill", {tool.name for tool in tools_for_context(
                WorkspaceContext(root=root)
            )})
            graph = StateGraph(AgentState, context_schema=WorkspaceContext)
            graph.add_node("tools", execute_tools)
            graph.add_edge(START, "tools")
            compiled = graph.compile()

            def call(name, args):
                result = compiled.invoke({"messages": [AIMessage(content="", tool_calls=[
                    {"name": name, "args": args, "id": "call-skill"},
                ])]}, context=context)
                return result["messages"][-1]

            with patch.object(skills, "TASK_SKILLS_ROOT", root / "task_skills"), patch.object(
                skills, "SKILLS_ROOT", root / "general"
            ):
                args = {"name": "release-check", "description": "发布前的检查",
                        "instructions": "运行测试，再检查构建产物。"}
                self.assertEqual(call("create_task_skill", args).status, "success")
                self.assertIn("release-check", skills.skill_catalog(7))
                self.assertNotIn("release-check", skills.skill_catalog(8))
                self.assertNotIn("release-check", skills.skill_catalog())
                self.assertEqual(call("create_task_skill", {
                    **args, "instructions": "替换原有流程",
                }).status, "error")
                self.assertEqual(call("create_task_skill", {
                    **args, "name": "../outside",
                }).status, "error")
                loaded = json.loads(call("load_skill", {"name": args["name"]}).content)
                self.assertIn(args["instructions"], loaded["content"])
                self.assertTrue((root / "task_skills/7/release-check/SKILL.md").is_file())

    def test_skill_tools_remain_readable_with_external_materials(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            root.mkdir()
            external = Path(directory) / "input.txt"
            external.write_text("input", encoding="utf-8")
            context = WorkspaceContext(
                root=root,
                external_files=(ExternalFileGrant(external, external),),
            )
            names = {tool.name for tool in tools_for_context(context)}
            self.assertIn("load_skill", names)
            self.assertIn("read_skill_resource", names)
            self.assertIn("run_command", names)
            self.assertNotIn("create_task_tool_draft", names)

    def test_model_sees_catalog_without_full_instructions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_skill(root)
            with patch.dict(os.environ, {
                "REPOCODER_MODEL": "test-model",
                "REPOCODER_API_KEY": "test-key",
                "REPOCODER_BASE_URL": "http://127.0.0.1:1",
                "ALL_PROXY": "", "HTTP_PROXY": "", "HTTPS_PROXY": "",
            }):
                from app.agent import model_node as agent

            class FakeModel:
                def __init__(self):
                    self.messages = None

                def invoke(self, messages):
                    self.messages = messages
                    return AIMessage(content="done")

            fake = FakeModel()
            state = {
                "messages": [HumanMessage(content="Fix the Python traceback")],
                "model_calls": 0,
            }
            runtime = SimpleNamespace(context=WorkspaceContext(root=root))
            with patch.object(skills, "SKILLS_ROOT", root), patch.object(
                agent, "model", fake
            ):
                agent.call_model(state, runtime)
            prompt = fake.messages[0].content
            self.assertIn("fix-python", prompt)
            self.assertNotIn("Read the failing test", prompt)

            fake.messages = None
            state["messages"] = [HumanMessage(content="$fix-python 修复异常")]
            with patch.object(skills, "SKILLS_ROOT", root), patch.object(
                agent, "model", fake
            ):
                agent.call_model(state, runtime)
            self.assertIn("Read the failing test", fake.messages[1].content)
            self.assertEqual(fake.messages[2].content, "$fix-python 修复异常")

    def test_skill_evaluation_promotion_demotion_time_decay_and_revision(self):
        from datetime import datetime, timedelta, timezone

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            task_root = root / "task_skills"
            user_root = root / "user_skills"
            general_root = root / "general"
            general_root.mkdir()
            t0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

            with patch.object(skills, "TASK_SKILLS_ROOT", task_root), patch.object(
                skills, "USER_SKILLS_ROOT", user_root
            ), patch.object(skills, "SKILLS_ROOT", general_root):
                # 1. Clean task skill promotes into persistent user_skills on verified completion
                skills.create_task_skill(
                    11, "pytest-debug", "Debug failing pytest cases.", "Run pytest -k failing_case first."
                )
                # Secret-bearing skill must be rejected from promotion
                skills.create_task_skill(
                    11, "leaky-skill", "Bad skill", "Use api_key=sk-1234567890abcdef123456 to call API."
                )
                res = skills.evaluate_and_promote(11, [], succeeded=True, allow_promote=True, now=t0)
                promoted_names = [p["name"] for p in res["promoted"]]
                self.assertIn("pytest-debug", promoted_names)
                self.assertNotIn("leaky-skill", promoted_names)
                self.assertTrue((user_root / "pytest-debug" / "SKILL.md").is_file())
                # Visible across other tasks (task 99) via persistent user_skills
                self.assertIn("pytest-debug", skills.skill_catalog(99))

                # 2. Repeated failures lower evaluation -> needs_revision -> demoted
                load_rec = [{"tool_name": "load_skill", "status": "success", "arguments": {"name": "pytest-debug"}}]
                r1 = skills.evaluate_and_promote(12, load_rec, succeeded=False, allow_promote=False, now=t0)
                self.assertEqual(r1["evaluated"][0]["status"], "active")  # 1/2 -> (1+1)/(2+2)=0.50
                r2 = skills.evaluate_and_promote(13, load_rec, succeeded=False, allow_promote=False, now=t0)
                self.assertEqual(r2["evaluated"][0]["status"], "needs_revision")  # 1/3 -> 2/5=0.40
                self.assertIn("需修订", skills.skill_catalog(99))
                r3 = skills.evaluate_and_promote(14, load_rec, succeeded=False, allow_promote=False, now=t0)
                self.assertEqual(r3["evaluated"][0]["status"], "demoted")  # 1/4 -> 2/6=0.3333 < 0.35
                # Demoted skill is excluded from default catalog
                self.assertNotIn("pytest-debug", skills.skill_catalog(99))

                # 3. Revising the demoted skill updates content and recovers score to active
                revised = skills.revise_user_skill(
                    "pytest-debug",
                    "Debug failing pytest cases with verbose traceback.",
                    "Run pytest -vv --tb=short -k failing_case, then inspect fixtures.",
                    reason="原步骤缺少 --tb=short 导致日志过长",
                    now=t0,
                )
                self.assertEqual(revised["status"], "active")
                self.assertGreaterEqual(revised["score"], skills.REVISION_THRESHOLD)
                self.assertEqual(revised["revisions"], 1)
                self.assertIn("pytest-debug", skills.skill_catalog(99))

                # 4. Time decay reduces score after > 90 days of inactivity
                fresh_score = skills.evaluate_score(revised, now=t0)
                aged_score = skills.evaluate_score(revised, now=t0 + timedelta(days=270))
                self.assertLess(aged_score, fresh_score)

    def test_strategy_learn_first_modes_pivots_and_cooldown(self):
        from langchain.messages import ToolMessage
        from app.agent.workflow import strategy

        single_row = [{"tool": "run_command", "kind": "test", "route": "shell_command"}]
        one_stalled = [{"route": "shell_command", "failures": 2}]
        two_stalled = [
            {"route": "shell_command", "failures": 2},
            {"route": "file_edit", "failures": 2},
        ]
        four_stalled = [
            {"route": f"r{i}", "failures": 2} for i in range(4)
        ]
        five_stalled = [
            {"route": f"r{i}", "failures": 2} for i in range(5)
        ]

        # off: never triggers
        self.assertFalse(strategy.needs_learning(single_row, five_stalled, mode="off"))
        # high: triggers immediately on 1st stalled route
        self.assertTrue(strategy.needs_learning(single_row, one_stalled, mode="high"))
        # medium (default): does not trigger on 1 stalled route, triggers on 2 stalled routes
        self.assertFalse(strategy.needs_learning(single_row, one_stalled, mode="medium"))
        self.assertTrue(strategy.needs_learning(single_row, two_stalled, mode="medium"))
        # low: does not trigger on 2 stalled routes, triggers on 4 stalled routes
        self.assertFalse(strategy.needs_learning(single_row, two_stalled, mode="low"))
        self.assertTrue(strategy.needs_learning(single_row, four_stalled, mode="low"))

        # Max route pivots (default 5) notice appears when 5 routes stall
        text_mid = strategy.guidance(single_row, two_stalled, mode="medium")
        self.assertIn("2/5", text_mid)
        self.assertIn("先学习再试探", text_mid)
        text_cap = strategy.guidance(single_row, five_stalled, mode="medium")
        self.assertIn("已达最大换路上限（5/5", text_cap)

        # Successful learning tool cools down prior stalled route failure counts
        msgs = [
            AIMessage(content="", tool_calls=[{"name": "load_skill", "args": {"name": "fix-python"}, "id": "c1"}]),
            ToolMessage(content='{"name":"fix-python","content":"steps"}', tool_call_id="c1", name="load_skill", status="success"),
        ]
        cooled = strategy.track_strategies(two_stalled, msgs)
        self.assertTrue(all(item["failures"] == 1 for item in cooled))


if __name__ == "__main__":
    unittest.main()
