from typing import Literal

from langchain.messages import ToolMessage
from langchain.tools import ToolRuntime, tool
from langgraph.types import Command
from pydantic import BaseModel, Field, AliasChoices

from app.agent.context import WorkspaceContext


class PlanStep(BaseModel):
    step: str = Field(validation_alias=AliasChoices("step","description"),description="具体、可检查的工作步骤")
    status: Literal["pending", "in_progress", "completed"]


class InitialPlan(BaseModel):
    plan: list[PlanStep]
    criteria: list[str] = Field(min_length=1, description="首次计划必须列出可核对的验收项")
    explanation: str = ""


def initial_schema(tools):
    """Advertise the first-call contract without changing the runtime tool."""
    return [t.model_copy(update={"args_schema": InitialPlan}) if t.name=="update_plan" else t
            for t in tools]


@tool("update_plan")
def update_plan_tool(
    plan: list[PlanStep],
    runtime: ToolRuntime[WorkspaceContext],
    criteria: list[str] | None = None,
    explanation: str = "",
) -> Command:
    """长任务中，在阅读资料后建立或更新计划。首次须有验收项，无已有要求时必传 criteria。criteria 只列达成用户目标必需的补充验收项，传入时整体替换，空列表清除补充项，省略时保留原有项。用户给定的验收要求始终保留。"""
    state = runtime.state
    if not state.get("task_mode", False):
        raise ValueError("update_plan 只能用于长任务")
    if not plan or len(plan) > 30:
        raise ValueError("计划必须包含 1 到 30 个步骤")

    steps = [item.model_dump() for item in plan]
    if any(not item["step"].strip() for item in steps):
        raise ValueError("计划步骤不能为空")
    if sum(item["status"] == "in_progress" for item in steps) > 1:
        raise ValueError("同一时间最多只能有一个进行中的步骤")

    user_criteria = state.get("user_criteria", [])
    old_derived = state.get("derived_criteria")
    if old_derived is None:
        old_derived = [
            item for item in state.get("acceptance_criteria", [])
            if item not in user_criteria
        ]
    derived = old_derived if criteria is None else [
        item.strip() for item in criteria if item.strip()
    ]
    combined = list(dict.fromkeys([*user_criteria, *derived]))
    if not combined:
        raise ValueError("首次建立计划时还需要提供具体的验收项")

    return Command(update={
        "plan": steps,
        "derived_criteria": list(dict.fromkeys(derived)),
        "acceptance_criteria": combined,
        "messages": [ToolMessage(
            content=(
                f"计划已更新：{len(steps)} 个步骤，{len(combined)} 条验收项。"
                + (f"说明：{explanation}" if explanation else "")
            ),
            tool_call_id=runtime.tool_call_id,
        )],
    })
