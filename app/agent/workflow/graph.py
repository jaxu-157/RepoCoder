from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition
from langgraph.runtime import Runtime

from app.agent.model_node import call_model
from app.security.approval import ask_human, check_approvals, reject_calls
from app.agent.context import WorkspaceContext
from app.agent.workflow.review import review_task
from app.agent.state import AgentState
from app.tools.registry import tools_for_context


def route_after_model(state: AgentState) -> str:
    if state.get("turn_end") == "retry_tools":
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
    tools = tools_for_context(runtime.context)
    return ToolNode(tools, handle_tool_errors=True).invoke(state)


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
