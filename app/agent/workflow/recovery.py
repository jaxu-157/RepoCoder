"""Avoid replaying uncertain write operations after an interrupted tool node."""

from langchain_core.messages import AIMessage, ToolMessage
from app.agent.workflow.evidence import observe
from app.persistence.trace import extract_tool_calls


# These tools do not change repository files or task state when repeated.
REPLAYABLE_TOOLS = {
    "discover_tools", "read_artifact", "code_search", "code_map", "code_symbol", "code_lsp",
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
                "先读回实际文件、作业或页面状态，禁止直接重复写入或提交。"
                "浏览器会话可能已更换，请重新获取页面和元素引用。"
            ),
            tool_call_id=call["id"],
            status="error",
            additional_kwargs={"uncertain_write": call["name"] not in REPLAYABLE_TOOLS},
        )
        for call in calls
    ]
    graph.update_state(config, {"messages": results}, as_node="tools")
    return True


def _same_operation(old, new):
    if old["name"] != new["name"]:
        return False
    # A new frame or a changed command timeout does not make replay safe.
    if old["name"] in ("mcp_desktop_act","mcp_desktop_react"):
        return True
    if old["name"]=="run_command":
        return old["args"].get("argv")==new["args"].get("argv")
    return old["args"]==new["args"]


def uncertain_retry(messages, calls):
    """Reject a direct retry until there is a relevant readback after interruption."""
    if not calls:
        return False
    unresolved = set()
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if isinstance(message, ToolMessage) and message.additional_kwargs.get("uncertain_write"):
            unresolved.add(message.tool_call_id)
        if not unresolved or not isinstance(message, AIMessage):
            continue
        for old in message.tool_calls:
            if old["id"] not in unresolved or not any(
                _same_operation(old,new) for new in calls
            ):
                continue
            records = extract_tool_calls(messages[index:])
            if not _readback(old, records, messages[:index]):
                return True
        unresolved.difference_update(c["id"] for c in message.tool_calls)
    return False


def _readback(call, records, before=()):
    args = call["args"]
    if call["name"].startswith("mcp_desktop_"):
        from app.computer.context import payload
        from .stages import DesktopStages
        window = args.get("hwnd")
        if args.get("frame"):
            for m in reversed(before):
                if isinstance(m,ToolMessage) and m.name=="mcp_desktop_observe":
                    data = payload(m.content)
                    if isinstance(data,dict) and data.get("frame")==args["frame"]:
                        window = data.get("hwnd")
                        break
        return any(hwnd and (not window or hwnd==window) for hwnd in DesktopStages(records).reads.values())
    paths = {p["relative_path"].replace("\\", "/") for p in (
        args["edits"] if isinstance(args.get("edits"), list) else [args]
    ) if isinstance(p, dict) and isinstance(p.get("relative_path"), str)}
    for record in records:
        if record["status"] != "success":
            continue
        name = record["tool_name"]
        if call["name"] in ("replace_reference_text","create_reference_file"):
            read = record["arguments"]
            if (name=="read_reference_file" and read.get("directory_id")==args.get("directory_id")
                    and read.get("relative_path")==args.get("relative_path")):
                return True
        elif call["name"]=="replace_external_text":
            if name=="read_external_file" and record["arguments"].get("file_id")==args.get("file_id"):
                return True
        elif "_browser_" in call["name"]:
            if name == call["name"].rsplit("_browser_", 1)[0] + "_browser_snapshot":
                page = observe(record)
                if page.outcome == "ok" and page.url:
                    return True
        elif paths:
            if name == "read_file":
                paths.difference_update(observe(record).paths)
                if not paths:
                    return True
        elif name in {"read_file", "git_diff", "git_status", "get_job_status", "read_job_output", "wait_job"}:
            return True
    return False
