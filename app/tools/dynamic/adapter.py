import json
from pathlib import Path

from langchain_core.tools import StructuredTool

from app.tools.dynamic.runner import run_tool_in_subprocess


def make_task_tool(spec: dict, workspace_root: Path,
                   permission_mode: str = "ask") -> StructuredTool:
    source_path = spec["source_path"]

    if spec.get("automatic"):
        permission_mode = "ask"

    def execute(**kwargs):
        if (source_path.parent/".disabled").exists():
            raise ValueError("工具已停用")
        result = run_tool_in_subprocess(
            source_path,
            kwargs,
            cwd=workspace_root,
            permission_mode=permission_mode,
        )
        return json.dumps(result, ensure_ascii=False)

    return StructuredTool.from_function(
        func=execute,
        name=spec["name"],
        description=spec["description"],
        args_schema=spec["parameters"],
        infer_schema=False,
    )
