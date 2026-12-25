import json
import sqlite3

from . import db



def start_run(repo_path: str, question: str, task_id: int | None = None,
              external_files: list[dict] | None = None, *, thread_id=None,
              permission_mode: str = "ask", model_profile: str = "") -> int:
    from app.security.permissions import validate
    validate(permission_mode)
    db.init_db()

    conn = sqlite3.connect(db.DB_PATH)
    try:
        cursor = conn.execute(
            """
            INSERT INTO runs (task_id, repo_path, question, external_files, permission_mode, status, trigger_type, model_profile)
            VALUES (?, ?, ?, ?, ?, ?, 'user', ?)
            """,
            (task_id, repo_path, question,
             json.dumps(external_files or [], ensure_ascii=False), permission_mode, "running", model_profile),
        )
        if task_id is None:
            from .threads import link_quick
            link_quick(conn,cursor.lastrowid,repo_path,question,thread_id)
        conn.commit()
        return cursor.lastrowid
    finally:
        conn.close()


def start_task_run(task_id: int, repo_path: str, question: str,
                   start_model_calls: int = 0) -> int:
    """Close abandoned runs and open this task's next run in one transaction."""
    db.init_db()
    conn = sqlite3.connect(db.DB_PATH)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """UPDATE runs SET status = 'interrupted',
                      error = '进程中断，已由后续运行接续',
                      finished_at = CURRENT_TIMESTAMP
               WHERE task_id = ? AND status = 'running' AND agent_id IN (SELECT id FROM agents WHERE role='executor')""",
            (task_id,),
        )
        conn.execute("""UPDATE runs SET status='interrupted',finished_at=CURRENT_TIMESTAMP
            WHERE task_id=? AND status='running' AND agent_id IN
              (SELECT id FROM agents WHERE lifecycle='temporary')""", (task_id,))
        cursor = conn.execute(
            "INSERT INTO runs (task_id, repo_path, question, permission_mode, status, start_model_calls, trigger_type) "
            "VALUES (?, ?, ?, (SELECT permission_mode FROM tasks WHERE id=?), 'running', ?, 'user')",
            (task_id, repo_path, question, task_id, start_model_calls),
        )
        conn.execute("""UPDATE jobs SET status='interrupted',finished=strftime('%s','now')
            WHERE task_id=? AND status IN ('queued','running','starting','stopping')
            AND run_id IN (SELECT id FROM runs WHERE status='interrupted')""", (task_id,))
        conn.execute("UPDATE tasks SET status='active' WHERE id=?", (task_id,))
        conn.execute("""UPDATE messages SET status='interrupted' WHERE task_id=? AND recipient='executor'
                      AND status='received' AND run_id IN (SELECT id FROM runs
                      WHERE status IN ('paused','failed','interrupted'))""",(task_id,))
        conn.commit()
        return int(cursor.lastrowid)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def finish_run(run_id: int, answer: str, model_calls: int) -> None:
    conn = sqlite3.connect(db.DB_PATH)
    try:
        conn.execute(
            """
            UPDATE runs
            SET answer = ?, status = ?, model_calls = ?,
                finished_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (answer, "completed", model_calls, run_id),
        )
        conn.commit()
    finally:
        conn.close()


def fail_run(run_id: int, error: str, *, paused=False) -> None:
    conn = sqlite3.connect(db.DB_PATH)
    try:
        conn.execute(
            """
            UPDATE runs
            SET error = ?, status = ?,
                finished_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (error, "paused" if paused else "failed", run_id),
        )
        if paused:
            conn.execute("""UPDATE tasks SET status='paused' WHERE id=(SELECT task_id FROM runs
                WHERE id=? AND agent_id IN (SELECT id FROM agents WHERE role='executor'))
                AND status='active'""",(run_id,))
        conn.commit()
    finally:
        conn.close()


def pause_run(run_id: int, request: dict) -> None:
    db.init_db()
    conn = sqlite3.connect(db.DB_PATH)
    try:
        conn.execute(
            "UPDATE runs SET status = 'awaiting_approval', approval_request = ? WHERE id = ?",
            (json.dumps(request, ensure_ascii=False), run_id),
        )
        conn.commit()
    finally:
        conn.close()


def resume_run(run_id: int) -> None:
    db.init_db()
    conn = sqlite3.connect(db.DB_PATH)
    try:
        changed = conn.execute(
            "UPDATE runs SET status = 'running', approval_request = NULL WHERE id = ? "
            "AND status = 'awaiting_approval'", (run_id,),
        )
        if changed.rowcount != 1:
            raise ValueError("此运行没有待处理的审批")
        conn.commit()
    finally:
        conn.close()


def get_run(run_id: int) -> dict:
    db.init_db()
    conn = sqlite3.connect(db.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT id, turn_id, next_task_id, (SELECT thread_id FROM turns WHERE id=runs.turn_id) AS thread_id, task_id, agent_id, trigger_type, repo_path, question, external_files, permission_mode, approval_request, "
            "start_model_calls, status, answer, draft_answer, progress_updates, error, model_calls, created_at, finished_at, model_profile "
            "FROM runs WHERE id = ?", (run_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"运行不存在：{run_id}")
        result = dict(row)
        result["external_files"] = json.loads(result["external_files"])
        result["approval_request"] = (json.loads(result["approval_request"])
                                      if result["approval_request"] else None)
        result["progress_updates"] = json.loads(result.get("progress_updates") or "[]")
        return result
    finally:
        conn.close()


def append_run_update(run_id: int, text: str) -> None:
    cleaned = text.strip()
    if not cleaned:
        return
    db.init_db()
    conn = sqlite3.connect(db.DB_PATH, timeout=10)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT progress_updates FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        if row is None:
            return
        updates = json.loads(row[0] or "[]")
        if updates and updates[-1].get("text") == cleaned:
            return
        updates.append({"text": cleaned[:1000]})
        if len(updates) > 50:
            updates = updates[-50:]
        conn.execute(
            "UPDATE runs SET progress_updates = ? WHERE id = ?",
            (json.dumps(updates, ensure_ascii=False), run_id),
        )
        conn.commit()
    finally:
        conn.close()


def list_runs(limit: int = 10) -> list[dict]:
    if not 1 <= limit <= 100:
        raise ValueError("limit 必须在 1 到 100 之间")

    db.init_db()
    conn = sqlite3.connect(db.DB_PATH)
    conn.row_factory = sqlite3.Row

    try:
        rows = conn.execute(
            """
            SELECT id, repo_path, question, answer, status,
                   model_calls, error, created_at, finished_at
            FROM runs
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()

        return [dict(row) for row in rows]
    finally:
        conn.close()
