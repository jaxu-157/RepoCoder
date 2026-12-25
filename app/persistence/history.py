"""Read the task and run history shared by the terminal and workbench."""

import json
import sqlite3
from contextlib import closing

from app.persistence import db


def last_execution_failure(task_id: int, *, before: int | None = None) -> dict | None:
    """Read the last project run, ignoring separate discussions and monitor queries."""
    from app.persistence.coordination import rows
    result = rows("""SELECT id AS run_id, status, substr(error,1,800) AS error FROM runs
                     WHERE task_id=? AND trigger_type IN ('user','legacy')
                     AND (? IS NULL OR id<?) ORDER BY id DESC LIMIT 1""", task_id, before, before)
    return result[0] if result and result[0]["status"] == "failed" else None


def task_index(*, repo_path: str | None = None, limit: int | None = None) -> list[dict]:
    db.init_db()
    with closing(sqlite3.connect(db.DB_PATH)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """SELECT tasks.id, tasks.thread_id, tasks.repo_path, tasks.objective, tasks.status, tasks.updated_at,
                      runs.status AS run_status
               FROM tasks LEFT JOIN runs ON runs.id = (
                   SELECT max(id) FROM runs WHERE runs.task_id = tasks.id AND runs.agent_id = (SELECT id FROM agents WHERE conversation_id=tasks.thread_id AND role='executor')
               )
               WHERE ? IS NULL OR tasks.repo_path = ?
               ORDER BY tasks.updated_at DESC, tasks.id DESC LIMIT ?""",
            (repo_path, repo_path, limit if limit is not None else -1),
        )
        return [dict(row) for row in rows]


def run_history(task_id: int | None = None, *, limit: int = 100, role: str | None = 'executor') -> list[dict]:
    db.init_db()
    with closing(sqlite3.connect(db.DB_PATH)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            """SELECT id, turn_id, next_task_id, (SELECT thread_id FROM turns WHERE id=runs.turn_id) AS thread_id, task_id, repo_path, question, answer, draft_answer, progress_updates, status, model_calls, error, permission_mode,
                      agent_id, trigger_type, (SELECT role FROM agents WHERE id=runs.agent_id) AS role,
                      created_at, finished_at, approval_request, external_files
               FROM runs WHERE task_id IS ? AND (? IS NULL OR task_id IS NULL OR
                   agent_id=(SELECT id FROM agents WHERE conversation_id=(SELECT thread_id FROM tasks WHERE id=runs.task_id) AND role=?))
               ORDER BY id DESC LIMIT ?""",
            (task_id, role, role, limit),
        )
        result = []
        for row in rows:
            item = dict(row)
            item["approval_request"] = json.loads(item["approval_request"] or "null")
            item["external_files"] = json.loads(item["external_files"])
            item["progress_updates"] = json.loads(item.get("progress_updates") or "[]")
            result.append(item)
        return result[::-1]
