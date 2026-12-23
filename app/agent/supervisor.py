"""Read-only, on-demand supervisor with a separate history and quota."""
import json
import time

from langchain.messages import HumanMessage, SystemMessage, AIMessage

from app.agent.model import create_model
from app.config import deadline_warning_seconds
from app.agent.prompts import SUPERVISOR_PROMPT
from app.execution import runner
from app.execution.background import busy
from app.persistence import db
from app.persistence.coordination import connection, rows, stop_requested
from app.persistence.history import last_execution_failure, run_history


def snapshot(task_id):
    task = db.get_task(task_id)
    now = time.time()
    running = busy(task_id)
    agents = rows("SELECT * FROM agents WHERE conversation_id=(SELECT thread_id FROM tasks WHERE id=?) AND role='supervisor'", task_id)[0]
    from app.agent.assistants import children
    supervising = busy(task_id, "supervisor")
    jobs = rows("""SELECT j.*,a.role AS role FROM jobs j LEFT JOIN agents a ON a.id=j.agent_id
        WHERE j.task_id=? ORDER BY
        j.status IN ('queued','starting','running','stopping') DESC,j.id DESC LIMIT 24""", task_id)
    for job in jobs:
        job.pop("result", None)
        owner_running = supervising if job["role"] == "supervisor" else running
        job["elapsed"] = max(0, int((job["finished"] or now) - job["started"]))
        job["silent"] = max(0, int((job["finished"] or now) - job["progress_at"]))
        job["remaining"] = max(0, int(job["deadline"] - now)) if not job["finished"] and job["deadline"] else None
        job["deadline_near"] = bool(job["remaining"] is not None and job["status"] == "running"
                                    and 0 < job["deadline"] - now <= deadline_warning_seconds(
                                        job["deadline"] - job["started"]))
        if not job["finished"] and (not owner_running or (job["status"] != "queued" and now - job["heartbeat"] > 60)):
            job["status"] = "lost"
        elif not job["finished"] and job["stop_requested"]:
            job["status"] = "stopping"
    latest = run_history(task_id, limit=1)
    last = latest[0] if latest else {}
    delegates = children(task_id)
    for delegate in delegates:
        if not running and delegate["status"] == "running":
            delegate["status"] = "interrupted"
    return {
        "last_execution_failure": last_execution_failure(task_id),
        "running": running, "stopping": running and stop_requested(task_id),
        "model_timeout": bool(running and last.get("status") == "running" and rows(
            """SELECT 1 FROM model_calls WHERE run_id=? AND status='timed_out'
               AND purpose IN ('execution','review','summary') LIMIT 1""", last["id"])),
        "supervising": supervising, "children": delegates,
        "legacy": running and last.get("trigger_type") == "legacy" and last.get("status") == "running",
        "executor": {"run": last.get("id"), "state": last.get("status"),
                     "task": task["status"], "summary": task["progress_summary"][-1500:],
                     "answer": (last.get("answer") or "")[-1600:], "error": last.get("error"),
                     "used": task["model_calls_used"], "budget": task["max_model_calls"] or "不限"},
        "used": agents["used"], "budget": agents["budget"], "jobs": jobs,
        "messages": rows("SELECT * FROM messages WHERE task_id=? AND recipient='executor' ORDER BY id DESC LIMIT 12", task_id),
        "queued": rows("SELECT count(*) AS n FROM messages WHERE task_id=? AND recipient='executor' AND status='queued'", task_id)[0]["n"],
        "events": rows("SELECT * FROM events WHERE task_id=? ORDER BY id DESC LIMIT 8", task_id),
        "environment_checks": rows("""SELECT tool_name,substr(result,1,2200) AS result FROM tool_calls
            WHERE run_id=? AND tool_name IN ('inspect_python_environment','select_python_environment')
            AND status='success' ORDER BY id DESC LIMIT 3""", last.get("id")),
        "tools": rows("SELECT tool_name,status FROM tool_calls WHERE run_id=? ORDER BY id DESC LIMIT 6",
                      last.get("id")),
        "usage": rows("""SELECT purpose,provider,model,mode,served_model,count(*) AS calls,
                    sum(model_calls.status != 'ok') AS failures,sum(input_tokens) AS inputs,
                    sum(output_tokens) AS outputs,sum(cached_tokens) AS cached,
                    sum(reasoning_tokens) AS reasoning,sum(duration_ms) AS duration_ms,
                    CASE WHEN count(cost_cny)=count(*) THEN sum(cost_cny) END AS cost_cny
                    FROM model_calls JOIN runs ON runs.id=model_calls.run_id
                    WHERE task_id=? GROUP BY purpose,provider,model,mode,served_model""", task_id),
    }


