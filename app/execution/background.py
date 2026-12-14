"""One independent worker per execution turn, shared by CLI and workbench."""
import json
import os
import subprocess
import sys
import time
import uuid
from threading import Thread

from app.execution import runner
from app.execution.jobs import JobStopped
from app.persistence import db
from app.persistence.coordination import clear_stop, connection, event, inbox, rows, stop_requested
from app.persistence.storage import PROJECT_ROOT


def busy(task_id, role="executor"):
    if role == "executor" and rows("SELECT 1 FROM launches WHERE task_id=? AND started>?",
                                   task_id, time.time()-90):
        return True
    try:
        with runner._task_execution(task_id, role, probe=True):
            return False
    except RuntimeError:
        return True


def _release(task_id, token):
    with connection() as conn:
        conn.execute("DELETE FROM launches WHERE task_id=? AND token=?", (task_id, token))


def _reap(proc, task_id, token):
    if proc.wait():
        with connection(write=True) as conn:
            if conn.execute("DELETE FROM launches WHERE task_id=? AND token=?", (task_id, token)).rowcount:
                conn.execute("INSERT INTO events(task_id,kind,detail) VALUES(?, 'error', ?)",
                             (task_id, f"后台进程未能启动，退出码 {proc.returncode}"))


def launch(task_id, instruction=None, *, approval=None, mode="execute", interrupt=False):
    db.get_task(task_id)
    if interrupt and (approval or not instruction or not instruction.strip()):
        raise ValueError("中断后需要新的指令")
    if not interrupt and busy(task_id):
        raise ValueError("执行 Agent 正在运行")
    token = uuid.uuid4().hex
    with connection(write=True) as conn:
        conn.execute("DELETE FROM launches WHERE task_id=? AND started<=?", (task_id, time.time()-90))
        if not conn.execute("INSERT OR IGNORE INTO launches VALUES(?,?,?)",
                            (task_id, token, time.time())).rowcount:
            raise ValueError("正在启动，请稍候")
        if interrupt:
            # Reserve the replacement first. Do not clear the stop flag until
            # the previous owner releases its execution lock and drains jobs.
            conn.execute("INSERT OR REPLACE INTO task_controls(task_id,stop_requested) VALUES(?,1)",(task_id,))
            conn.execute("""UPDATE jobs SET stop_requested=1 WHERE task_id=? AND finished IS NULL
                AND run_id IN (SELECT r.id FROM runs r JOIN agents a ON a.id=r.agent_id
                WHERE r.task_id=? AND a.role!='supervisor')""",(task_id,task_id))
            conn.execute("""UPDATE messages SET status='interrupted' WHERE task_id=?
                           AND recipient='executor' AND status='queued'""",(task_id,))
            conn.execute("INSERT INTO events(task_id,kind,detail) VALUES(?,'stop','正在中断当前轮次，随后处理新指令')",(task_id,))
        else:
            clear_stop(task_id, conn)
    try:
        proc = subprocess.Popen([sys.executable, "-m", "app.execution.background"],
                                cwd=PROJECT_ROOT, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=os.name != "nt",
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        with proc.stdin:
            proc.stdin.write(json.dumps([str(db.DB_PATH), str(runner.CHECKPOINT_DB), task_id,
                                         token, instruction, approval, mode, interrupt]).encode())
        Thread(target=_reap, args=(proc, task_id, token), daemon=True).start()
        return {"task_id": task_id, "status": "running", "run_id": approval[0] if approval else None}
    except Exception:
        _release(task_id, token)
        raise


def work(task_id, token, instruction, approval, mode="execute", interrupt=False):
    try:
        with runner._task_execution(task_id, wait=85 if interrupt else 0.2):
            with connection(write=True) as conn:
                if not conn.execute("DELETE FROM launches WHERE task_id=? AND token=?",
                                    (task_id, token)).rowcount:
                    return
                if interrupt:
                    clear_stop(task_id,conn)
            if stop_requested(task_id):
                raise JobStopped("用户在启动阶段停止了任务")
            if approval:
                record = db.get_run(approval[0])
                if record["task_id"] != task_id:
                    raise ValueError("审批任务不匹配")
                result = runner._resume_approval(record, approval[1])
            else:
                result = runner._run_task_turn(task_id, instruction, mode=mode, on_run_started=None)
            if isinstance(result, runner.GoalSwitch):
                if not stop_requested(task_id):
                    launch(result.task_id)
                return
            while not isinstance(result, runner.ApprovalPending) and inbox(task_id) and not stop_requested(task_id):
                task = db.get_task(task_id)
                if mode in ("discuss","audit") or task["status"] in ("paused","waiting") or task["model_calls_used"] >= task["max_model_calls"]:
                    break
                # A message may arrive while the final review is already running.
                first = inbox(task_id)[0]["id"]
                result = runner._run_task_turn(task_id, "处理排队的用户指令。", on_run_started=None)
                if any(m["id"] == first for m in inbox(task_id)):
                    break
            task = db.get_task(task_id)
            if isinstance(result, runner.ApprovalPending):
                event(task_id, "approval", f"运行 #{result.run_id} 等待审批")
            else:
                label = {"active":"目标可继续","paused":"目标已暂停","waiting":"等待用户指令","completed": "已完成", "blocked": "遇到阻塞", "budget_limited": "预算已用尽"}
                event(task_id, "turn", "本轮执行结束，" + label.get(task["status"], task["status"]))
    except JobStopped as exc:
        event(task_id, "paused", str(exc))
    except Exception as exc:
        event(task_id, "error", str(exc)[:1500])
        raise
    finally:
        _release(task_id, token)


if __name__ == "__main__":
    data, checkpoints, *request = json.load(sys.stdin.buffer)
    if data != str(db.DB_PATH) or checkpoints != str(runner.CHECKPOINT_DB):
        raise RuntimeError("后台进程与客户端的数据库路径不一致")
    work(*request)
