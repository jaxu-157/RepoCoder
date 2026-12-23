"""User-owned facts. Only explicit UI/CLI edits can make a suggestion active."""
import re
import time
from app.persistence.local import key, store
from app.agent.context.retrieval import terms

SECRET = re.compile(r"(?:口令|密码|密钥|password|secret|token|api[ _-]?key|authorization)\s*[:=是为]"
                    r"|(?:sk-|ghp_|AKIA)[A-Za-z0-9_-]{10,}|-----BEGIN .*PRIVATE KEY|bearer\s+\S+",re.I)


def _enabled(conn, scope):
    row = conn.execute("SELECT enabled FROM preferences WHERE scope=?",(scope,)).fetchone()
    return row is None or bool(row[0])


def listing(root):
    repo = key(root)
    with store() as conn:
        items = [dict(r) for r in conn.execute("""SELECT * FROM memory WHERE scope IN ('global',?)
            ORDER BY updated DESC,id DESC""",(repo,))]
        for row in items:
            row["scope"] = "global" if row["scope"]=="global" else "project"
            if row["expires"] and row["expires"]<=time.time():
                row["state"]="expired"
        return {"items":items, "project":_enabled(conn,repo),"global":_enabled(conn,"global")}


def change(root, action, scope="project", body="", identifier=None, days=0, *, source="user"):
    if scope not in {"global","project"}:
        raise ValueError("无效记忆范围")
    scope_key = key(root) if scope=="project" else "global"
    body = body.strip()
    if action in ("add","edit","suggest"):
        if not 1<=len(body)<=600 or SECRET.search(body):
            raise ValueError("请提供 1–600 个字符的非敏感记忆")
    if not 0<=days<=3650:
        raise ValueError("有效期应为 0–3650 天，0 表示长期")
    expiry = int(time.time())+days*86400 if days else None
    with store() as conn:
        if action in ("enable","disable"):
            conn.execute("INSERT OR REPLACE INTO preferences VALUES(?,?)",(scope_key,int(action=="enable")))
        elif action in ("add","suggest"):
            if action=="suggest" and not _enabled(conn,scope_key):
                return
            state = "candidate" if action=="suggest" else "active"
            conn.execute("""INSERT INTO memory(scope,body,source,state,expires) VALUES(?,?,?,?,?)
                ON CONFLICT(scope,body) DO NOTHING""",(scope_key,body,source,state,expiry))
            if action=="add":
                conn.execute("""UPDATE memory SET state='active',updated=unixepoch(),expires=?,source='user'
                          WHERE scope=? AND body=?""",(expiry,scope_key,body))
        else:
            row = conn.execute("SELECT * FROM memory WHERE id=? AND scope=?",(identifier,scope_key)).fetchone()
            if row is None:
                raise ValueError("当前范围内没有该记忆")
            if action=="delete":
                conn.execute("DELETE FROM memory WHERE id=?",(identifier,))
            elif action=="edit":
                if conn.execute("SELECT 1 FROM memory WHERE scope=? AND body=? AND id<>?",
                                (scope_key,body,identifier)).fetchone():
                    raise ValueError("同范围内已有相同记忆")
                conn.execute("""UPDATE memory SET body=?,state='active',source='user',updated=unixepoch(),
                                expires=? WHERE id=?""",(body,expiry,identifier))
            elif action in ("accept","pause"):
                conn.execute("UPDATE memory SET state=?,updated=unixepoch() WHERE id=?",
                             ("active" if action=="accept" else "paused",identifier))
            else:
                raise ValueError("不支持的记忆操作")


def recall(root, query):
    data = listing(root)
    query_terms = terms(query,True)
    candidates = []
    seen = set()
    for item in sorted(data["items"],key=lambda i:i["scope"]!="project"):
        if item["state"]!="active" or not data[item["scope"]]:
            continue
        match = re.match(r"^([^=：:\n]{1,30})[=：:]", item["body"])
        if match:
            label = match[1].strip().casefold()
            if label in seen:
                continue
            seen.add(label)
        score = len(terms(item["body"],True) & query_terms)
        if not score and item["source"]!="user":
            continue
        candidates.append((score,item["scope"]=="project",item["updated"],item["id"],item))
    result = []
    for *_,item in sorted(candidates,reverse=True):
        result.append({k:item[k] for k in ("id","scope","body","source")})
        if len(result)==6:
            break
    return result


def learn(root, run_id, records):
    """Generate a reviewable candidate from successful, narrowly parsed test invocations."""
    from app.agent.workflow.evidence import observe
    from app.agent.workflow.selftest import nonempty
    for r in reversed(records):
        if r["tool_name"]!="run_command" or r.get("source","executed")!="executed":
            continue
        args = r["arguments"].get("argv")
        if not isinstance(args,list) or not all(isinstance(a,str) for a in args):
            continue
        command = " ".join(args)
        if not re.fullmatch(r"(?:python(?:\.exe)? -m )?(pytest|unittest)(?: [\w./:-]+){0,5}", command):
            continue
        obs = observe(r)
        if obs.outcome=="completed" and nonempty(obs.text) and len(command)<180 and not SECRET.search(command):
            change(root,"suggest",body=f"本仓库曾通过的测试命令：{command}",days=60,source=f"run #{run_id}")
            break
