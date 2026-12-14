import json
from typing import Literal

from langchain.messages import HumanMessage, SystemMessage
from langgraph.runtime import Runtime
from pydantic import BaseModel, Field, ValidationError
from langchain_core.exceptions import OutputParserException

from app.agent.context import WorkspaceContext
from app.agent.context.window import MAX_MODEL_INPUT_TOKENS, estimated_tokens
from app.agent.model import create_model
from app.agent.usage import invoke
from app.persistence.coordination import inbox, rows, execution_limit
from app.agent.prompts import REVIEW_PROMPT
from app.agent.state import AgentState
from app.persistence.trace import extract_tool_calls


class CriterionCheck(BaseModel):
    criterion: str
    passed: bool
    evidence_ids: list[str]
    reason: str


class ReviewResult(BaseModel):
    decision: Literal["continue", "completed", "blocked", "paused", "waiting"]
    checks: list[CriterionCheck] = Field(default_factory=list)
    progress_summary: str = ""
    next_action: str = ""
    blocker: str = ""


review_model = create_model().with_structured_output(
    ReviewResult,
    method="function_calling",
)

MAX_RECENT_EVIDENCE = 10
MAX_CARRIED_EVIDENCE = 10
MAX_EVIDENCE_RESULT_CHARS = 1000
MAX_LATEST_ANSWER_CHARS = 5000


def _review_record(record: dict) -> dict:
    content = str(record["result"])
    if len(content) > MAX_EVIDENCE_RESULT_CHARS:
        half = MAX_EVIDENCE_RESULT_CHARS // 2
        content = content[:half] + "\n[中间省略]\n" + content[-half:]
    return {**record, "result": content}


def _usable_evidence(record: dict) -> bool:
    if record["status"] != "success":
        return False

    if record["tool_name"] in {"update_plan","spawn_agent","list_agents","send_message","interrupt_agent",
                                "list_jobs","stop_job","extend_job"}:
        return False

    if record["tool_name"] in {"get_job_status","wait_job","read_job_output","wait_agent"}:
        try:
            value = json.loads(record["result"])
            return value.get("status") == "completed" and value.get("exit_code",0) == 0
        except (ValueError,TypeError,AttributeError):
            return False
    if record["tool_name"] != "run_command":
        return True

    try:
        result = json.loads(record["result"])
    except (TypeError, ValueError):
        return False

    return result.get("exit_code") == 0 and not result.get("timed_out")


