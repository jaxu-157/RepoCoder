"""Conversation history is shared. Plans, checkpoints and grants stay with the goal."""
from app.persistence.coordination import rows


def migrate(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS threads(
        id INTEGER PRIMARY KEY, repo_path TEXT NOT NULL, title TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS turns(
        id INTEGER PRIMARY KEY, thread_id INTEGER NOT NULL REFERENCES threads(id),
        task_id INTEGER REFERENCES tasks(id), kind TEXT NOT NULL, question TEXT NOT NULL,
        status TEXT NOT NULL, budget INTEGER, start_usage INTEGER DEFAULT 0,
        answer TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, finished_at TEXT)""")
    for table, column, kind in (
        ("tasks","thread_id","INTEGER REFERENCES threads(id)"),
        ("tasks","turn_budget","INTEGER"),
        ("runs","turn_id","INTEGER REFERENCES turns(id)"),
        ("runs","draft_answer","TEXT"),
        ("agents","conversation_id","INTEGER REFERENCES threads(id)"),
    ):
        if column not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    # For old tasks the conversation key is the original task key. Keep the
    # legacy agents.thread_id string as the checkpoint identifier.
    conn.execute("""INSERT OR IGNORE INTO threads(id,repo_path,title,created_at)
        SELECT id,repo_path,substr(objective,1,100),created_at FROM tasks WHERE thread_id IS NULL""")
    conn.execute("UPDATE tasks SET thread_id=id WHERE thread_id IS NULL")
    conn.execute("""UPDATE agents SET conversation_id=(SELECT thread_id FROM tasks
        WHERE id=agents.task_id) WHERE conversation_id IS NULL""")
    for name in ("task_executor","task_supervisor","assign_executor"):
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS new_conversation AFTER INSERT ON tasks
        WHEN NEW.thread_id IS NULL BEGIN
        INSERT INTO threads(repo_path,title) VALUES(NEW.repo_path,substr(NEW.objective,1,100));
        UPDATE tasks SET thread_id=last_insert_rowid() WHERE id=NEW.id;
        END""")
    for op,name in (("INSERT","attached"),("UPDATE OF thread_id","linked")):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS agents_{name} AFTER {op} ON tasks
        WHEN NEW.thread_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM agents
          WHERE conversation_id=NEW.thread_id AND role='executor') BEGIN
        INSERT INTO agents(task_id,conversation_id,role,thread_id,budget) VALUES
          (NEW.id,NEW.thread_id,'executor','task-'||NEW.id,NULL),
          (NEW.id,NEW.thread_id,'supervisor','task-'||NEW.id||'-supervisor',100);
        END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS child_conversation AFTER INSERT ON agents
        WHEN NEW.conversation_id IS NULL BEGIN
        UPDATE agents SET conversation_id=(SELECT thread_id FROM tasks WHERE id=NEW.task_id)
            WHERE id=NEW.id;
        END""")
    conn.execute("""INSERT OR IGNORE INTO turns(id,thread_id,task_id,kind,question,status,answer,created_at,finished_at)
        SELECT r.id,t.thread_id,t.id,CASE WHEN a.role='supervisor' THEN 'question' ELSE 'execute' END,
        r.question,r.status,r.answer,r.created_at,r.finished_at
        FROM runs r JOIN tasks t ON t.id=r.task_id LEFT JOIN agents a ON a.id=r.agent_id
        WHERE r.turn_id IS NULL AND coalesce(a.lifecycle,'persistent')='persistent'""")
    conn.execute("""UPDATE runs SET turn_id=coalesce((SELECT parent_run_id FROM agents WHERE id=runs.agent_id),id)
        WHERE task_id IS NOT NULL AND turn_id IS NULL""")
    for rid,repo,question in conn.execute(
            "SELECT id,repo_path,question FROM runs WHERE task_id IS NULL AND turn_id IS NULL").fetchall():
        link_quick(conn,rid,repo,question)
    conn.execute("""CREATE TRIGGER IF NOT EXISTS run_turn AFTER INSERT ON runs
        WHEN NEW.task_id IS NOT NULL BEGIN
        UPDATE runs SET agent_id=coalesce(NEW.agent_id,(SELECT id FROM agents WHERE role='executor'
            AND conversation_id=(SELECT thread_id FROM tasks WHERE id=NEW.task_id))) WHERE id=NEW.id;
        INSERT INTO turns(id,thread_id,task_id,kind,question,status,budget,start_usage)
            SELECT NEW.id,thread_id,id,CASE WHEN NEW.trigger_type IN ('question','discuss','audit')
            THEN NEW.trigger_type ELSE 'execute' END,NEW.question,NEW.status,
            CASE WHEN NEW.trigger_type='question' THEN 4
                 WHEN NEW.trigger_type IN ('discuss','audit') THEN coalesce(turn_budget,12)
                 ELSE turn_budget END, model_calls_used FROM tasks
            WHERE id=NEW.task_id AND NEW.trigger_type!='delegated';
        UPDATE runs SET turn_id=coalesce((SELECT turn_id FROM runs WHERE id=(
            SELECT parent_run_id FROM agents WHERE id=NEW.agent_id)),NEW.id) WHERE id=NEW.id;
        END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS record_turn AFTER UPDATE OF status,answer,question ON runs
        WHEN NEW.turn_id=NEW.id BEGIN
        UPDATE turns SET status=CASE WHEN NEW.status='paused' THEN 'interrupted' ELSE NEW.status END,
            question=NEW.question,answer=NEW.answer,finished_at=NEW.finished_at WHERE id=NEW.id;
        END""")
    conn.execute("CREATE INDEX IF NOT EXISTS turns_history ON turns(thread_id,id)")
    conn.execute("CREATE INDEX IF NOT EXISTS tasks_thread ON tasks(thread_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS runs_turn ON runs(turn_id)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS actor_role ON agents(conversation_id,role)")


def history(thread_id, limit=60):
    return rows("""SELECT * FROM (SELECT * FROM turns WHERE thread_id=?
        ORDER BY id DESC LIMIT ?) ORDER BY id""",thread_id,limit)


def context_for(task_id, *, include_current=False):
    """Only user-visible exchanges, never grants or a different goal's pending tools."""
    items = rows("""SELECT task_id,kind,substr(question,1,400) AS question,
             substr(answer,1,1000) AS answer FROM turns
        WHERE thread_id=(SELECT thread_id FROM tasks WHERE id=?) AND status='completed'
          AND answer IS NOT NULL AND (? OR task_id IS NULL OR task_id<>? OR kind IN ('discuss','audit','question'))
        ORDER BY id DESC LIMIT 5""", task_id,include_current,task_id)
    return items[::-1]


