"""Data shared by task workers, the supervisor and both clients."""
import sqlite3
import time
from contextlib import closing, contextmanager

from app.persistence import db
from app.config import MAX_EXTENSION_SECONDS


def migrate(conn):
    # Called inside the schema transaction. Older clients may still insert tasks/runs.
    conn.execute("""CREATE TABLE IF NOT EXISTS agents(
        id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL REFERENCES tasks(id),
        role TEXT NOT NULL, thread_id TEXT NOT NULL UNIQUE, parent_agent_id INTEGER,
        lifecycle TEXT NOT NULL DEFAULT 'persistent', budget INTEGER, used INTEGER DEFAULT 0,
        UNIQUE(task_id,role))""")
    columns = {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
    if "agent_id" not in columns:
        conn.execute("ALTER TABLE runs ADD COLUMN agent_id INTEGER REFERENCES agents(id)")
    if "trigger_type" not in columns:
        conn.execute("ALTER TABLE runs ADD COLUMN trigger_type TEXT DEFAULT 'legacy'")
    for role, suffix, budget in (("executor", "", None), ("supervisor", "-supervisor", 100)):
        conn.execute("""INSERT OR IGNORE INTO agents(task_id,role,thread_id,budget)
            SELECT id,?, 'task-'||id||?,? FROM tasks""", (role, suffix, budget))
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS task_{role} AFTER INSERT ON tasks
            BEGIN INSERT INTO agents(task_id,role,thread_id,budget)
            VALUES(NEW.id,'{role}','task-'||NEW.id||'{suffix}',{budget or 'NULL'}); END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS assign_executor AFTER INSERT ON runs
        WHEN NEW.agent_id IS NULL AND NEW.task_id IS NOT NULL
        BEGIN UPDATE runs SET agent_id=(SELECT id FROM agents WHERE task_id=NEW.task_id
          AND role='executor') WHERE id=NEW.id; END""")
    conn.execute("""UPDATE runs SET agent_id=(SELECT id FROM agents WHERE task_id=runs.task_id
        AND role='executor') WHERE task_id IS NOT NULL AND agent_id IS NULL""")
    conn.execute("""CREATE TABLE IF NOT EXISTS launches(
        task_id INTEGER PRIMARY KEY, token TEXT, started REAL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS task_controls(
        task_id INTEGER PRIMARY KEY, stop_requested INTEGER NOT NULL DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS messages(
        id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, recipient TEXT NOT NULL,
        body TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued', run_id INTEGER,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS jobs(
        id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, run_id INTEGER NOT NULL,
        tool_call_id TEXT NOT NULL, label TEXT NOT NULL, status TEXT NOT NULL,
        pid INTEGER, started REAL, deadline REAL, heartbeat REAL, progress_at REAL,
        tail TEXT DEFAULT '', exit_code INTEGER, finished REAL, stop_requested INTEGER DEFAULT 0,
        UNIQUE(run_id,tool_call_id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS events(
        id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, job_id INTEGER,
        kind TEXT NOT NULL, detail TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS model_calls(
        id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL, purpose TEXT NOT NULL,
        model TEXT, input_tokens INTEGER, output_tokens INTEGER, cached_tokens INTEGER,
        duration_ms INTEGER, status TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    for table, fields in {
        "agents": {"mode":"TEXT", "stop_requested":"INTEGER DEFAULT 0", "parent_run_id":"INTEGER"},
        "tasks": {"child_calls":"INTEGER NOT NULL DEFAULT 0"},
        "jobs": {"sandbox":"TEXT", "executable":"TEXT", "environment":"TEXT", "agent_id":"INTEGER",
                 "readonly":"INTEGER DEFAULT 0", "result":"TEXT", "submitted":"REAL"},
    }.items():
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, typ in fields.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_children ON agents(parent_run_id,lifecycle)")
    for table, columns in (("runs", "agent_id,id"), ("messages", "task_id,status,id"),
                           ("events", "task_id,id"), ("jobs", "task_id,id"),
                           ("model_calls", "run_id")):
        conn.execute(f"CREATE INDEX IF NOT EXISTS ix_{table}_agent ON {table}({columns})")


@contextmanager
def connection(*, write=False):
    with closing(sqlite3.connect(db.DB_PATH, timeout=10)) as conn, conn:
        conn.row_factory = sqlite3.Row
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn


def rows(sql, *args):
    with connection() as conn:
        return [dict(row) for row in conn.execute(sql, args)]


def event(task_id, kind, detail, job_id=None):
    with connection() as conn:
        conn.execute("INSERT INTO events(task_id,job_id,kind,detail) VALUES(?,?,?,?)",
                     (task_id, job_id, kind, detail))


def enqueue(task_id, body):
    if not body.strip():
        raise ValueError("指令不能为空")
    db.get_task(task_id)
    with connection(write=True) as conn:
        return conn.execute("""INSERT INTO messages(task_id,recipient,body)
            VALUES(?,'executor',?)""", (task_id, body.strip())).lastrowid


def inbox(task_id, *, after=0):
    return rows("""SELECT id,body FROM messages WHERE task_id=? AND recipient='executor'
                   AND status='queued' AND id>? ORDER BY id LIMIT 10""", task_id, after)


def pending_through(task_id):
    # A stopped run's received messages can be requeued by start_task_run.
    return rows("""SELECT coalesce(max(id),0) AS last FROM messages WHERE task_id=?
                   AND recipient='executor' AND status IN ('queued','received')""", task_id)[0]["last"]


def acknowledge(task_id, run_id, ids):
    if not ids:
        return
    with connection() as conn:
        conn.executemany("""UPDATE messages SET status='received',run_id=?,updated_at=CURRENT_TIMESTAMP
            WHERE task_id=? AND id=? AND status='queued'""", [(run_id, task_id, i) for i in ids])


def active_jobs(task_id):
    return rows("""SELECT * FROM jobs WHERE task_id=? AND status IN ('queued','starting','running')
                   ORDER BY id""", task_id)


def stop_requested(task_id):
    result = rows("SELECT stop_requested FROM task_controls WHERE task_id=?", task_id)
    return bool(result and result[0]["stop_requested"])


def clear_stop(task_id, conn=None):
    if conn is None:
        with connection(write=True) as own:
            clear_stop(task_id, own)
        return
    conn.execute("""INSERT INTO task_controls(task_id,stop_requested) VALUES(?,0)
        ON CONFLICT(task_id) DO UPDATE SET stop_requested=0""", (task_id,))


def request_stop(task_id):
    from app.execution.background import busy

    db.get_task(task_id)
    if not busy(task_id):
        raise ValueError("任务当前没有正在运行的执行 Agent")
    with connection(write=True) as conn:
        recent = conn.execute("""SELECT trigger_type FROM runs WHERE task_id=?
            AND agent_id=(SELECT id FROM agents WHERE conversation_id=(SELECT thread_id FROM tasks WHERE id=?) AND role='executor')
            ORDER BY id DESC LIMIT 1""", (task_id, task_id)).fetchone()
        launching = conn.execute("SELECT 1 FROM launches WHERE task_id=?", (task_id,)).fetchone()
        if recent and recent[0] == "legacy" and not launching:
            raise ValueError("旧版启动的任务无法从新版工作台停止，请在启动旧版 GUI 的终端按 Ctrl+C")
        # The user can pause before the worker creates its first run.
        if launching:
            conn.execute("DELETE FROM launches WHERE task_id=?", (task_id,))
            conn.execute("UPDATE tasks SET status='paused' WHERE id=? AND status='active'", (task_id,))
        conn.execute("""INSERT INTO task_controls(task_id,stop_requested) VALUES(?,1)
            ON CONFLICT(task_id) DO UPDATE SET stop_requested=1""", (task_id,))
        conn.execute("""UPDATE jobs SET stop_requested=1 WHERE task_id=?
            AND status IN ('queued','starting','running')
            AND NOT EXISTS (SELECT 1 FROM runs r JOIN agents a ON a.id=r.agent_id
                            WHERE r.id=jobs.run_id AND a.role='supervisor')""", (task_id,))
        conn.execute("""INSERT INTO events(task_id,kind,detail) VALUES(?,'stop',
            '已请求暂停执行，正在等待当前操作结束')""", (task_id,))
    return "已请求暂停执行"


def control(task_id, job_id, action, seconds=0):
    with connection(write=True) as conn:
        job = conn.execute("""SELECT * FROM jobs WHERE task_id=? AND id=? AND status IN ('queued','starting','running')
                            AND stop_requested=0""", (task_id, job_id)).fetchone()
        if not job or (job["status"] == "running" and (time.time() - job["heartbeat"] > 60 or job["deadline"] <= time.time())):
            raise ValueError("作业已结束、停止中或失去联系，请刷新状态")
        if action == "stop":
            conn.execute("UPDATE jobs SET stop_requested=1 WHERE id=?", (job_id,))
            detail = f"作业 #{job_id} 已收到停止请求，等待进程退出"
        elif action == "extend" and job["status"] == "running" and 1 <= seconds <= MAX_EXTENSION_SECONDS:
            conn.execute("UPDATE jobs SET deadline=deadline+? WHERE id=?", (seconds, job_id))
            detail = f"作业 #{job_id} 的截止时间已延后 {seconds} 秒"
        else:
            raise ValueError("请选择停止或延长 1 至 86400 秒")
        conn.execute("""INSERT INTO events(task_id,job_id,kind,detail) VALUES(?,?,?,?)""",
                     (task_id, job_id, action, detail))
        return detail


def increase_supervisor_budget(task_id, value):
    with connection(write=True) as conn:
        if not conn.execute("""UPDATE agents SET budget=? WHERE conversation_id=(SELECT thread_id FROM tasks WHERE id=?) AND role='supervisor'
                              AND budget<?""", (value, task_id, value)).rowcount:
            raise ValueError("新预算必须大于监管 Agent 当前额度")


def execution_limit(task_id):
    return rows("""SELECT min(max_model_calls, coalesce((SELECT start_usage+budget FROM turns
        WHERE task_id=tasks.id AND kind='execute' AND status='running'
        ORDER BY id DESC LIMIT 1),max_model_calls))-child_calls AS available
        FROM tasks WHERE id=?""", task_id)[0]["available"]
