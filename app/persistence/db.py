import sqlite3
import json
from app.persistence.storage import trusted_database


DB_PATH = trusted_database("repocoder.db")


def init_db() -> None:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= 4 and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_controls'"
        ).fetchone():
            if version == 4:
                conn.execute("BEGIN IMMEDIATE")
                if "next_task_id" not in {r[1] for r in conn.execute("PRAGMA table_info(runs)")}:
                    conn.execute("ALTER TABLE runs ADD COLUMN next_task_id INTEGER REFERENCES tasks(id)")
                conn.execute("PRAGMA user_version=5")
                conn.commit()
            return
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY,
                repo_path TEXT NOT NULL,
                objective TEXT NOT NULL,
                user_criteria TEXT NOT NULL DEFAULT '[]',
                acceptance_criteria TEXT NOT NULL DEFAULT '[]',
                external_files TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL,
                progress_summary TEXT NOT NULL DEFAULT '',
                max_model_calls INTEGER NOT NULL,
                model_calls_used INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(tasks)")
        }
        if "user_criteria" not in columns:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN user_criteria TEXT NOT NULL DEFAULT '[]'"
            )
            # 旧表无法区分用户输入和后来生成的条件；保守地全部保留。
            conn.execute(
                "UPDATE tasks SET user_criteria = acceptance_criteria"
            )
        if "external_files" not in columns:
            conn.execute(
                "ALTER TABLE tasks ADD COLUMN external_files TEXT NOT NULL DEFAULT '[]'"
            )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY,
                task_id INTEGER,
                repo_path TEXT NOT NULL,
                question TEXT NOT NULL,
                external_files TEXT NOT NULL DEFAULT '[]',
                approval_request TEXT,
                start_model_calls INTEGER NOT NULL DEFAULT 0,
                answer TEXT,
                status TEXT NOT NULL,
                model_calls INTEGER,
                error TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                finished_at TEXT
            )
        """)
        run_columns = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
        if "next_task_id" not in run_columns:
            conn.execute("ALTER TABLE runs ADD COLUMN next_task_id INTEGER REFERENCES tasks(id)")
        if "external_files" not in run_columns:
            conn.execute("ALTER TABLE runs ADD COLUMN external_files TEXT NOT NULL DEFAULT '[]'")
        if "approval_request" not in run_columns:
            conn.execute("ALTER TABLE runs ADD COLUMN approval_request TEXT")
        if "start_model_calls" not in run_columns:
            conn.execute("ALTER TABLE runs ADD COLUMN start_model_calls INTEGER NOT NULL DEFAULT 0")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tool_calls (
                id INTEGER PRIMARY KEY,
                run_id INTEGER NOT NULL,
                tool_call_id TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                arguments TEXT NOT NULL,
                result TEXT,
                status TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'executed',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS approvals (
                id INTEGER PRIMARY KEY,
                run_id INTEGER NOT NULL,
                tool_call_id TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                arguments TEXT NOT NULL,
                decision TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(run_id, tool_call_id)
            )
        """)
        tool_columns = {row[1] for row in conn.execute("PRAGMA table_info(tool_calls)")}
        if "source" not in tool_columns:
            conn.execute(
                "ALTER TABLE tool_calls ADD COLUMN source TEXT NOT NULL DEFAULT 'executed'"
            )
        from .coordination import migrate
        migrate(conn)
        from .threads import migrate as migrate_threads
        migrate_threads(conn)
        conn.execute("PRAGMA user_version=5")
        conn.commit()
    finally:
        conn.close()


from .tasks import (
    create_task,
    get_task,
    increase_task_budget,
    set_task_external_files,
    update_task_usage,
    finish_task_run,
)


from .runs import (
    start_run,
    start_task_run,
    finish_run,
    fail_run,
    pause_run,
    resume_run,
    get_run,
    list_runs,
)


from .tool_calls import (
    save_tool_calls,
    backfill_checkpoint_tool_calls,
    get_tool_calls,
)


from .approvals import (
    save_approval,
    get_approvals,
)
