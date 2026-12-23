from langchain.tools import ToolRuntime, tool

from app.agent.context import WorkspaceContext
from app.tools.dynamic.store import (
    activate_tool_draft,
    revise_tool_draft,
    save_tool_draft,
    save_tool_tests,
)


def _task_id(runtime: ToolRuntime[WorkspaceContext]) -> int:
    task_id = runtime.context.task_id
    if task_id is None:
        raise ValueError("只有长任务可以管理任务工具")
    return task_id


@tool("create_task_tool_draft")
def create_task_tool_draft_tool(
    name: str,
    description: str,
    parameters: dict,
    source: str,
    runtime: ToolRuntime[WorkspaceContext],
) -> str:
    """为当前长任务保存工具草稿；草稿尚未测试或启用。"""
    save_tool_draft(_task_id(runtime), name, description, parameters, source)
    return f"已保存工具草稿：{name}。接下来需要添加测试并启用。"


@tool("revise_task_tool_draft")
def revise_task_tool_draft_tool(
    name: str,
    runtime: ToolRuntime[WorkspaceContext],
    source: str | None = None,
    description: str | None = None,
    parameters: dict | None = None,
) -> str:
    """修改当前任务的工具草稿；至少提供代码、说明或参数中的一项。"""
    if source is None and description is None and parameters is None:
        raise ValueError("至少提供一项要修改的内容")

    revise_tool_draft(
        _task_id(runtime), name,
        source=source,
        description=description,
        parameters=parameters,
    )
    return f"已修改工具草稿：{name}。修改后需要重新测试并启用。"


@tool("save_task_tool_tests")
def save_task_tool_tests_tool(
    name: str,
    tests: list[dict],
    runtime: ToolRuntime[WorkspaceContext],
) -> str:
    """保存草稿测试。每例包含 args 和 expected，可用 files 指定 UTF-8 样例文件。files 的键使用 / 分隔的相对路径，值为文件文本。考虑晋升的工具请准备至少两组不同参数或样例文件。"""
    save_tool_tests(_task_id(runtime), name, tests)
    return f"已为工具草稿 {name} 保存 {len(tests)} 个测试用例。"


@tool("activate_task_tool_draft")
def activate_task_tool_draft_tool(
    name: str,
    runtime: ToolRuntime[WorkspaceContext],
) -> str:
    """运行工具草稿的全部测试；通过后启用，失败时保持草稿。请先保存测试，再单独调用。"""
    passed = activate_tool_draft(_task_id(runtime), name,
                                 "ask" if runtime.context.readonly else runtime.context.permission_mode)
    return f"工具 {name} 的 {passed} 个测试全部通过，已启用。下一轮即可调用。"
