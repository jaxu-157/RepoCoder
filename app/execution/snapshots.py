"""Run-local workspace journal. Only explicit operator actions can restore files."""
from contextlib import contextmanager
from contextvars import ContextVar
from difflib import unified_diff
import logging
import zlib

from app.persistence.local import allowed, digest, files, key, safe_path, store
from app.security.sandbox.resources import resource

LIMIT = 2 * 1024 * 1024
TOTAL = 40 * 1024 * 1024
active = ContextVar("snapshot", default=None)


def _scan(root):
    result, size, excluded = {}, 0, set()
    for rel, path in files(root):
        if len(result) + len(excluded) >= 5000:
            return result, False, excluded
        try:
            if path.stat().st_size > LIMIT:
                excluded.add(rel)
                continue
            data = path.read_bytes()
        except OSError:
            excluded.add(rel)
            continue
        size += len(data)
        if size > TOTAL:
            return result, False, excluded
        result[rel] = data
    return result, True, excluded


def _put(conn, raw):
    if raw is None:
        return None
    h = digest(raw)
    if not conn.execute("SELECT 1 FROM blobs WHERE hash=?", (h,)).fetchone():
        conn.execute("INSERT OR IGNORE INTO blobs VALUES(?,?)", (h, zlib.compress(raw)))
    return h


def _get(conn, h):
    if h is None:
        return None
    data = zlib.decompress(conn.execute("SELECT data FROM blobs WHERE hash=?", (h,)).fetchone()[0])
    if digest(data) != h:
        raise ValueError("快照校验失败")
    return data


def record(root, path, old, new, origin="editor"):
    info = active.get()
    if not info or root != info[0] or old == new:
        return
    from app.agent.usage import current_run
    rel = path.relative_to(root).as_posix()
    if not allowed(rel) or max(len(old or b""), len(new or b"")) > LIMIT:
        return
    with store() as conn:
        return conn.execute("""INSERT INTO changes(repo,run,actor,path,old,new,origin)
                      VALUES(?,?,?,?,?,?,?)""", (key(root), info[1], current_run.get(),
                      rel, _put(conn, old), _put(conn, new), origin)).lastrowid


@contextmanager
def writing(root, path, old, new):
    row = record(root, path, old, new, "pending")
    yield
    if row:
        with store() as conn:
            conn.execute("UPDATE changes SET origin='editor' WHERE id=?", (row,))


def arm():
    info = active.get()
    if info and not info[2]:
        info[2].append(_scan(info[0]))


@contextmanager
def capture(root, run, *, lazy=False):
    root = root.resolve()
    scans = []
    token = active.set((root, run, scans))
    try:
        if not lazy:
            arm()
        yield
    finally:
        try:
            if scans:
                _finish(root, run, scans[0])
        except Exception:
            logging.exception("未能完整记录工作区变化")
        finally:
            active.reset(token)


def _finish(root, run, initial):
    before, complete, skipped = initial
    after, done, omitted = _scan(root)
    with store() as conn:
        rows = conn.execute("SELECT * FROM changes WHERE repo=? AND run=? ORDER BY id",
                            (key(root),run)).fetchall()
        note = "忽略规则、密钥、链接、外部目录和超过 2 MiB 的文件除外"
        if not complete or not done:
            note += "；扫描达到上限，仅保留编辑工具记录"
        if skipped or omitted:
            note += f"；共跳过 {len(skipped | omitted)} 项"
        conn.execute("INSERT OR REPLACE INTO coverage VALUES(?,?,?)", (key(root),run,note))
    if complete and done:
        # Only compare closed-world paths. Ignored or oversized files
        # must never be mistaken for deletions or creations.
        latest = {r["path"]: r for r in rows}
        for rel in before.keys() | after.keys():
            path = root / rel
            if rel in skipped or rel in omitted or (rel not in after and path.exists()):
                continue
            old, new = before.get(rel), after.get(rel)
            if rel in latest:
                if latest[rel]["new"] == (digest(new) if new is not None else None):
                    continue
                with store() as conn:
                    old = _get(conn, latest[rel]["new"])
            if old != new:
                record(root, path, old, new, "candidate")


