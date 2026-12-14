import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from app.persistence import db


class RunRecoveryTests(unittest.TestCase):
    def test_existing_tool_records_gain_executed_source(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "repocoder.db"
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("""CREATE TABLE tool_calls (
                    id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL,
                    tool_call_id TEXT NOT NULL, tool_name TEXT NOT NULL,
                    arguments TEXT NOT NULL, result TEXT,
                    status TEXT NOT NULL, created_at TEXT NOT NULL
                )""")
                conn.execute("""INSERT INTO tool_calls
                    (run_id, tool_call_id, tool_name, arguments, result,
                     status, created_at)
                    VALUES (1, 'old-call', 'read_file', '{}', '"ok"',
                            'success', CURRENT_TIMESTAMP)""")
                conn.commit()

            with patch.object(db, "DB_PATH", path):
                db.init_db()
                self.assertEqual(db.get_tool_calls(1)[0]["source"], "executed")

    def test_interrupted_run_and_checkpoint_trace_have_clear_owners(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(db, "DB_PATH", Path(directory) / "repocoder.db"):
                task_id = db.create_task(directory, "修改代码", 10)
                old_run = db.start_task_run(task_id, directory, "开始")
                old_record = {
                    "tool_call_id": "call-old", "tool_name": "read_file",
                    "arguments": {"relative_path": "a.py"},
                    "result": "read", "status": "success",
                }
                missing_record = {
                    "tool_call_id": "call-missing", "tool_name": "git_status",
                    "arguments": {}, "result": " M a.py", "status": "success",
                }
                db.save_tool_calls(old_run, [old_record])

                new_run = db.start_task_run(task_id, directory, "恢复")
                db.backfill_checkpoint_tool_calls(
                    task_id, new_run, [old_record, missing_record]
                )
                db.backfill_checkpoint_tool_calls(
                    task_id, new_run, [old_record, missing_record]
                )
                db.save_tool_calls(new_run, [{
                    "tool_call_id": "call-skipped", "tool_name": "create_file",
                    "arguments": {"relative_path": "b.py"},
                    "result": "结果不确定", "status": "error",
                }], source="recovery")

                with closing(sqlite3.connect(db.DB_PATH)) as conn:
                    statuses = dict(conn.execute(
                        "SELECT id, status FROM runs WHERE task_id = ?", (task_id,)
                    ))
                self.assertEqual(statuses[old_run], "interrupted")
                self.assertEqual(statuses[new_run], "running")
                self.assertEqual(len(db.get_tool_calls(old_run)), 1)
                new_records = db.get_tool_calls(new_run)
                self.assertEqual(len(new_records), 2)
                self.assertEqual(
                    {r["tool_call_id"]: r["source"] for r in new_records},
                    {"call-missing": "checkpoint", "call-skipped": "recovery"},
                )


if __name__ == "__main__":
    unittest.main()
