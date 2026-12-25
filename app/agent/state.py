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
    stage_ledger: NotRequired[list[dict]]
    progress_summary: NotRequired[str]
    next_action: NotRequired[str]
    turn_end: NotRequired[str]
    can_change_goal: NotRequired[bool]
    defer_through: NotRequired[int]
    prior_goal: NotRequired[dict]
    tool_format_errors: NotRequired[int]
    self_test_retries: NotRequired[int]
    self_test: NotRequired[dict]
    citation_phase: NotRequired[str]
    citation_retries: NotRequired[int]
    recovery_attempts: NotRequired[int]
    recovery_watermark: NotRequired[int]
    failure_memory: NotRequired[list[dict]]
    failed_strategies: NotRequired[list[dict]]
    verified_facts: NotRequired[list[dict]]
    recovery_bans: NotRequired[list[str]]
    review_stalls: NotRequired[int]
    review_digest: NotRequired[str]
    turn_request: NotRequired[str]
    decision: NotRequired[
        Literal["continue", "completed", "blocked", "budget_limited", "paused", "waiting"]
    ]
    evidence_ids: NotRequired[list[str]]
    verification: NotRequired[list[dict]]
    evidence_start: NotRequired[int]
    context_summary: NotRequired[str]
    context_usage: NotRequired[dict]
    summarized_message_count: NotRequired[int]
    received_ids: NotRequired[list[int]]