def set_turn_budget(task_id, budget):
    from app.persistence.coordination import connection
    if budget is not None and budget < 3:
        raise ValueError("每轮预算至少 3 次")
    with connection(write=True) as conn:
        if not conn.execute("UPDATE tasks SET turn_budget=? WHERE id=?", (budget,task_id)).rowcount:
            raise ValueError("任务不存在")


def link_quick(conn, rid, repo, question, thread_id=None):
    if thread_id is None:
        thread_id = conn.execute("INSERT INTO threads(repo_path,title) VALUES(?,?)",
                                 (repo,question[:100])).lastrowid
    elif not conn.execute("SELECT 1 FROM threads WHERE id=? AND repo_path=?",
                          (thread_id,repo)).fetchone():
        raise ValueError("会话与仓库不匹配")
    conn.execute('''INSERT INTO turns(id,thread_id,kind,question,status,answer,created_at,finished_at)
        SELECT id,?,'quick',question,status,answer,created_at,finished_at FROM runs WHERE id=?''',
        (thread_id,rid))
    conn.execute("UPDATE runs SET turn_id=? WHERE id=?",(rid,rid))


def recent(thread_id):
    return rows('''SELECT task_id,kind,substr(question,1,400) AS question,substr(answer,1,1000) AS answer
        FROM turns WHERE thread_id=? AND status='completed' AND answer IS NOT NULL
        ORDER BY id DESC LIMIT 5''',thread_id)[::-1]
