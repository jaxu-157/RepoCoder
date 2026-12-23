from langchain.messages import HumanMessage, AIMessage
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Command
from dataclasses import dataclass, replace
from contextlib import closing, contextmanager
import re
import sqlite3

from app.agent.context import WorkspaceContext
from app.agent.profiles import resolve, profiles
from app.execution.jobs import JobStopped
from app.execution.recording import ApprovalPending, _stream_and_record
from app.integrations.mcp import load_mcp_catalog, mcp_run, with_desktop
from app.config import DEFAULT_TASK_MODEL_CALLS
from app.security.external_files import grant_external_files, restore_external_files
from app.agent.workflow.graph import build_workflow
from app.agent.workflow.recovery import recover_pending_tools
from app.workspace import resolve_workspace
from app.persistence.trace import extract_tool_calls
from app.persistence.storage import trusted_database
from app.persistence.db import (
    backfill_checkpoint_tool_calls, create_task, fail_run, finish_run,
    finish_task_run, get_task, save_tool_calls, start_run, start_task_run,
    update_task_usage, set_task_external_files, get_run, resume_run,
)


CHECKPOINT_DB = trusted_database("checkpoints.db")


def _answer_with_verification(answer: str, state: dict) -> str:
    if state.get("decision") not in {"waiting", "budget_limited", "blocked"}:
        return answer
    gaps = [v for v in state.get("verification", []) if v["status"] != "passed"]
    if not gaps:
        note = state.get("next_action","")
        return note+"\n\n"+answer if note.startswith("验收格式无效") else answer
    failed = [v for v in gaps if v["status"]=="failed"]
    unknown = len(gaps)-len(failed)
    parts = []
    if failed:
        parts.append(f"{len(failed)} 项未通过")
    if unknown:
        parts.append(f"{unknown} 项证据不足，尚未确认")
    first = (failed or gaps)[0]
    return ("验收待核对（"+"，".join(parts)+"）\n"+
            f"{first['criterion'][:200]}：{first['reason'][:300]}\n\n执行记录（尚未全部验收）\n"+answer)


def _context_with_mcp(context: WorkspaceContext) -> WorkspaceContext:
    catalog = with_desktop(load_mcp_catalog(context.root), context)
    return replace(context, mcp_tools=catalog.tools,
                   mcp_policies=catalog.policies,
                   mcp_fingerprint=catalog.fingerprint,
                   mcp_unavailable=catalog.unavailable)


def _model_selection(selection):
    available = profiles()
    if not available and not selection:
        return ""
    return resolve(selection, available=available).selection


@mcp_run()
def run_agent(
    question: str, repo_path: str, external_files: list[dict] | None = None,
    *, on_run_started=None, thread_id=None, permission_mode: str = "ask",
    model_profile: str = "",
) -> str | ApprovalPending:
    if not question.strip():
        raise ValueError("问题不能为空")

    root = resolve_workspace(repo_path)
    grants = grant_external_files(root, external_files)
    context = _context_with_mcp(WorkspaceContext(
        root=root, objective=question, external_files=grants,
        permission_mode=permission_mode,
    ))
    if thread_id is not None:
        from app.persistence.threads import recent
        context = replace(context,thread_history=tuple(recent(thread_id)))
    run_id = start_run(str(root), question,thread_id=thread_id,
                       external_files=[grant.as_record() for grant in grants],
                       permission_mode=permission_mode, model_profile=_model_selection(model_profile))
    if on_run_started:
        on_run_started(run_id)

    saved_ids = set()
    config = {"configurable": {"thread_id": f"run-{run_id}"},
              "recursion_limit": 50}
    with SqliteSaver.from_conn_string(str(CHECKPOINT_DB)) as checkpointer:
        graph = build_workflow(checkpointer=checkpointer)
        try:
            outcome = _stream_and_record(
                graph, {"messages": [HumanMessage(content=question)], "model_calls": 0},
                context,
                config, run_id, saved_ids,
            )
            if isinstance(outcome, ApprovalPending):
                return outcome
            answer = str(outcome["messages"][-1].content)
            finish_run(run_id, answer, outcome["model_calls"])
            return answer
        except Exception as error:
            fail_run(run_id, str(error), paused=isinstance(error, JobStopped))
            raise


@dataclass(frozen=True)
class GoalSwitch:
    task_id: int


def run_task_turn(task_id: int, instruction: str | None = None, *, mode="execute",
                  on_run_started=None) -> str | ApprovalPending:
    with _task_execution(task_id):
        from app.persistence.coordination import clear_stop
        clear_stop(task_id)
        result = _run_task_turn(task_id, instruction, mode=mode, on_run_started=on_run_started)
    if isinstance(result, GoalSwitch):
        return run_task_turn(result.task_id, on_run_started=on_run_started)
    return result


