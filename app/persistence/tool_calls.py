import json
import sqlite3

from . import db



def save_tool_calls(
    run_id: int, records: list[dict], source: str = "executed"
) -> None:
    if source not in {"executed", "checkpoint", "recovery"}:
        raise ValueError(f"未知工具记录来源：{source}")
    db.init_db()
    conn = sqlite3.connect(db.DB_PATH)

    try:
        for record in records:
            conn.execute(
                """
                INSERT INTO tool_calls
                    (run_id, tool_call_id, tool_name,
                     arguments, result, status, source)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    record["tool_call_id"],
                    record["tool_name"],
                    json.dumps(record["arguments"], ensure_ascii=False),
                    json.dumps(record["result"], ensure_ascii=False),
                    record["status"],
                    source,
                ),
            )

        conn.commit()
    finally:
        conn.close()


def backfill_checkpoint_tool_calls(
    task_id: int, run_id: int, records: list[dict]
) -> None:
    """Keep checkpointed results missing from the trace, without claiming rerun."""
    if not records:
        return
    db.init_db()
    conn = sqlite3.connect(db.DB_PATH)
    try:
        conn.execute("BEGIN IMMEDIATE")
        known = {
            row[0] for row in conn.execute(
                """SELECT tc.tool_call_id FROM tool_calls AS tc
                   JOIN runs AS r ON r.id = tc.run_id WHERE r.task_id = ? AND r.agent_id=(SELECT agent_id FROM runs WHERE id=?)""",
                (task_id, run_id),
            )
        }
        for record in records:
            call_id = record["tool_call_id"]
            if call_id in known:
                continue
            conn.execute(
                """INSERT INTO tool_calls
                    (run_id, tool_call_id, tool_name, arguments, result, status, source)
                   VALUES (?, ?, ?, ?, ?, ?, 'checkpoint')""",
                (
                    run_id, call_id, record["tool_name"],
                    json.dumps(record["arguments"], ensure_ascii=False),
                    json.dumps(record["result"], ensure_ascii=False),
                    record["status"],
                ),
            )
            known.add(call_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def get_tool_calls(run_id: int) -> list[dict]:
    db.init_db()
    conn = sqlite3.connect(db.DB_PATH)
    conn.row_factory = sqlite3.Row

    try:
        rows = conn.execute(
            """
            SELECT id, run_id, tool_call_id, tool_name,
                   arguments, result, status, source, created_at
            FROM tool_calls
            WHERE run_id = ?
            ORDER BY id
            """,
            (run_id,),
        ).fetchall()

        records = [dict(row) for row in rows]
        for record in records:
            record["arguments"] = json.loads(record["arguments"])
            record["result"] = json.loads(record["result"])

        return records
    finally:
        conn.close()
