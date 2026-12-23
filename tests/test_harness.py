"""Local regression cases for evidence, progress and task verification."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent import model_node
from app.agent.context import WorkspaceContext
from app.agent.workflow import review
from app.agent.workflow.evidence import replay
from app.agent.workflow.graph import build_workflow
from app.agent.workflow.progress import diagnose
from app.agent.workflow.recovery import uncertain_retry

URL = "https://demo.playwright.dev/todomvc"
MCP = "mcp_playwright_browser_"


def pair(name, cid, args, result, status="success"):
    return [AIMessage(content="", tool_calls=[dict(name=name, id=cid, args=args)]),
            ToolMessage(name=name, tool_call_id=cid, content=result, status=status)]


def page(url, body):
    return [{"type": "text", "text": f"### Page\n- Page URL: {url}\n### Snapshot r1\n{body}"}]


def record(name, result, **args):
    return dict(tool_name=name, result=result, arguments=args, status="success", tool_call_id="e")


def verdict(criterion, records):
    check = review.CriterionCheck(criterion=criterion, evidence_ids=["e"], passed=True, reason="ok")
    result = review.ReviewResult(decision="completed", checks=[check])
    state = dict(messages=[AIMessage(content="done")], model_calls=1, acceptance_criteria=[criterion],
                 plan=[{"status": "completed"}])
    with patch.object(review, "extract_tool_calls", return_value=records), \
         patch.object(review, "invoke", return_value=result):
        return review.review_task(state, SimpleNamespace(context=WorkspaceContext(root=Path("."))))


class HarnessTests(TestCase):
    def test_same_code_results_with_new_ranks_and_latency(self):
        messages = []
        for i in range(12):
            result = {"latency_ms":i, "results":[{"path":"a.py", "text":"same", "ranks":[i]}]}
            messages += pair("code_search", str(i), {"query":str(i)}, json.dumps(result))
        self.assertTrue(diagnose(messages).pause)
        messages[-1].additional_kwargs["source_changes"] = ["a.py"]
        self.assertFalse(diagnose(messages).consumption)

    def test_consumption_window_respects_progress_and_waits(self):
        messages = []
        for i in range(12):
            messages += pair("search_text", str(i), {"keyword":str(i)}, "[]")
        self.assertTrue(diagnose(messages).pause)
        for boundary in (pair("wait_job", "j", {}, '{"status":"running"}'),
                         pair("apply_edits", "w", {}, "ok"),
                         pair("run_command", "t", {}, '{"exit_code":0}'),
                         [HumanMessage(content="change direction")]):
            self.assertFalse(diagnose(messages[:12] + boundary + messages[12:]).consumption)
        for i in range(12):
            messages[2*i+1].content = f"result {i}"
        self.assertTrue(diagnose(messages).consumption)
        self.assertFalse(diagnose(messages).pause)

    def test_failed_navigation_cycle_and_healthy_todomvc(self):
        messages = []
        for i in range(2):
            messages += pair(MCP+"navigate", f"n{i}", {"url":URL}, page(URL, f"page-{i}.yml"))
            messages += pair(MCP+"snapshot", f"s{i}", {"depth":i}, page("about:blank", ""))
        self.assertIn("about:blank", diagnose(messages).advice)
        messages.append(HumanMessage(content="new request"))
        for text in ("Learn Redis", "Learn MySQL"):
            messages += pair(MCP+"type", text, {"target":"e8","text":text}, page(URL, text))
        self.assertFalse(diagnose(messages).advice)
        criterion = '页面勾选 "Learn Redis"，未勾选 "Learn MySQL"'
        tree = ('~~~yaml\n- listitem\n  - checkbox "Toggle" [checked]\n  - generic: Learn Redis\n'
                '- listitem\n  - checkbox "Toggle"\n  - generic: Learn MySQL\n~~~').replace("~", chr(96))
        for url, body, expected in ((URL, tree, "completed"), ("about:blank", "", "continue"),
                                    (URL, tree.replace("[checked]", ""), "continue")):
            result = verdict(criterion, [record(MCP+"snapshot", page(url, body))])
            self.assertEqual(result["decision"], expected)

    def test_real_graph_pauses_fourth_failed_read_but_accepts_an_alternative(self):
        for switch in (True, False):
            model = Mock()
            model.bind_tools.return_value = model
            calls = [pair("read_file", str(i), {"relative_path":"absent.py"}, "")[0] for i in range(4)]
            if switch:
                calls[-1] = pair("list_files", "4", {}, "")[0]
                calls.append(AIMessage(content="recovered"))
            model.invoke.side_effect = calls
            with patch.object(model_node, "model", model), patch.object(model_node, "base_model", model), \
                 patch("app.tools.builtin.agent_tools.read_file", side_effect=FileNotFoundError("absent.py")) as read, \
                 patch("app.tools.builtin.agent_tools.list_files", return_value=[]):
                result = build_workflow().invoke(
                    {"messages":[HumanMessage(content="read")], "model_calls":0},
                    context=WorkspaceContext(root=Path.cwd()))
            self.assertEqual(read.call_count, 3)
            self.assertIn("执行轨迹诊断", model.invoke.call_args_list[2].args[0][0].content)
            self.assertEqual(result["turn_end"], "" if switch else "waiting")

    def test_polling_is_not_a_loop_and_replay_retains_provenance(self):
        messages = []
        for i in range(5):
            messages += pair("wait_job", str(i), {"job_id":4}, json.dumps({"status":"running","job_id":4}))
        self.assertFalse(diagnose(messages).advice)
        facts = list(replay([dict(record("run_command", {"exit_code":None,"stderr":"pwsh"}),
                                  run_id=1, source="checkpoint"),
                             record("wait_job", {"status":"running","job_id":4}),
                             record("run_command", {"timed_out":True})]))
        self.assertEqual([f["outcome"] for f in facts], ["unknown", "pending", "timed_out"])
        self.assertEqual(facts[0]["source"], "checkpoint")

    def test_assertions_require_fresh_results_and_actual_targets(self):
        test = record("run_command", {"exit_code":0, "stdout":"1 passed"}, argv=["pytest","-k","test_login"])
        edit = dict(record("replace_text", "ok", relative_path="a.py"), tool_call_id="change")
        criterion = "运行 pytest test_login"
        for records, expected in (([edit, test],"completed"), ([test, edit],"continue"),
                                  ([dict(test, result={"exit_code":0,"stdout":"no tests ran"})],"continue"),
                                  ([dict(test, arguments={"argv":["pytest","-k","test_logout"]})],"continue"),
                                  ([record("wait_agent", {"status":"completed","answer":"ok"})],"continue")):
            self.assertEqual(verdict(criterion, records)["decision"], expected)
        read = record("read_file", '[{"line":1,"text":"new"}]', relative_path="a.py")
        for records, expected in (([edit,read],"completed"), ([read,edit],"continue")):
            self.assertEqual(verdict('文件 a.py 包含 "new"', records)["decision"], expected)

    def test_interrupted_write_needs_readback(self):
        args = {"relative_path":"a.py","content":"data"}
        messages = pair("create_file", "write", args, "unknown", "error")
        messages[-1].additional_kwargs["uncertain_write"] = True
        calls = [{"name":"create_file","args":args}]
        self.assertTrue(uncertain_retry(messages, calls))
        messages += pair("read_file", "other", {"relative_path":"b.py"}, "unrelated")
        self.assertTrue(uncertain_retry(messages, calls))
        messages += pair("read_file", "check", {"relative_path":"a.py"}, "data")
        self.assertFalse(uncertain_retry(messages, calls))

    def test_new_goal_cannot_use_previous_success(self):
        messages = pair("run_command", "old", {"argv":["pytest"]}, '{"exit_code":0,"stdout":"1 passed"}')
        criterion = "运行 pytest"
        check = review.CriterionCheck(criterion=criterion, evidence_ids=["old"], passed=True, reason="ok")
        state = dict(messages=[*messages, HumanMessage(content=criterion), AIMessage(content="完成")],
                     model_calls=1, acceptance_criteria=[criterion], plan=[{"status":"completed"}],
                     evidence_start=len(messages))
        with patch.object(review, "invoke", return_value=review.ReviewResult(decision="completed", checks=[check])):
            result = review.review_task(state, SimpleNamespace(context=WorkspaceContext(root=Path("."))))
        self.assertEqual(result["decision"], "continue")
        self.assertEqual(result["verification"][0]["status"], "unverified")
