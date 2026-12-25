from typing import Literal

from langchain.messages import ToolMessage
from langchain.tools import ToolRuntime, tool
from langgraph.types import Command
from pydantic import BaseModel, Field, AliasChoices

from app.agent.context import WorkspaceContext
from app.agent.workflow.evidence import COMMANDS, JOB_READS, observe
from app.agent.workflow.selftest import kind, nonempty
from app.agent.workflow.verification import CONTROL, TEST_REQUIREMENT
from app.persistence.trace import extract_tool_calls


class PlanStep(BaseModel):
    step: str = Field(validation_alias=AliasChoices("step","description"),description="具体、可检查的工作步骤")
    status: Literal["pending", "in_progress", "completed"]
    evidence: str = Field(default="", description="步骤完成时的阶段依据（如已改文件、通过的测试/命令结果或核查结论）；标记 completed 时填写")


class InitialPlan(BaseModel):
    plan: list[PlanStep]
    criteria: list[str] = Field(min_length=1, description="首次计划必须列出可核对的验收项")
    explanation: str = ""


def initial_schema(tools):
    """Advertise the first-call contract without changing the runtime tool."""
    return [t.model_copy(update={"args_schema": InitialPlan}) if t.name=="update_plan" else t
            for t in tools]


def _has_passing_test(records) -> bool:
    jobs = {}
    for record in records:
        obs = observe(record)
        if record["tool_name"] in COMMANDS:
            argv = record["arguments"].get("argv")
            runner = kind(argv)
            if obs.job_id is not None and runner:
                jobs[obs.job_id] = runner
        elif record["tool_name"] in JOB_READS:
            runner = jobs.get(obs.job_id or record["arguments"].get("job_id"), "")
        else:
            continue
        if runner and obs.outcome == "completed" and (runner == "smoke" or nonempty(obs.text)):
            return True
    return False


def _verify_stage_completion(steps, state, runtime):
    prev_map = {
        s.get("step"): s
        for s in state.get("plan", [])
        if isinstance(s, dict) and s.get("step")
    }
    newly_completed = [
        s for s in steps
        if s["status"] == "completed"
        and prev_map.get(s["step"], {}).get("status") != "completed"
    ]
    for s in steps:
        prev = prev_map.get(s["step"], {})
        if prev.get("stage_verified") and s["status"] == "completed":
            s["stage_verified"] = True
            if not s.get("evidence") and prev.get("evidence"):
                s["evidence"] = prev["evidence"]
    if not newly_completed:
        return [], list(state.get("stage_ledger", []))

    messages = state.get("messages", [])[state.get("evidence_start", 0):]
    records = extract_tool_calls(messages)
    last_plan_idx = max(
        (i for i, r in enumerate(records) if r["tool_name"] == "update_plan"),
        default=-1,
    )
    stage_records = [
        r for r in records[last_plan_idx + 1:]
        if r["tool_name"] not in CONTROL and r["status"] == "success"
    ]
    task_id = getattr(runtime.context, "task_id", None)
    if task_id is not None and not stage_records:
        names = "、".join(s["step"] for s in newly_completed[:3])
        raise ValueError(
            f"阶段验收未通过（仅针对计划步骤）：步骤「{names}」自上次更新计划以来缺少实际执行记录，请先完成本阶段操作并核对结果后再标记 completed。"
        )
    for s in newly_completed:
        if TEST_REQUIREMENT.search(s["step"]) and not _has_passing_test(records):
            raise ValueError(
                f"阶段验收未通过（仅针对计划步骤）：步骤「{s['step']}」涉及测试验证，但尚未观察到通过的测试结果，请先运行并确认测试通过后再标记 completed。"
            )
    for s in newly_completed:
        s["stage_verified"] = True
    from app.agent.workflow.ledger import upsert_stage_entries
    root = getattr(runtime.context, "root", None)
    updated_ledger = upsert_stage_entries(
        state.get("stage_ledger", []),
        newly_completed,
        stage_records,
        records,
        root,
    )
    if task_id is not None:
        from app.persistence.coordination import event
        summary = "；".join(s["step"] for s in newly_completed[:3])
        event(task_id, "stage_review", f"计划阶段验收通过（非最终验收）：{summary}")
    return [s["step"] for s in newly_completed], updated_ledger


@tool("update_plan")
def update_plan_tool(
    plan: list[PlanStep],
    runtime: ToolRuntime[WorkspaceContext],
    criteria: list[str] | None = None,
    explanation: str = "",
) -> Command:
    """长任务中，在阅读资料后建立或更新计划。每完成一个步骤并验证后立即将其标为 completed（在 evidence 写明本步依据）并把下一步设为 in_progress。首次须有验收项，无已有要求时必传 criteria。criteria 只列达成用户目标必需的补充验收项，传入时整体替换，空列表清除补充项，省略时保留原有项。用户给定的验收要求始终保留。"""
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

    verified_steps, updated_ledger = _verify_stage_completion(steps, state, runtime)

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

    stage_note = (
        f" 计划阶段验收通过（已沉淀本阶段证据至台账，步骤「{'、'.join(verified_steps[:3])}」在最终验收时可增量复用，但仍不代表用户最终验收项已通过）。"
        if verified_steps
        else ""
    )
    return Command(update={
        "plan": steps,
        "stage_ledger": updated_ledger,
        "derived_criteria": list(dict.fromkeys(derived)),
        "acceptance_criteria": combined,
        "messages": [ToolMessage(
            content=(
                f"计划已更新：{len(steps)} 个步骤，{len(combined)} 条验收项。"
                + stage_note
                + (f"说明：{explanation}" if explanation else "")
            ),
            tool_call_id=runtime.tool_call_id,
        )],
    })
