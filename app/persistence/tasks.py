import json
import sqlite3

from . import db
from app.security.permissions import validate



def create_task(
    repo_path: str,
    objective: str,
    max_model_calls: int,
    acceptance_criteria: list[str] | None = None,
    external_files: list[dict] | None = None,
    *, thread_id: int | None = None,
    permission_mode: str = "ask",
    model_profile: str = "",
) -> int:
    if not objective.strip():
        raise ValueError("任务目标不能为空")
    if max_model_calls != 0 and max_model_calls < 3:
        raise ValueError("预算为 0 表示不限，否则至少为 3 次")
    validate(permission_mode)

    db.init_db()
    conn = sqlite3.connect(db.DB_PATH)
    try:
        if thread_id is not None and not conn.execute(
            "SELECT 1 FROM threads WHERE id=? AND repo_path=?", (thread_id, repo_path)
        ).fetchone():
            raise ValueError("会话不存在或仓库不匹配")
        cursor = conn.execute(
            """
            INSERT INTO tasks
                (repo_path, objective, user_criteria, acceptance_criteria,
                 external_files, permission_mode, status, max_model_calls, thread_id, model_profile)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                repo_path,
                objective,
                json.dumps(acceptance_criteria or [], ensure_ascii=False),
                json.dumps(acceptance_criteria or [], ensure_ascii=False),
                json.dumps(external_files or [], ensure_ascii=False),
                permission_mode, "active",
                max_model_calls, thread_id, model_profile,
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)
    finally:
        conn.close()


def get_task(task_id: int) -> dict:
    db.init_db()
    conn = sqlite3.connect(db.DB_PATH)
    conn.row_factory = sqlite3.Row

    try:
        row = conn.execute(
            """
            SELECT id, thread_id, turn_budget, repo_path, objective, user_criteria, acceptance_criteria,
                   external_files, permission_mode, model_profile,
                   status, progress_summary, max_model_calls,
                   model_calls_used, child_calls, created_at, updated_at
            FROM tasks
            WHERE id = ?
            """,
            (task_id,),
        ).fetchone()

        if row is None:
            raise ValueError(f"任务不存在：{task_id}")

        task = dict(row)
        task["user_criteria"] = json.loads(task["user_criteria"])
        task["acceptance_criteria"] = json.loads(task["acceptance_criteria"])
        task["external_files"] = json.loads(task["external_files"])
        return task
    finally:
        conn.close()


def set_task_permission_mode(task_id: int, mode: str) -> None:
    validate(mode)
    get_task(task_id)
    conn = sqlite3.connect(db.DB_PATH)
    try:
        conn.execute("UPDATE tasks SET permission_mode=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                     (mode, task_id))
        conn.commit()
    finally:
        conn.close()


def increase_task_budget(task_id: int, max_model_calls: int) -> None:
    task = get_task(task_id)
    if max_model_calls and max_model_calls < 3:
        raise ValueError("预算为 0 表示不限，否则至少为 3 次")
    if max_model_calls and max_model_calls <= max(task["max_model_calls"], task["model_calls_used"]):
        raise ValueError("新上限必须高于已用次数和已有有限上限，输入 0 取消限制")
    conn = sqlite3.connect(db.DB_PATH)
    try:
        result = conn.execute(
            """
            UPDATE tasks
            SET max_model_calls = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND (? = 0 OR max(max_model_calls, model_calls_used) < ?)
            """,
            (max_model_calls, task_id, max_model_calls, max_model_calls),
        )
        if not result.rowcount:
            raise ValueError("任务额度或用量已变化，请刷新后重新设置")
        conn.commit()
    finally:
        conn.close()


def set_task_external_files(task_id: int, external_files: list[dict]) -> None:
    get_task(task_id)
    conn = sqlite3.connect(db.DB_PATH)
    try:
        conn.execute(
            """
            UPDATE tasks
            SET external_files = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (json.dumps(external_files, ensure_ascii=False), task_id),
        )
        conn.commit()
    finally:
        conn.close()


def update_task_usage(task_id: int, total_calls: int) -> None:
    conn = sqlite3.connect(db.DB_PATH)
    try:
        conn.execute(
            """
            UPDATE tasks
            SET model_calls_used = ? + child_calls,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (total_calls, task_id),
        )
        conn.commit()
    finally:
        conn.close()


def finish_task_run(
    run_id: int,
    task_id: int,
    answer: str,
    calls_this_run: int,
    total_calls: int,
    decision: str,
    criteria: list[str],
    progress_summary: str,
    user_criteria: list[str] | None = None,
    *, next_objective: str | None = None,
) -> int | None:
    if decision not in ("completed", "blocked", "budget_limited", "paused", "waiting"):
        raise ValueError(f"任务尚未到达停止状态：{decision}")

    conn = sqlite3.connect(db.DB_PATH)
    try:
        user_row = conn.execute(
            "SELECT user_criteria FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if user_row is None:
            raise ValueError(f"任务不存在：{task_id}")
        if user_criteria is None:
            user_criteria = json.loads(user_row[0])
        criteria = list(dict.fromkeys([*user_criteria, *criteria]))
        conn.execute(
            """
            UPDATE runs
            SET answer = ?, status = 'completed',
                model_calls = ?, finished_at = CURRENT_TIMESTAMP
            WHERE id = ? AND task_id = ?
            """,
            (answer, calls_this_run, run_id, task_id),
        )
        conn.execute(
            """
            UPDATE tasks
            SET status = ?, user_criteria = ?, acceptance_criteria = ?,
                progress_summary = ?, model_calls_used = ? + child_calls,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                decision,
                json.dumps(user_criteria, ensure_ascii=False),
                json.dumps(criteria, ensure_ascii=False),
                progress_summary,
                total_calls,
                task_id,
            ),
        )
        next_id = None
        if next_objective:
            from app.config import DEFAULT_TASK_MODEL_CALLS
            initial_criteria = json.dumps([next_objective], ensure_ascii=False)
            next_id = conn.execute("""INSERT INTO tasks(repo_path,objective,user_criteria,acceptance_criteria,status,max_model_calls,thread_id,permission_mode,model_profile)
                SELECT repo_path,?,?,?,'active',?,thread_id,permission_mode,model_profile FROM tasks WHERE id=?""",
                (next_objective, initial_criteria, initial_criteria, DEFAULT_TASK_MODEL_CALLS, task_id)).lastrowid
            conn.execute("UPDATE runs SET next_task_id=? WHERE id=?", (next_id,run_id))
            conn.execute("INSERT INTO events(task_id,kind,detail) VALUES(?,'goal_switch',?)",
                         (task_id, f"已建立同会话的新目标 #{next_id}"))
        if decision != "budget_limited":
            conn.execute("""UPDATE messages SET status=?,updated_at=CURRENT_TIMESTAMP
                            WHERE run_id=? AND status='received'""",
                         ("processed" if decision in ("completed","paused","waiting") else "blocked", run_id))
        conn.commit()
        return next_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
