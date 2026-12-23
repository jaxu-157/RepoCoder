"""Run the normal quick graph on disposable workspaces, then grade a fresh copy."""

import difflib
import os
import re
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from langchain_core.messages import HumanMessage
from langchain_core.tools import tool

from app.agent import model, model_node, usage
from app.agent.context import WorkspaceContext
from app.agent.context.artifacts import command_output
from app.agent.profiles import resolve
from app.agent.workflow import graph
from app.agent.workflow.evidence import observe
from app.persistence import db
from app.persistence.coordination import rows
from app.persistence.trace import extract_tool_calls
from app.security.process_runner import run_process
from app.tools.registry import BASE_TOOLS

CALLS = 6
COMMAND = ["python", "-m", "unittest", "test_public"]
NAMES = {"list_files", "read_file", "replace_text", "code_search", "apply_edits"}
RULES = (
    " 只修改业务源码，保留测试。可在一批中读取多个文件。"
    "使用 python -m unittest test_public 进行自测，单独一批执行。简短交付。"
)


def write(root, files):
    root.mkdir()
    for path, content in files.items():
        (root / path).write_text(content, encoding="utf-8", newline="\n")


def tests(root, *names):
    return run_process(
        [sys.executable, "-B", "-S", "-m", "unittest", *names],
        root,
        timeout=20,
        readonly=True,
    )


def grade(case, work, destination):
    # Reconstruct from the original manifest. A changed public test never
    # becomes part of the grading suite. No reference solution is staged.
    final = dict(case.files)
    diff = []
    if {p.name for p in work.iterdir()} != set(final):
        return {"status": "failed", "reason": "unexpected file set"}
    for name, source in case.files.items():
        path = work / name
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 64_000:
            return {"status": "failed", "reason": "unexpected file type or size"}
        content = path.read_text(encoding="utf-8")
        if content != source:
            if name not in case.editable:
                return {"status": "failed", "reason": "modified tests"}
            diff.extend(
                difflib.unified_diff(
                    source.splitlines(True),
                    content.splitlines(True),
                    "a/" + name,
                    "b/" + name,
                )
            )
            final[name] = content
    write(destination, {**final, "test_private.py": case.hidden})
    result = tests(destination, "test_public", "test_private")
    log = result.stderr
    complete = bool(
        re.search(r"Ran 6 tests?\b", log) and re.search(r"(?m)^OK\s*\Z", log)
    )
    passed = bool(diff) and result.returncode == 0 and complete
    return {
        "status": "passed" if passed else "failed",
        "exit_code": result.returncode,
        "verifier": log.replace(str(destination), "<grader>")[-1500:],
        "patch": "".join(diff),
    }


def restricted_tools(work):
    @tool("run_command")
    def public_tests(argv: list[str]):
        """Run the provided tests. Only argv=["python","-m","unittest","test_public"] is available."""
        if argv != COMMAND:
            raise ValueError("Only python -m unittest test_public is allowed")
        return command_output(tests(work, "test_public"))

    return [t for t in BASE_TOOLS if t.name in NAMES] + [public_tests]


def attempt(case, work, profile, result):
    prompt = case.issue + RULES
    rid = db.start_run(str(work), prompt, model_profile=profile.selection)
    ctx = WorkspaceContext(
        root=work, objective=prompt, run_id=rid, max_model_calls=CALLS
    )
    tools = restricted_tools(work)
    result.update(
        prompt=prompt,
        model=profile.model,
        mode=profile.mode,
        tools=[t.name for t in tools],
    )
    token = usage.current_run.set(rid)
    # A fresh client copy caps output without changing normal workbench options.
    backend = model.client(profile, 60, 0)
    capped = backend.model_copy(
        update={"extra_body": {**backend.extra_body, "max_tokens": 512}}
    )
    try:
        with (
            patch.object(model, "client", return_value=capped),
            patch.object(
                model_node, "base_model", model.create_model(timeout=60, max_retries=0)
            ),
            patch.object(model_node, "skill_catalog", return_value="[]"),
            patch.object(model_node, "tools_for_context", return_value=tools),
            patch.object(graph, "tools_for_context", return_value=tools),
        ):
            state = graph.build_workflow().invoke(
                {"messages": [HumanMessage(content=prompt)], "model_calls": 0},
                context=ctx,
                config={"recursion_limit": 45},
            )
        records = extract_tool_calls(state["messages"])
        result["trace"] = [
            {
                "tool": r["tool_name"],
                "status": r["status"],
                "file": r["arguments"].get("relative_path"),
                "exit_code": observe(r).exit_code
                if r["tool_name"] == "run_command"
                else None,
            }
            for r in records
        ]
        result["self_test"] = state.get("self_test", {}).get("status", "")
        result["turn_end"] = state.get("turn_end", "")
    finally:
        usage.current_run.reset(token)
        result["usage"] = rows(
            """SELECT served_model,input_tokens,output_tokens,cached_tokens,
            duration_ms,status FROM model_calls WHERE run_id=? ORDER BY id""",
            rid,
        )


def run(cases):
    profile = resolve("default:off")
    if (
        profile.provider != "deepseek"
        or profile.model != "deepseek-flash"
        or profile.endpoint
        not in ("https://api.deepseek.com", "https://api.deepseek.com/v1")
    ):
        raise ValueError(
            "Live smoke tests require the official deepseek-flash default profile"
        )
    for case in cases:
        result = {"id": case.name, "status": "error"}
        started = time.monotonic()
        try:
            with TemporaryDirectory() as tmp:
                base = Path(tmp).resolve()
                work = base / "repo"
                write(work, case.files)
                before = tests(work, "test_public")
                if not (
                    before.returncode == 1
                    and "Ran 2 tests" in before.stderr
                    and "FAILED" in before.stderr
                ):
                    raise RuntimeError("Initial failing tests not reproduced")
                result["initial_public"] = "failed"
                with (
                    patch.object(db, "DB_PATH", base / "state.db"),
                    patch.dict(
                        os.environ, REPOCODER_AUTO_RAG="on", REPOCODER_VECTOR="local"
                    ),
                ):
                    attempt(case, work, profile, result)
                result.update(grade(case, work, base / "verifier"))
        except Exception as exc:  # noqa: BLE001 - retain the failure, never publish API error bodies
            result["error"] = type(exc).__name__
        result["elapsed_seconds"] = round(time.monotonic() - started, 2)
        yield result
        if result["status"] == "error":
            break
