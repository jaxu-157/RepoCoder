import sqlite3
import json
from app.persistence.storage import trusted_database


DB_PATH = trusted_database("repocoder.db")


def _model_settings(conn):
    for table, fields in {
        "agents": {"profile": "TEXT NOT NULL DEFAULT 'general'"},
        "tasks": {"model_profile": "TEXT NOT NULL DEFAULT ''"},
        "runs": {"model_profile": "TEXT NOT NULL DEFAULT ''"},
        "model_calls": {"provider":"TEXT", "mode":"TEXT", "reasoning_tokens":"INTEGER",
                        "cost_cny":"REAL", "served_model":"TEXT"},
    }.items():
        columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, definition in fields.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS run_model_profile AFTER INSERT ON runs
        WHEN NEW.task_id IS NOT NULL AND NEW.model_profile=''
        BEGIN UPDATE runs SET model_profile=coalesce((SELECT model_profile FROM tasks
            WHERE id=NEW.task_id),'') WHERE id=NEW.id; END""")
    conn.execute("PRAGMA user_version=8")


def _progress_updates(conn):
    columns = {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
    if "progress_updates" not in columns:
        conn.execute("ALTER TABLE runs ADD COLUMN progress_updates TEXT NOT NULL DEFAULT '[]'")
    conn.execute("PRAGMA user_version=9")


def init_db() -> None:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= 4 and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_controls'"
        ).fetchone():
            if version < 6:
                conn.execute("BEGIN IMMEDIATE")
                if "next_task_id" not in {r[1] for r in conn.execute("PRAGMA table_info(runs)")}:
                    conn.execute("ALTER TABLE runs ADD COLUMN next_task_id INTEGER REFERENCES tasks(id)")
                if "permission_mode" not in {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}:
                    conn.execute("ALTER TABLE tasks ADD COLUMN permission_mode TEXT NOT NULL DEFAULT 'ask'")
                if "permission_mode" not in {r[1] for r in conn.execute("PRAGMA table_info(runs)")}:
                    conn.execute("ALTER TABLE runs ADD COLUMN permission_mode TEXT NOT NULL DEFAULT 'ask'")
                conn.execute("PRAGMA user_version=6")
                conn.commit()
            if version < 8:
                conn.execute("BEGIN IMMEDIATE")
                _model_settings(conn)
                conn.commit()
            if version < 9:
                conn.execute("BEGIN IMMEDIATE")
                _progress_updates(conn)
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
                permission_mode TEXT NOT NULL DEFAULT 'ask',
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
        if "permission_mode" not in columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN permission_mode TEXT NOT NULL DEFAULT 'ask'")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY,
                task_id INTEGER,
                repo_path TEXT NOT NULL,
                question TEXT NOT NULL,
                external_files TEXT NOT NULL DEFAULT '[]',
                permission_mode TEXT NOT NULL DEFAULT 'ask',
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
        if "permission_mode" not in run_columns:
            conn.execute("ALTER TABLE runs ADD COLUMN permission_mode TEXT NOT NULL DEFAULT 'ask'")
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
        _model_settings(conn)
        _progress_updates(conn)
        conn.commit()
    finally:
        conn.close()


from .tasks import (
    create_task,
    get_task,
    set_task_permission_mode,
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
    append_run_update,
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