@contextmanager
def _task_execution(task_id: int, role="executor", *, probe=False, wait=0.2):
    """Serialize one task across CLI and GUI processes, even after a crash."""
    directory = CHECKPOINT_DB.parent / f".{CHECKPOINT_DB.name}-locks"
    directory.mkdir(parents=True, exist_ok=True)
    name = str(task_id) if role == "executor" else f"{task_id}-{role}"
    with closing(sqlite3.connect(directory / f"{name}.db", timeout=0 if probe else wait)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            raise RuntimeError(f"任务 #{task_id} 已在另一个窗口运行") from None
        yield


@mcp_run()
def _run_task_turn(task_id: int, instruction: str | None, *, mode="execute",
                   on_run_started) -> str | ApprovalPending | GoalSwitch:
    from app.persistence.coordination import inbox, pending_through
    from app.execution.turns import discuss
    from app.persistence.threads import context_for
    if mode in ("audit","discuss"):
        return discuss(task_id, instruction or "",mode,on_run_started)
    if mode != "execute":
        raise ValueError("未知执行模式")
    task = get_task(task_id)
    if task["status"] not in ("active", "budget_limited", "completed", "blocked", "paused", "waiting"):
        raise ValueError(f"任务当前不能运行：{task['status']}")
    instruction = instruction.strip() if instruction is not None else None

    root = resolve_workspace(task["repo_path"])
    grants = restore_external_files(task["external_files"])
    context = _context_with_mcp(WorkspaceContext(
        root=root, max_model_calls=task["max_model_calls"],
        objective=task["objective"], task_id=task_id, external_files=grants,
        permission_mode=task["permission_mode"],
    ))
    config = {
        "configurable": {"thread_id": f"task-{task_id}"},
        "recursion_limit": max(100000, 4 * task["max_model_calls"] + 10),
    }

    with SqliteSaver.from_conn_string(str(CHECKPOINT_DB)) as checkpointer:
        task_graph = build_workflow(checkpointer=checkpointer)
        snapshot = task_graph.get_state(config)
        if recover_pending_tools(task_graph, config, snapshot):
            snapshot = task_graph.get_state(config)
        previous_state = snapshot.values
        previous_calls = int(previous_state.get("model_calls", task["model_calls_used"] - task.get("child_calls", 0)))

        if task["status"] in ("completed", "blocked") and not instruction and not snapshot.next:
            if inbox(task_id):
                instruction = "处理排队的用户指令。"
        if task["status"] in ("completed", "blocked") and not instruction and not snapshot.next:
            raise ValueError("任务已结束；请输入新的修改意见以继续同一任务")

        if task["max_model_calls"] and previous_calls + task.get("child_calls", 0) >= task["max_model_calls"]:
            raise ValueError("任务预算已用尽，请先提高 max_model_calls")

        checkpoint_records = extract_tool_calls(previous_state.get("messages", []))
        saved_ids = {
            record["tool_call_id"]
            for record in checkpoint_records
        }

        if snapshot.next == ("human_approval",):
            raise ValueError("任务正在等待审批；请按运行编号审批后恢复")
        question = instruction or (task["objective"] if not previous_state else
                    "继续当前长期目标，先核对已完成部分。不要自行重启用户停止的命令。")
        # Keep an older queue from overriding the question asked after a pause.
        parked = (task["status"] in {"paused", "waiting"} and bool(instruction)
                  and instruction != "处理排队的用户指令。")
        prior_goal = {
            "decision": task["status"] if task["status"] in ("completed","blocked","waiting") else "paused",
            "plan": previous_state.get("plan", []),
            "progress_summary": previous_state.get("progress_summary", task["progress_summary"]),
            "user_criteria": task["user_criteria"],
            "acceptance_criteria": task["acceptance_criteria"],
            "derived_criteria": previous_state.get("derived_criteria", []),
            "evidence_ids": previous_state.get("evidence_ids", []),
        }
        # Repair incomplete tool exchanges only in the outbound model view.
        inputs = [HumanMessage(content=question)]
        graph_input = {
            "messages": inputs, "turn_request": question, "turn_end": "",
            "prior_goal": prior_goal, "verification": [],
            "can_change_goal": bool(instruction and instruction != "处理排队的用户指令。"),
            "defer_through": pending_through(task_id) if parked else 0,
            "citation_phase": "", "citation_retries": 0, "recovery_attempts": 0, "recovery_bans": [], "review_stalls": 0, "review_digest":"", "tool_format_errors": 0, "decision":"continue","next_action":"",
            "self_test_retries":0, "self_test":{},
            "received_ids":[], "approval_request":{}, "approved_actions":{},
            "task_mode": True, "model_calls":previous_calls,
        }
        context = replace(context,initial_calls=previous_calls,thread_history=tuple(context_for(task_id)))
        if not previous_state or task["status"] in ("completed","blocked"):
            criteria = [question] if task["status"] in ("completed","blocked") else task["user_criteria"]
            graph_input.update({
                "user_criteria":criteria, "derived_criteria":[],
                "acceptance_criteria": criteria if task["status"] in ("completed","blocked") else task["acceptance_criteria"],
                "plan":[], "progress_summary":"", "evidence_ids":[],
                "evidence_start": len(previous_state.get("messages", [])),
            })
        # Resume only a failed model step. A fresh user request supersedes it.
        if not instruction and task["status"] == "paused" and snapshot.next in {("review",), ("model",)}:
            from app.persistence.coordination import rows
            previous_timeout = rows("""SELECT m.purpose FROM model_calls m JOIN runs r ON r.id=m.run_id
                WHERE r.id=(SELECT max(id) FROM runs WHERE task_id=? AND trigger_type='user')
                  AND r.status='paused' AND m.status='timed_out'
                  AND m.purpose IN ('execution','review','summary') ORDER BY m.id DESC LIMIT 1""", task_id)
            if previous_timeout and not inbox(task_id):
                purpose = previous_timeout[0]["purpose"]
                if snapshot.next == ("review",) and purpose == "review":
                    question, graph_input = "继续上次超时的验收", None
                elif snapshot.next == ("model",) and purpose in ("execution", "summary"):
                    question, graph_input = "继续上次超时的模型请求", None
        run_id = start_task_run(task_id, str(root), question, previous_calls)
        if on_run_started:
            on_run_started(run_id)
        final_state = None

        try:
            backfill_checkpoint_tool_calls(task_id, run_id, checkpoint_records)
            outcome = _stream_and_record(
                task_graph, graph_input,
                context,
                config, run_id, saved_ids,
            )
            if isinstance(outcome, ApprovalPending):
                return outcome
            final_state = outcome

            if final_state is None:
                raise RuntimeError("Agent 没有返回状态")

            last_message = final_state["messages"][-1]
            if not isinstance(last_message, AIMessage) or last_message.tool_calls:
                raise RuntimeError("本次运行没有产生最终回复")

            answer = str(last_message.content)
            if final_state["decision"] == "waiting" and final_state.get("review_stalls"):
                draft = get_run(run_id).get("draft_answer")
                if draft and draft != answer and len(draft) > len(answer):
                    answer = draft
            answer = _answer_with_verification(answer, final_state)
            calls_this_run = final_state["model_calls"] - previous_calls
            next_id = finish_task_run(
                run_id=run_id,
                task_id=task_id,
                next_objective=instruction if final_state.get("turn_end") == "new_goal" else None,
                answer=answer,
                calls_this_run=calls_this_run,
                total_calls=final_state["model_calls"],
                decision=final_state["decision"],
                criteria=final_state["acceptance_criteria"],
                user_criteria=final_state["user_criteria"],
                progress_summary=final_state["progress_summary"],
            )
            return GoalSwitch(next_id) if next_id else answer

        except Exception as error:
            latest = task_graph.get_state(config).values
            if latest:
                update_task_usage(
                    task_id,
                    int(latest.get("model_calls", previous_calls)),
                )
            fail_run(run_id, str(error), paused=isinstance(error, JobStopped))
            raise


def resume_approval(run_id: int, approved: bool) -> str | ApprovalPending:
    record = get_run(run_id)
    if record["task_id"] is not None:
        with _task_execution(record["task_id"]):
            from app.persistence.coordination import clear_stop
            clear_stop(record["task_id"])
            return _resume_approval(get_run(run_id), approved)
    return _resume_approval(record, approved)


@mcp_run()
def _resume_approval(record: dict, approved: bool) -> str | ApprovalPending:
    run_id = record["id"]
    if record["status"] != "awaiting_approval":
        raise ValueError("此运行没有待处理的审批")
    root = resolve_workspace(record["repo_path"])
    task_id = record["task_id"]
    if task_id is None:
        context = _context_with_mcp(WorkspaceContext(
            root=root, objective=record["question"],
            permission_mode=record["permission_mode"],
            external_files=restore_external_files(record["external_files"]),
        ))
        from app.persistence.threads import recent
        context = replace(context,thread_history=tuple(recent(record["thread_id"])))
        thread_id = f"run-{run_id}"
        recursion_limit = 50
    else:
        task = get_task(task_id)
        context = _context_with_mcp(WorkspaceContext(
            root=root, objective=task["objective"], task_id=task_id,
            max_model_calls=task["max_model_calls"], initial_calls=record["start_model_calls"],
            external_files=restore_external_files(task["external_files"]),
            permission_mode=record["permission_mode"],
        ))
        thread_id = f"task-{task_id}"
        recursion_limit = max(100000, 4 * task["max_model_calls"] + 10)
    config = {"configurable": {"thread_id": thread_id},
              "recursion_limit": recursion_limit}

    with SqliteSaver.from_conn_string(str(CHECKPOINT_DB)) as checkpointer:
        graph = build_workflow(checkpointer=checkpointer)
        snapshot = graph.get_state(config)
        if snapshot.next != ("human_approval",) or (
            snapshot.values.get("approval_request") != record["approval_request"]
        ):
            raise ValueError("审批请求与保存的执行状态不一致")
        if record["approval_request"].get("mcp_catalog_fingerprint", "") != context.mcp_fingerprint:
            raise ValueError("MCP 工具配置或参数已改变，不能沿用之前的审批")
        saved_ids = {item["tool_call_id"] for item in
                     extract_tool_calls(snapshot.values.get("messages", []))}
        resume_run(run_id)
        try:
            outcome = _stream_and_record(
                graph, Command(resume=approved), context, config, run_id, saved_ids,
            )
            if isinstance(outcome, ApprovalPending):
                return outcome
            last_message = outcome["messages"][-1]
            if not isinstance(last_message, AIMessage) or last_message.tool_calls:
                raise RuntimeError("本次运行没有产生最终回复")
            answer = _answer_with_verification(str(last_message.content), outcome)
            if task_id is None:
                finish_run(run_id, answer, outcome["model_calls"])
            else:
                finish_task_run(
                    run_id=run_id, task_id=task_id, answer=answer,
                    calls_this_run=outcome["model_calls"] - record["start_model_calls"],
                    total_calls=outcome["model_calls"],
                    decision=outcome["decision"],
                    criteria=outcome["acceptance_criteria"],
                    user_criteria=outcome["user_criteria"],
                    progress_summary=outcome["progress_summary"],
                )
            return answer
        except Exception as error:
            fail_run(run_id, str(error), paused=isinstance(error, JobStopped))
            raise


def start_task(
    repo_path: str,
    objective: str,
    max_model_calls: int = DEFAULT_TASK_MODEL_CALLS,
    user_criteria: list[str] | None = None,
    external_files: list[dict] | None = None,
    *, thread_id: int | None = None, permission_mode: str = "ask",
    model_profile: str = "",
) -> int:
    root = resolve_workspace(repo_path)
    grants = grant_external_files(root, external_files)
    return create_task(
        str(root), objective, max_model_calls,
        acceptance_criteria=user_criteria, thread_id=thread_id,
        external_files=[grant.as_record() for grant in grants],
        permission_mode=permission_mode,
        model_profile=_model_selection(model_profile),
    )


def change_task_model(task_id, selection):
    from app.persistence.coordination import connection
    from app.persistence.history import run_history

    choice = resolve(selection).selection
    get_task(task_id)
    with _task_execution(task_id, probe=True), _task_execution(task_id, "supervisor", probe=True):
        if any(r["status"] == "awaiting_approval" for r in run_history(task_id)):
            raise ValueError("请先处理待审批操作，再切换模型")
        with connection(write=True) as conn:
            conn.execute("UPDATE tasks SET model_profile=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                         (choice, task_id))
    return get_task(task_id)


def change_task_permissions(task_id: int, permission_mode: str) -> dict:
    """Change permissions only between execution turns, across CLI and GUI."""
    from app.security.permissions import validate
    from app.persistence.history import run_history

    validate(permission_mode)
    with _task_execution(task_id, probe=True):
        if any(run["status"] == "awaiting_approval" for run in run_history(task_id)):
            raise ValueError("请先处理待审批操作，再切换权限")
        from app.persistence.db import set_task_permission_mode
        set_task_permission_mode(task_id, permission_mode)
        return get_task(task_id)


def add_task_external_files(task_id: int, files: list[dict], *,
                            replace_modes: bool = False) -> list[dict]:
    task = get_task(task_id)
    if task["status"] not in ("active", "budget_limited", "completed", "blocked", "paused", "waiting"):
        raise ValueError(f"任务当前不能添加文件：{task['status']}")
    root = resolve_workspace(task["repo_path"])
    previous = restore_external_files(task["external_files"])
    for grant in previous:
        grant.checked_path()
    if replace_modes:
        incoming = grant_external_files(root, files)
        updated = {grant.resolved_path: grant for grant in previous}
        updated.update((grant.resolved_path, grant) for grant in incoming)
        records = [grant.as_record() for grant in updated.values()]
        set_task_external_files(task_id, records)
        return records
    combined = [
        {"path": str(grant.path), "mode": "write" if grant.writable else "read",
         "kind": grant.kind}
        for grant in previous
    ]
    combined.extend(files)
    grants = grant_external_files(root, combined)
    records = [grant.as_record() for grant in grants]
    set_task_external_files(task_id, records)
    return records