def _group(conn, repo, run):
    grouped = {}
    for row in conn.execute("SELECT * FROM changes WHERE repo=? AND run=? AND undone=0 ORDER BY id",
                            (repo, run)):
        rel = row["path"]
        item = grouped.setdefault(rel, dict(path=rel, old=row["old"], new=row["old"],
                                             candidate=False, actors=[], conflict=False))
        item["conflict"] |= item["new"] != row["old"]
        item["candidate"] |= row["origin"] != "editor"
        item["new"] = row["new"]
        if row["actor"] not in item["actors"]:
            item["actors"].append(row["actor"])
    return {p:r for p,r in grouped.items() if r["old"] != r["new"]}


def _current(root, rel):
    path = safe_path(root, rel)
    if not path.exists():
        return None
    if path.stat().st_size > LIMIT:
        raise ValueError("文件已超过快照上限")
    return digest(path.read_bytes())


def preview(root, run, path=None):
    repo = key(root)
    with store() as conn:
        items = _group(conn, repo, run)
        if path is not None:
            if path not in items:
                raise ValueError("快照不存在或已撤销")
            item = items[path]
            try:
                a, b = [(_get(conn, item[k]) or b"").decode("utf-8") for k in ("old","new")]
                patch = "\n".join(unified_diff(a.splitlines(), b.splitlines(),
                                              fromfile="a/"+path, tofile="b/"+path,lineterm=""))
                if not patch:
                    patch = "仅文件存在性、编码或换行符发生变化"
            except UnicodeError:
                patch = "二进制文件，无法预览"
            return {"patch":patch[:100000]}
        for rel,item in items.items():
            try:
                item["conflict"] |= _current(root,rel) != item["new"]
            except (OSError, ValueError):
                item["conflict"] = True
        note = conn.execute("SELECT detail FROM coverage WHERE repo=? AND run=?", (repo, run)).fetchone()
        return {"files":list(items.values()), "coverage":note[0] if note else ""}


def restore(root, run, path=None, *, allow_candidate=False):
    from app.tools.builtin.edit import _open_for_update
    repo = key(root)
    with resource("write", root, wait=0), store() as conn:
        conn.execute("BEGIN IMMEDIATE")
        items = _group(conn, repo, run)
        chosen = [path] if path is not None else list(items)
        if not chosen or any(p not in items for p in chosen):
            raise ValueError("没有可撤销的记录")
        for rel in chosen:
            row = items[rel]
            if row["candidate"] and not (path and allow_candidate):
                raise ValueError("包含来源不确定的变化，请核对差异后逐文件确认")
            if row["conflict"] or _current(root, rel) != row["new"]:
                raise ValueError(f"文件存在冲突，未覆盖：{rel}")
        restored = []
        for rel in chosen:
            row = items[rel]
            target = safe_path(root, rel)
            old = _get(conn, row["old"])
            if row["new"] is None:
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as f:
                    f.write(old)
            elif old is None:
                if _current(root,rel) != row["new"]:
                    raise ValueError(f"文件已改变：{rel}")
                target.unlink()
            else:
                with _open_for_update(target) as f:
                    if digest(f.read()) != row["new"]:
                        raise ValueError(f"文件已改变：{rel}")
                    f.seek(0)
                    f.write(old)
                    f.truncate()
            conn.execute("UPDATE changes SET undone=1 WHERE repo=? AND run=? AND path=?", (repo,run,rel))
            conn.execute("INSERT INTO undos(repo,run,path,restored) VALUES(?,?,?,?)",
                         (repo,run,rel,row["old"]))
            conn.execute("DELETE FROM documents WHERE repo=? AND path=?", (repo,rel))
            conn.execute("DELETE FROM vectors WHERE repo=?", (repo,))
            conn.commit()
            restored.append(rel)
        return restored
