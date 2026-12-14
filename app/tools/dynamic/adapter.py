import json
from pathlib import Path

from langchain_core.tools import StructuredTool

from app.tools.dynamic.runner import run_tool_in_subprocess


def make_task_tool(spec: dict, workspace_root: Path) -> StructuredTool:
    source_path = spec["source_path"]

    def execute(**kwargs):
        result = run_tool_in_subprocess(
            source_path,
            kwargs,
            cwd=workspace_root,
        )
        return json.dumps(result, ensure_ascii=False)

    return StructuredTool.from_function(
        func=execute,
        name=spec["name"],
        description=spec["description"],
        args_schema=spec["parameters"],
        infer_schema=False,
    )
