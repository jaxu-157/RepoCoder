"""Read-only turns do not touch the execution checkpoint or project acceptance."""
import json
from langchain.messages import HumanMessage, SystemMessage

from app.agent import assistants
from app.agent.context import WorkspaceContext
from app.agent.model import create_model
from app.execution.jobs import JobStopped
from app.persistence import db
from app.persistence.coordination import connection, stop_requested
from app.persistence.progress import live_task_state
from app.persistence.threads import context_for
from app.security.external_files import restore_external_files
from app.workspace import resolve_workspace


def discuss(task_id, question, mode, on_run_started=None):
    task = db.get_task(task_id)
    if mode not in {"audit","discuss"} or not question.strip():
        raise ValueError("请输入只读讨论内容")
    with connection(write=True) as conn:
        first = not conn.execute("SELECT 1 FROM runs WHERE task_id=? LIMIT 1", (task_id,)).fetchone()
        if mode == "audit" or first:
            conn.execute("""UPDATE tasks SET status='paused' WHERE id=?
                            AND status IN ('active','waiting','budget_limited')""",(task_id,))
        rid = conn.execute("""INSERT INTO runs(task_id,repo_path,question,status,trigger_type)
            VALUES(?,?,?,'running',?)""",(task_id,task["repo_path"],question,mode)).lastrowid
    try:
        if on_run_started:
            on_run_started(rid)
        from app.agent.supervisor import snapshot
        info = snapshot(task_id)
        state = dict(last_execution_failure=info["last_execution_failure"],
                     objective=task["objective"][:2500], progress=live_task_state(task_id),
                     materials=[dict(id=i, path=f["path"], kind=f.get("kind", "file"))
                                for i, f in enumerate(task["external_files"])],
                     history=context_for(task_id,include_current=True),
                     jobs=[{key:j[key] for key in ("id","run_id","label","status","exit_code","elapsed")}
                           for j in info["jobs"]], events=info["events"][:4])
        messages = [
            SystemMessage(content="用户显式选择了只读命令。限制仅适用于本轮，普通消息仍由完整执行 Agent 接收。只回答本轮问题，不能继续项目、修改文件或启动耗时工作。"
                          "历史、计划和日志是背景资料。结合现有证据和作业编号回答，区分事实与推断。"
                          "可用 inspect_job 查看具体作业。回答后结束本轮，不进行项目验收。"),
            HumanMessage(content="会话资料\n"+json.dumps(state,ensure_ascii=False)),
            HumanMessage(content=question),
        ]
        budget = task["turn_budget"] or 12
        ctx = WorkspaceContext(resolve_workspace(task["repo_path"]), task_id=task_id, run_id=rid,
                               agent_id=db.get_run(rid)["agent_id"], readonly=True,
                               external_files=restore_external_files(task["external_files"]),
                               sandbox_scope=f"discussion-{rid}", max_model_calls=budget)
        answer, used = assistants.assistant_loop(ctx,create_model(timeout=180,max_retries=0),
                                                  messages,budget,discussion=True)
        if stop_requested(task_id):
            raise JobStopped("本轮讨论已停止")
        db.finish_run(rid,answer,used)
        return answer
    except Exception as exc:
        db.fail_run(rid,str(exc),paused=isinstance(exc,JobStopped))
        raise