def ask(task_id, question):
    task = db.get_task(task_id)
    if not question.strip():
        raise ValueError("请输入监管问题")
    with runner._task_execution(task_id, "supervisor"):
        from app.persistence.threads import context_for
        history = context_for(task_id,include_current=True)
        state = snapshot(task_id)
        with connection(write=True) as conn:
            agent = conn.execute("SELECT * FROM agents WHERE conversation_id=(SELECT thread_id FROM tasks WHERE id=?) AND role='supervisor'",
                                 (task_id,)).fetchone()
            if agent["used"] >= agent["budget"]:
                raise ValueError("监管预算已用尽，仍可免费查看 /status 或提高监管预算")
            conn.execute("UPDATE agents SET used=used+1 WHERE id=?", (agent["id"],))
            conn.execute("""UPDATE runs SET status='interrupted',finished_at=CURRENT_TIMESTAMP
                            WHERE agent_id=? AND task_id=? AND status='running'""", (agent["id"],task_id))
            conn.execute("""UPDATE jobs SET status='interrupted',finished=? WHERE agent_id=?
                          AND task_id=? AND finished IS NULL""",(time.time(),agent["id"],task_id))
            rid = conn.execute("""INSERT INTO runs(task_id,agent_id,repo_path,question,status,trigger_type)
               VALUES(?,?,?,?,'running','question')""",
               (task_id, agent["id"], task["repo_path"], question)).lastrowid
        try:
            from app.persistence.progress import live_task_state
            progress = live_task_state(task_id)
            state["progress"] = {key: progress.get(key) for key in (
                "pending_tools", "plan", "progress_summary", "next_action")}
            state["objective"] = task["objective"][:2000]
            # Keep a compact timeline even when detailed output is limited to recent jobs.
            state["job_history"] = [
                {key: job[key] for key in ("id", "run_id", "status", "label", "exit_code", "elapsed")}
                for job in state["jobs"] if job["finished"]
            ]
            state["jobs"] = [j for i,j in enumerate(state["jobs"]) if i < 2 or not j["finished"]][:10]
            for job in state["jobs"]:
                job["tail"] = job["tail"][-1500:]
            state["children"] = state["children"][:6]
            for item in state["children"]:
                item["result"] = item["result"][:400]
            for m in state["messages"]:
                m["body"] = m["body"][:500]
            db.save_tool_calls(rid, [{"tool_call_id": f"status-{rid}", "tool_name": "get_task_status",
                             "arguments": {"task_id": task_id}, "status": "success", "result": state}])
            messages = [SystemMessage(content=SUPERVISOR_PROMPT)]
            for turn in history:
                if turn["answer"]:
                    messages.extend([HumanMessage(content=turn["question"][:1000]),
                                     AIMessage(content=turn["answer"][:1500])])
            messages.extend([HumanMessage(content="只读快照\n" + json.dumps(state, ensure_ascii=False)),
                             HumanMessage(content=question)])
            from app.agent.assistants import assistant_loop
            from app.agent.context import WorkspaceContext
            from app.workspace import resolve_workspace
            ctx = WorkspaceContext(resolve_workspace(task["repo_path"]),task_id=task_id,run_id=rid,
                agent_id=agent["id"],sandbox_scope=f"supervisor-{task_id}",readonly=True)
            answer, used = assistant_loop(ctx,create_model(timeout=90,max_retries=0),messages,
                                          min(4,agent["budget"]-agent["used"]),True)
            db.finish_run(rid,answer,used)
            return answer
        except Exception as error:
            db.fail_run(rid, str(error))
            raise
