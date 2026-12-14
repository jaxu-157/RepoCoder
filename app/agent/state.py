from typing import Literal, NotRequired

from langgraph.graph import MessagesState


class AgentState(MessagesState):
    model_calls: int
    approval_decision: NotRequired[Literal["allow", "human", "deny"]]
    approval_request: NotRequired[dict]
    approved_actions: NotRequired[dict[str, str]]

    task_mode: NotRequired[bool]
    user_criteria: NotRequired[list[str]]
    derived_criteria: NotRequired[list[str]]
    acceptance_criteria: NotRequired[list[str]]
    plan: NotRequired[list[dict]]
    progress_summary: NotRequired[str]
    next_action: NotRequired[str]
    turn_end: NotRequired[str]
    can_change_goal: NotRequired[bool]
    defer_through: NotRequired[int]
    prior_goal: NotRequired[dict]
    tool_format_errors: NotRequired[int]
    review_stalls: NotRequired[int]
    turn_request: NotRequired[str]
    decision: NotRequired[
        Literal["continue", "completed", "blocked", "budget_limited", "paused", "waiting"]
    ]
    evidence_ids: NotRequired[list[str]]
    context_summary: NotRequired[str]
    summarized_message_count: NotRequired[int]
    received_ids: NotRequired[list[int]]
