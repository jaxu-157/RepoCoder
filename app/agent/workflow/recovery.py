"""Avoid replaying uncertain write operations after an interrupted tool node."""

from langchain_core.messages import AIMessage, ToolMessage


# These tools do not change repository files or task state when repeated.
REPLAYABLE_TOOLS = {
    "list_files", "read_file", "search_text", "git_status", "git_diff",
    "read_webpage", "read_pdf_page", "read_docx", "read_pptx_slide",
    "list_external_files", "read_external_file",
    "list_reference_directories", "list_reference_files", "search_reference_text", "read_reference_file",
    "load_skill", "read_skill_resource",
    "update_plan",
}


def recover_pending_tools(graph, config: dict, snapshot) -> bool:
    """Skip an interrupted tool batch if any call might have had side effects.

    The tool results are marked uncertain so the model can inspect the current
    workspace before deciding whether an edit or command still needs to run.
    """
    if snapshot.next != ("tools",):
        return False

    messages = snapshot.values.get("messages", [])
    if not messages or not isinstance(messages[-1], AIMessage):
        raise RuntimeError("待恢复的工具节点缺少模型工具调用")

    calls = messages[-1].tool_calls
    if not calls:
        raise RuntimeError("待恢复的工具节点没有工具调用")
    if all(call["name"] in REPLAYABLE_TOOLS for call in calls):
        return False

    results = [
        ToolMessage(
            content=(
                f"上次执行在 {call['name']} 返回结果前中断。"
                "该工具可能已生效，也可能尚未执行；恢复时没有重放。"
                "先检查仓库当前内容和 Git 状态，再决定是否需要执行后续操作。"
            ),
            tool_call_id=call["id"],
            status="error",
        )
        for call in calls
    ]
    graph.update_state(config, {"messages": results}, as_node="tools")
    return True
