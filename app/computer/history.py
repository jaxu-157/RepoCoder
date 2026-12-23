"""Repo-scoped desktop replay and advisory skills. Never re-execute recorded input."""

import json
import secrets
from contextlib import contextmanager
from time import perf_counter

from app.persistence.local import digest, key, store


class Journal:
    def __init__(self, root, task):
        self.scope = key(root) if root else None
        self.task = task
        self.session = secrets.token_hex(8)
        self.steps = []
        self.used = None
        self.finished = False

    @contextmanager
    def db(self):
        with store() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS desktop_events(
                id INTEGER PRIMARY KEY, repo TEXT, task INTEGER, session TEXT, kind TEXT,
                detail TEXT, created INTEGER DEFAULT(unixepoch()))""")
            conn.execute("""CREATE TABLE IF NOT EXISTS desktop_skills(
                repo TEXT, name TEXT, body TEXT, successes INTEGER DEFAULT 0,
                failures INTEGER DEFAULT 0, updated INTEGER DEFAULT(unixepoch()), PRIMARY KEY(repo,name))""")
            yield conn

    def event(self, kind, **detail):
        if not self.scope:
            return
        with self.db() as db:
            db.execute(
                "INSERT INTO desktop_events(repo,task,session,kind,detail) VALUES(?,?,?,?,?)",
                (
                    self.scope,
                    self.task,
                    self.session,
                    kind,
                    json.dumps(detail, ensure_ascii=False),
                ),
            )
            db.execute(
                """DELETE FROM desktop_events WHERE repo=? AND (created<unixepoch()-604800
                OR id IN (SELECT id FROM desktop_events WHERE repo=? ORDER BY id DESC LIMIT -1 OFFSET 2000))""",
                (self.scope, self.scope),
            )

    def action(self, app, action, items, started, result, **diagnostics):
        if not self.scope:
            return
        node = next((n for n in items if action.ref and n.get("ref") == action.ref), {})
        step = {"app": app, "kind": action.kind}
        if node:
            step.update(role=node["role"], label=node["name"][:70])
        if action.expect:
            step["check"] = action.expect.kind
        if action.kind == "keys" and any(
            k.lower() in ("ctrl", "win", "alt") for k in action.keys
        ):
            step["shortcut"] = action.keys
        if action.kind == "text":
            step["argument"] = "<用户指定内容>"
        self.event(
            "act",
            step=step,
            result=result,
            **diagnostics,
            xy=[action.x, action.y],
            ms=round(1000 * (perf_counter() - started)),
        )
        if result in ("failed", "uncertain"):
            self.steps.clear()
        elif action.kind not in ("wait", "move", "relative"):
            self.steps.append(step)
            self.steps = self.steps[-40:]

    def finish(self, success):
        if not self.scope or self.finished:
            return
        self.finished = True
        with self.db() as db:
            if self.used:
                db.execute(
                    "UPDATE desktop_skills SET successes=successes+?,failures=failures+?,updated=unixepoch() WHERE repo=? AND name=?",
                    (int(success), int(not success), self.scope, self.used),
                )
            if (
                success
                and self.steps
                and any("label" in s or "shortcut" in s for s in self.steps)
            ):
                body = json.dumps(self.steps, ensure_ascii=False)
                name = "desktop-" + digest(body.encode())[:12]
                if name != self.used:
                    db.execute(
                        """INSERT INTO desktop_skills(repo,name,body,successes) VALUES(?,?,?,1)
                        ON CONFLICT(repo,name) DO UPDATE SET successes=successes+1,updated=unixepoch()""",
                        (self.scope, name, body),
                    )

    def query(self, action, name, after):
        if not self.scope:
            raise ValueError("缺少仓库")
        with self.db() as db:
            if action == "trace":
                rows = db.execute(
                    """SELECT id,session,kind,created,detail FROM desktop_events
                    WHERE repo=? AND session=? AND id>? ORDER BY id LIMIT 40""",
                    (self.scope, name or self.session, after),
                )
                return [dict(row, detail=json.loads(row["detail"])) for row in rows]
            if action == "sessions":
                return [
                    dict(r)
                    for r in db.execute(
                        """SELECT session,task,max(created) AS last_at,count(*) AS events
                    FROM desktop_events WHERE repo=? GROUP BY session ORDER BY max(id) DESC LIMIT 15""",
                        (self.scope,),
                    )
                ]
            if action == "skills":
                return [
                    dict(r)
                    for r in db.execute(
                        """SELECT name,successes,failures,updated,substr(body,1,220) AS preview
                    FROM desktop_skills WHERE repo=? ORDER BY successes-failures DESC,updated DESC LIMIT 15""",
                        (self.scope,),
                    )
                ]
            row = db.execute(
                "SELECT * FROM desktop_skills WHERE repo=? AND name=?",
                (self.scope, name),
            ).fetchone()
            if not row:
                raise ValueError("找不到桌面技能")
            self.used = name
            return json.loads(row["body"])