def review_task(
    state: AgentState,
    runtime: Runtime[WorkspaceContext],
) -> dict:
    used = state["model_calls"]
    limit = runtime.context.max_model_calls

    if getattr(runtime.context, "run_id", None) and runtime.context.task_id:
        from app.execution.jobs import drain
        rid = runtime.context.run_id
        drain(rid, cancel=state.get("turn_end") in ("paused", "waiting"))
        from app.persistence.coordination import stop_requested
        if stop_requested(runtime.context.task_id):
            from app.execution.jobs import JobStopped
            raise JobStopped("用户已暂停任务")
        limit = execution_limit(runtime.context.task_id)
        if state.get("turn_end") in ("answered","new_goal"):
            original = state.get("prior_goal", {})
            return {**original, "decision": original.get("decision","paused"),
                    "next_action":"等待用户指令"}
        if state.get("turn_end") in ("paused","waiting"):
            return {"decision":state["turn_end"], "next_action":"等待用户指令"}
        # Never validate an answer written before an outstanding command finished.
        records = extract_tool_calls(state["messages"])
        seen = set()
        pending = set()
        for rec in records:
            name = rec["tool_name"]
            if name not in {"spawn_agent","run_command","wait_job","read_job_output","get_job_status","wait_agent"}:
                continue
            try:
                obj = json.loads(rec["result"])
                if not isinstance(obj,dict):
                    continue
                agent = name in {"spawn_agent","wait_agent"}
                key = ("agent" if agent else "job",obj.get("agent_id" if agent else "job_id"))
                if not isinstance(key[1], int):
                    continue
                if name == "spawn_agent" or rec["status"]=="pending":
                    pending.add(key)
                elif obj.get("status") in {"completed","cancelled","failed","timed_out","paused","interrupted"}:
                    seen.add(key)
            except (TypeError, ValueError):
                continue
        unverified = [(kind,i) for kind,i in pending-seen if
            (rows("SELECT id FROM agents WHERE id=? AND parent_run_id=?",i,rid) if kind=="agent"
             else rows("SELECT id FROM jobs WHERE id=? AND run_id=?",i,rid))]
        if unverified and used < limit-2:
            return {"decision":"continue","next_action":f"请调用 wait_job 或 wait_agent 核对已结束的作业和子任务 {unverified}"}
        if unverified:
            return {"decision":"budget_limited","next_action":"提高预算后核实后台作业结果"}
        if used < limit and inbox(runtime.context.task_id, after=state.get("defer_through", 0)):
            return {"decision": "continue", "next_action": "读取用户新指令"}
    if state.get("turn_end") in ("paused","waiting"):
        return {"decision":state["turn_end"], "next_action":"等待用户指令"}
    if used < limit and state.get("review_stalls",0) >= 1:
        return {"decision":"waiting", "next_action":"验收后没有新的工具证据，已保留答复。"}
    if used >= limit:
        return {
            "decision": "budget_limited",
            "next_action": "",
        }

    records = extract_tool_calls(state["messages"])
    carried_ids = set(state.get("evidence_ids", [])[-MAX_CARRIED_EVIDENCE:])
    recent_ids = {
        record["tool_call_id"] for record in records[-MAX_RECENT_EVIDENCE:]
    }
    selected_records = [
        record for record in records
        if record["tool_call_id"] in carried_ids | recent_ids
    ]
    current_criteria = state.get("acceptance_criteria", [])

    material = {
        "objective": runtime.context.objective,
        "turn_request": state.get("turn_request",""),
        "user_criteria": state.get("user_criteria", []),
        "acceptance_criteria": current_criteria,
        "plan": state.get("plan", []),
        "progress_summary": state.get("progress_summary", ""),
        "latest_answer": str(state["messages"][-1].content)[:MAX_LATEST_ANSWER_CHARS],
        "tool_calls": [_review_record(record) for record in selected_records],
    }

    request_messages = [
        SystemMessage(content=REVIEW_PROMPT),
        HumanMessage(content=json.dumps(material, ensure_ascii=False)),
    ]
    if estimated_tokens(request_messages) > MAX_MODEL_INPUT_TOKENS:
        raise RuntimeError("验收输入超出安全上限；请缩短验收项或任务资料")
    try:
        result = invoke(review_model, request_messages, "review")
        if not isinstance(result, ReviewResult):
            result = ReviewResult.model_validate(result)
    except (ValidationError, OutputParserException, json.JSONDecodeError):
        return {"decision":"waiting", "model_calls":used+1,
                "next_action":"验收返回的格式无效，原答复已保留。项目尚未通过验收。"}

    if getattr(runtime.context, "run_id", None) and runtime.context.task_id:
        limit = execution_limit(runtime.context.task_id)
        if used + 1 < limit and inbox(runtime.context.task_id, after=state.get("defer_through", 0)):
            return {"decision": "continue", "model_calls": used + 1, "next_action": "处理最新用户要求"}
    criteria = current_criteria
    usable_ids = {
        record["tool_call_id"]
        for record in selected_records
        if _usable_evidence(record)
    }
    checks = {check.criterion: check for check in result.checks}

    all_passed = bool(criteria) and all(
        criterion in checks
        and checks[criterion].passed
        and bool(checks[criterion].evidence_ids)
        and all(
            evidence_id in usable_ids
            for evidence_id in checks[criterion].evidence_ids
        )
        for criterion in criteria
    )

    decision = result.decision
    plan = state.get("plan", [])
    plan_finished = bool(plan) and all(
        step["status"] == "completed" for step in plan
    )
    if decision == "completed" and (not plan_finished or not all_passed):
        decision = "continue"
    if decision == "blocked" and not result.blocker.strip():
        decision = "continue"
    if decision == "continue" and used + 1 >= limit:
        decision = "budget_limited"

    next_action = result.next_action.strip()
    if decision == "continue" and not next_action:
        if not plan or not criteria:
            next_action = "阅读任务资料并调用 update_plan 建立计划和验收项。"
        elif not plan_finished:
            next_action = "完成剩余计划步骤，并调用 update_plan 更新步骤状态。"
        else:
            next_action = "检查尚未通过的验收条件，补齐文件检查和测试证据。"

    evidence_ids = [
        evidence_id
        for check in result.checks
        for evidence_id in check.evidence_ids
        if evidence_id in usable_ids
    ]

    return {
        "model_calls": used + 1,
        "acceptance_criteria": criteria,
        "progress_summary": result.progress_summary or state.get("progress_summary",""),
        "review_stalls": 1 if decision == "continue" else 0,
        "next_action": next_action,
        "decision": decision,
        "evidence_ids": evidence_ids,
    }
