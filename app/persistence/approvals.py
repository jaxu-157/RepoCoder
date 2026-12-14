import json
import sqlite3

from . import db



def save_approval(run_id: int, call: dict, decision: str) -> None:
    if decision not in {"auto_approved", "pending", "human_approved",
                        "human_denied", "denied"}:
        raise ValueError("未知审批结果")
    db.init_db()
    conn = sqlite3.connect(db.DB_PATH)
    try:
        conn.execute("""
            INSERT INTO approvals (run_id, tool_call_id, tool_name, arguments, decision)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(run_id, tool_call_id) DO UPDATE SET
                decision = excluded.decision, updated_at = CURRENT_TIMESTAMP
        """, (run_id, call["id"], call["name"],
              json.dumps(call["args"], ensure_ascii=False), decision))
        conn.commit()
    finally:
        conn.close()


def get_approvals(run_id: int) -> list[dict]:
    db.init_db()
    conn = sqlite3.connect(db.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT tool_call_id, tool_name, arguments, decision, "
                            "updated_at FROM approvals WHERE run_id = ? ORDER BY id",
                            (run_id,)).fetchall()
        result = [dict(row) for row in rows]
        for row in result:
            row["arguments"] = json.loads(row["arguments"])
        return result
    finally:
        conn.close()
