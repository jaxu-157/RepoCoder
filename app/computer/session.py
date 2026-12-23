"""Task-scoped desktop controls shared by detached workers and the workbench."""
from contextlib import contextmanager
from time import time

from app.persistence.local import store


@contextmanager
def channel():
    with store() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS desktop_control(
            task INTEGER PRIMARY KEY, session TEXT NOT NULL, status TEXT NOT NULL,
            reason TEXT NOT NULL, command TEXT DEFAULT '', updated REAL NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS desktop_feedback(
            task INTEGER PRIMARY KEY, session TEXT NOT NULL, agent INTEGER, feedback TEXT)""")
        yield db


def status(task):
    with channel() as db:
        row = db.execute("SELECT * FROM desktop_control WHERE task=?", (task,)).fetchone()
        if not row:
            return None
        data = dict(row)
        extra = db.execute("SELECT agent,feedback FROM desktop_feedback WHERE task=? AND session=?",
                           (task, data["session"])).fetchone()
        if extra:
            data.update(dict(extra))
        if data["status"] in ("running", "paused") and time()-data["updated"] > 6:
            data.update(status="offline", reason="桌面控制器失去连接")
        return data


def request(task, session, command):
    allowed = {"pause": ("running",), "resume": ("paused",), "stop": ("running", "paused")}
    with channel() as db:
        row = db.execute("SELECT * FROM desktop_control WHERE task=? AND session=?",
                         (task, session)).fetchone()
        if (not row or row["status"] not in allowed[command] or time()-row["updated"] > 6
                or (row["command"] and command != "stop")):
            raise ValueError("桌面会话状态已改变，请刷新")
        result = db.execute("""UPDATE desktop_control SET command=?
            WHERE task=? AND session=? AND status=? AND command=?""",
            (command, task, session, row["status"], row["command"]))
        if not result.rowcount:
            raise ValueError("桌面状态已变化")


class Channel:
    def __init__(self, task, session):
        self.key = task, session
        self.last = self.agent = None
        self.feedback = ""
        self.updated = 0

    def open(self):
        with channel() as db:
            db.execute("""INSERT OR REPLACE INTO desktop_control(task,session,status,reason,updated)
                          VALUES(?,?,'running','',?)""", (*self.key, time()))

    def sync(self, state, reason):
        with channel() as db:
            now = time()
            if self.last != (state, reason) or now-self.updated >= 1:
                db.execute("""UPDATE desktop_control SET status=?,reason=?,updated=?
                              WHERE task=? AND session=?""", (state, reason, now, *self.key))
                db.execute("INSERT OR REPLACE INTO desktop_feedback VALUES(?,?,?,?)",
                           (*self.key,self.agent,self.feedback))
                self.last, self.updated = (state, reason), now
            row = db.execute("SELECT command FROM desktop_control WHERE task=? AND session=?",
                             self.key).fetchone()
            if not row:
                return "stop"
            command = row[0]
            if command:
                consumed = db.execute("""UPDATE desktop_control SET command=''
                    WHERE task=? AND session=? AND command=?""", (*self.key, command))
                if not consumed.rowcount:
                    return "stop"
            return command
