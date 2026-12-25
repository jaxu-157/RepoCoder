"""Bounded live output and controls for commands inside the native kill-on-close job."""
import hashlib
import json
import math
import subprocess
from concurrent.futures import Future
import time
from contextvars import ContextVar, copy_context
from threading import Lock, Thread

from app.config import deadline_warning_seconds
from app.persistence.coordination import connection, event, rows, stop_requested

current_job = ContextVar("managed_command", default=None)


class JobStopped(RuntimeError):
    """Execution paused. Resume only on a new explicit turn."""


def _read(stream, buffers, index):
    with stream:
        while chunk := stream.read1(16384):
            buffers[index] += chunk
            if len(buffers[index]) > 2_100_000:
                buffers[index] = buffers[index][:1_000_000] + b"\n[output truncated]\n" + buffers[index][-1_000_000:]


def _tail(buffers):
    return "\n".join(b[-2200:].decode("utf-8", "replace") for b in buffers if b)


class Job:
    def __init__(self, runtime, argv, cwd=""):
        self.task = runtime.context.task_id
        self.run = runtime.context.run_id
        self.call = runtime.tool_call_id
        clean_cwd = (cwd or "").strip()
        prefix = f"[{clean_cwd}] " if clean_cwd and clean_cwd != "." else ""
        self.label = f"{prefix}{' '.join(argv)}"[:240]
        key_payload = {"argv": argv, "cwd": clean_cwd} if clean_cwd and clean_cwd != "." else argv
        self.command_key = hashlib.sha256(json.dumps(key_payload, ensure_ascii=False).encode()).hexdigest()
        self.id = None
        self.status = "starting"
        self.buffers = [b"", b""]
        self.waiting = False

        context = runtime.context
        self.agent = getattr(context, "agent_id", None)
        self.scope = getattr(context, "sandbox_scope", "") or f"task-{self.task}-run-{self.run}"
        self.readonly = getattr(context, "readonly", False)
        self.profile = self.executable = None
        self.environment = {}

    def check_stop(self):
        if stop_requested(self.task) and not self.scope.startswith("supervisor-"):
            raise JobStopped("用户已停止任务")
        if self.id and rows("SELECT id FROM jobs WHERE id=? AND stop_requested=1", self.id):
            raise JobStopped("作业已停止")
        if self.agent and rows("SELECT id FROM agents WHERE id=? AND stop_requested=1", self.agent):
            raise JobStopped("子 Agent 已停止")

    def check_retry(self, reason):
        """An identical long write command needs an explicit recovery decision."""
        if self.readonly or reason.strip():
            return
        previous = recovery_jobs(self.task, self.run)
        for job in previous:
            if job["status"] != "timed_out" or job["elapsed"] < 300 or job["readonly"]:
                continue
            if job["command_key"] == self.command_key:
                raise ValueError(f"同一命令在作业 #{job['id']} 超时。请先核对已有产物和断点，"
                                 "优先使用恢复参数。确需原命令重试时在 reason 说明核查结果和重试依据。")

    def wait_for_sandbox(self):
        if not self.waiting:
            event(self.task, "waiting", "正在等待沙箱或仓库资源，尚未开始计算命令时限", self.id)
            self.waiting = True

    def register(self):
        now = time.time()
        with connection(write=True) as conn:
            if conn.execute("SELECT count(*) FROM jobs WHERE run_id=? AND finished IS NULL",
                            (self.run,)).fetchone()[0] >= 16:
                raise ValueError("本轮已有 16 条未完成命令，请先等待现有作业")
            self.id = conn.execute("""INSERT INTO jobs(task_id,run_id,tool_call_id,label,
                status,started,deadline,heartbeat,progress_at,submitted,agent_id,readonly)
                VALUES(?,?,?,?,'queued',?,0,?,?,?,(SELECT agent_id FROM runs WHERE id=?),?)""",
                (self.task,self.run,self.call,self.label,now,now,now,now,self.run,self.readonly)).lastrowid

    def execute(self, function, root, argv, timeout, yield_time_ms=None, cwd=""):
        if yield_time_ms is not None and not 0 <= yield_time_ms <= 30000:
            raise ValueError("yield_time_ms 范围为 0 到 30000")
        self.register()
        if yield_time_ms is None:
            return self._work(function, root, argv, timeout, cwd)
        future = background_call(self.run, self._work, function, root, argv, timeout, cwd)
        try:
            return future.result(yield_time_ms/1000)
        except TimeoutError:
            return job_info(self.task, self.id)

    def _work(self, function, root, argv, timeout, cwd=""):
        token = current_job.set(self)
        try:
            self.check_stop()
            result = function(root, argv, timeout, cwd) if cwd else function(root, argv, timeout)
            if self.status in ("timed_out", "cancelled"):
                out, err = [b.decode("utf-8", "replace")[-12000:] for b in self.buffers]
                result.update(stdout=out, stderr=err + ("\n用户已停止" if self.status == "cancelled"
                                                        else "\n命令已到截止时间"),
                              cancelled=self.status == "cancelled", timed_out=self.status == "timed_out",
                              exit_code=None)
        except Exception as exc:
            result = {"exit_code":None,"stderr":str(exc),"cancelled":isinstance(exc, JobStopped)}
            if isinstance(exc, FileNotFoundError):
                result["error_type"] = "file_not_found"
        finally:
            current_job.reset(token)
        self.status = ("cancelled" if result.get("cancelled") else "timed_out" if result.get("timed_out")
                       else "completed" if result.get("exit_code")==0 else "failed")
        result.update(job_id=self.id, status=self.status)
        if self.status == "timed_out":
            result.update(command_key=self.command_key, recovery=(
                "已到硬时限，进程已终止。先检查输出、已完成产物和断点。"
                "能续跑时使用恢复参数和更长时限，无安全恢复方式时先说明重跑成本。"
            ))
        with connection() as conn:
            conn.execute("""UPDATE jobs SET status=?,finished=COALESCE(finished,?),result=?,
                tail=CASE WHEN tail='' THEN ? ELSE tail END WHERE id=?""",
                (self.status,time.time(),json.dumps(result,ensure_ascii=False),
                 (result.get("stderr") or result.get("stdout") or "")[-2200:],self.id))
        result.pop("command_key", None)
        return result

    def launch(self, command, *, cwd, env, timeout, **_):
        if not self.id:
            self.register()
        self.check_stop()
        start = progress = time.time()
        with connection(write=True) as conn:
            conn.execute("""UPDATE jobs SET status='starting',started=?,deadline=?,heartbeat=?,progress_at=?,
                sandbox=?,executable=?,environment=? WHERE id=?""",
                (start,start+timeout,start,start,self.profile,self.executable or str(command[0]),
                 json.dumps(self.environment,ensure_ascii=False),self.id))
        proc = None
        threads = []
        self.status = "failed"
        last_tail = ""
        warned_deadline = None
        silent = False
        try:
            proc = subprocess.Popen(command, cwd=cwd, env={**env, "PYTHONUNBUFFERED": "1"},
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for i, stream in enumerate((proc.stdout, proc.stderr)):
                reader = Thread(target=_read, args=(stream, self.buffers, i), daemon=True)
                reader.start()
                threads.append(reader)
            while proc.poll() is None:
                now = time.time()
                tail = _tail(self.buffers)
                if tail != last_tail:
                    last_tail, progress, silent = tail, now, False
                with connection(write=True) as conn:
                    stop, deadline = conn.execute("SELECT stop_requested,deadline FROM jobs WHERE id=?",
                                                  (self.id,)).fetchone()
                    remaining = deadline - now
                    state = "stopping" if stop or remaining <= 0 else "running"
                    conn.execute("""UPDATE jobs SET pid=?,status=?,heartbeat=?,progress_at=?,tail=?
                                    WHERE id=?""", (proc.pid, state, now, progress, tail, self.id))
                if state == "stopping":
                    self.status = "cancelled" if stop else "timed_out"
                    proc.kill()
                    proc.wait()
                    break
                if remaining <= deadline_warning_seconds(deadline-start) and warned_deadline != deadline:
                    event(self.task, "deadline", f"作业 #{self.id} 距截止约 {math.ceil(remaining)} 秒，可延长时限", self.id)
                    warned_deadline = deadline
                if not silent and now - progress >= 300:
                    event(self.task, "silent", f"作业 #{self.id} 仍在运行，5 分钟无新输出", self.id)
                    silent = True
                try:
                    proc.wait(timeout=min(1, remaining))
                except subprocess.TimeoutExpired:
                    pass
            else:
                self.status = "completed" if proc.returncode == 0 else "failed"
        finally:
            if proc and proc.poll() is None:
                proc.kill()
                proc.wait()
            for thread in threads:
                thread.join(timeout=2)
            end = time.time()
            tail = _tail(self.buffers)
            with connection(write=True) as conn:
                # A stop may have arrived between the last poll and natural process exit.
                if conn.execute("SELECT stop_requested FROM jobs WHERE id=?", (self.id,)).fetchone()[0]:
                    self.status = "cancelled"
                conn.execute("""UPDATE jobs SET status=?,finished=?,heartbeat=?,tail=?,exit_code=?,
                    progress_at=? WHERE id=?""", (self.status, end, end, tail, proc.returncode if proc else None,
                                                end if tail != last_tail else progress, self.id))
            if end - start >= 30 or self.status in ("cancelled", "timed_out"):
                label = {"completed": "已完成", "failed": "失败", "cancelled": "已停止",
                         "timed_out": "超时退出"}[self.status]
                event(self.task, self.status, f"作业 #{self.id} {label}，耗时 {int(end-start)} 秒", self.id)
        return subprocess.CompletedProcess(command, proc.returncode,
                                           *(b.decode("utf-8", "replace") for b in self.buffers))


_pending = {}
_guard = Lock()


def background_call(run, function, *args):
    """Run-owned workers survive tool returns. Join before the parent turn exits."""
    context = copy_context()
    future = Future()
    with _guard:
        _pending.setdefault(run, set()).add(future)

    def work():
        try:
            future.set_result(context.run(function, *args))
        except BaseException as exc:
            future.set_exception(exc)
        finally:
            with _guard:
                _pending[run].discard(future)
                if not _pending[run]:
                    del _pending[run]
    Thread(target=work, name=f"job-{run}", daemon=False).start()
    return future


def drain(run, *, cancel=False):
    if cancel:
        with connection(write=True) as conn:
            conn.execute("UPDATE agents SET stop_requested=1 WHERE parent_run_id=?", (run,))
            conn.execute("""UPDATE jobs SET stop_requested=1 WHERE finished IS NULL AND
                         (run_id=? OR agent_id IN (SELECT id FROM agents WHERE parent_run_id=?))""", (run,run))
    while True:
        with _guard:
            futures = list(_pending.get(run, ()))
        if not futures:
            return
        for future in futures:
            future.result()


def job_info(task, jid):
    found = rows("""SELECT id AS job_id,run_id,status,tail,exit_code,executable,started,deadline,progress_at,result
                    FROM jobs WHERE task_id=? AND id=?""",task,jid)
    if not found:
        raise ValueError("当前任务中没有该作业")
    info = found[0]
    result = info.pop("result")
    if result:
        info.update(json.loads(result))
    info.pop("command_key", None)
    if info["status"] == "running" and info["deadline"]:
        now = time.time()
        info["remaining_seconds"] = max(0, math.ceil(info["deadline"] - now))
        info["silent_seconds"] = max(0, int(now - (info["progress_at"] or info["started"])))
        info["deadline_near"] = 0 < info["remaining_seconds"] <= deadline_warning_seconds(
            info["deadline"] - info["started"])
    return info


def wake_for_deadline(ctx, job):
    """Interrupt a wait once per deadline, even across repeated wait_job calls."""
    if not job.get("deadline_near"):
        return False
    with connection(write=True) as conn:
        eligible = conn.execute("""SELECT 1 FROM jobs WHERE id=? AND task_id=? AND status='running'
            AND deadline=? AND stop_requested=0 AND (run_id=? OR agent_id IN
              (SELECT id FROM agents WHERE parent_run_id=?))
            AND NOT EXISTS (SELECT 1 FROM events WHERE job_id=jobs.id AND kind='deadline_wake'
              AND id>coalesce((SELECT max(id) FROM events WHERE job_id=jobs.id AND kind='extend'),0))""",
            (job["job_id"],ctx.task_id,job["deadline"],ctx.run_id,ctx.run_id)).fetchone()
        if not eligible:
            return False
        conn.execute("""INSERT INTO events(task_id,job_id,kind,detail)
                        VALUES(?,?,'deadline_wake',?)""",
                     (ctx.task_id,job["job_id"],f"作业 #{job['job_id']} 临近截止，已提前通知执行 Agent"))
    return True


def recovery_jobs(task_id, run_id):
    """Look across read-only conversations to the previous execution attempt."""
    return rows("""WITH relevant AS (
            SELECT ? AS id UNION ALL
            SELECT max(r.id) FROM runs r WHERE r.task_id=? AND r.id<?
              AND r.trigger_type IN ('user','legacy')
              AND EXISTS (SELECT 1 FROM jobs j JOIN runs jr ON jr.id=j.run_id
                          WHERE j.task_id=r.task_id AND jr.turn_id=r.id)
        )
        SELECT j.id,j.run_id,j.status,j.readonly,j.exit_code,
               CASE WHEN json_valid(j.result) THEN json_extract(j.result, '$.command_key') END AS command_key,
               CAST(j.finished-j.started AS INTEGER) AS elapsed
        FROM jobs j JOIN runs r ON r.id=j.run_id
        WHERE j.task_id=? AND r.turn_id IN (SELECT id FROM relevant)
          AND (j.status='timed_out' OR EXISTS (SELECT 1 FROM model_calls m
               WHERE m.run_id=r.turn_id AND m.status='timed_out'
                 AND m.purpose IN ('execution','review','summary')))
        ORDER BY j.id DESC LIMIT 16""",run_id,task_id,run_id,task_id)


def recovery_context(task_id, run_id):
    return [dict(job_id=j["id"], status=j["status"], run_id=j["run_id"],
                 elapsed_seconds=j["elapsed"], exit_code=j["exit_code"])
            for j in recovery_jobs(task_id,run_id)]
