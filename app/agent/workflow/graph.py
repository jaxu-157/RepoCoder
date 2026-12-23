from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition
from langgraph.runtime import Runtime
from langchain_core.messages import ToolMessage

from app.agent.model_node import call_model
from app.integrations.mcp import desktop_interruption
from app.security.approval import ask_human, check_approvals, reject_calls
from app.agent.context import WorkspaceContext
from app.agent.workflow.review import review_task
from app.agent.workflow.recovery import REPLAYABLE_TOOLS
from app.agent.context.artifacts import annotate, inventory
from app.agent.workflow.evidence import COMMANDS, JOB_READS, WRITES
from app.agent.workflow.selftest import completing, kind
from app.execution.snapshots import arm
from app.agent.state import AgentState
from app.tools.registry import tools_for_context


def route_after_model(state: AgentState) -> str:
    if state.get("turn_end") in ("retry_tools","retry_selftest","recovering"):
        return "retry_tools"
    if tools_condition(state) == "tools":
        return "approval_gate"
    if state.get("task_mode", False):
        return "review"
    return "end"


def route_after_review(state: AgentState) -> str:
    decision = state["decision"]
    if decision == "continue":
        return "model"
    if decision in ("completed", "blocked", "budget_limited", "paused", "waiting"):
        return "end"
    raise ValueError(f"未知验收结果：{decision}")


def execute_tools(
    state: AgentState,
    runtime: Runtime[WorkspaceContext],
) -> dict:
    # Approval resumes in a new stdio session. Old page refs may point at
    # different controls. Never forward them to that new browser.
    request = state.get("approval_request", {})
    calls = state["messages"][-1].tool_calls
    if any(c["name"] in WRITES for c in calls) and (
        completing(calls,state.get("plan",[])) or
        any(c["name"] in COMMANDS and kind(c["args"].get("argv")) for c in calls)
    ):
        return {"messages": [ToolMessage(content="本批未执行。先写入，下一批独立运行自测，最后标记完成。",
                                         tool_call_id=c["id"], status="error") for c in calls]}
    if reason := desktop_interruption():
        return {"messages": [ToolMessage(content=reason, tool_call_id=c["id"], status="error")
                             for c in calls]}
    if len(calls) > 1 and any(c["name"].startswith("mcp_desktop_") for c in calls):
        return {"messages": [ToolMessage(content="本批未执行，桌面工具须逐个单独调用。",
                                         tool_call_id=c["id"], status="error") for c in calls]}
    if request.get("restricted_ids") and any(
        (runtime.context.mcp_policies or {}).get(c["name"], {}).get("transport") == "stdio"
        and c["name"].endswith(("_browser_click", "_browser_type"))
        for c in calls
    ):
        return {"messages": [ToolMessage(
            content="审批恢复后浏览器会话已重建，本批未执行。旧元素引用失效，先重新观察页面核实状态。"
                    "若每次操作都需要重新建立会话，请报告阻塞。",
            tool_call_id=c["id"], status="error") for c in calls]}
    tools = tools_for_context(runtime.context)
    if any(c["name"] not in REPLAYABLE_TOOLS and not c["name"].startswith("mcp_") for c in calls):
        arm()
    track = any(c["name"] in COMMANDS | JOB_READS | {"wait_agent","spawn_agent"} for c in calls)
    before = inventory(runtime.context.root) if track else None
    return annotate(runtime.context, calls, ToolNode(tools, handle_tool_errors=True).invoke(state), before=before)


def route_after_approval(state: AgentState) -> str:
    return {"allow": "tools", "human": "human_approval",
            "deny": "rejected"}[state["approval_decision"]]

def build_workflow(checkpointer=None):
    workflow = StateGraph(
        AgentState,
        context_schema=WorkspaceContext,
    )

    workflow.add_node("model", call_model)
    workflow.add_node("approval_gate", check_approvals)
    workflow.add_node("human_approval", ask_human)
    workflow.add_node("rejected", reject_calls)
    workflow.add_node("tools", execute_tools)
    workflow.add_node("review", review_task)

    workflow.add_edge(START, "model")
    workflow.add_conditional_edges(
        "model",
        route_after_model,
        {
            "retry_tools": "model",
            "approval_gate": "approval_gate",
            "review": "review",
            "end": END,
        },
    )
    workflow.add_conditional_edges("approval_gate", route_after_approval,
                                   {"tools": "tools", "human_approval": "human_approval",
                                    "rejected": "rejected"})
    workflow.add_conditional_edges("human_approval", route_after_approval,
                                   {"tools": "tools", "human_approval": "human_approval",
                                    "rejected": "rejected"})
    workflow.add_edge("rejected", "model")
    workflow.add_edge("tools", "model")
    workflow.add_conditional_edges(
        "review",
        route_after_review,
        {
            "model": "model",
            "end": END,
        },
    )

    return workflow.compile(checkpointer=checkpointer)
