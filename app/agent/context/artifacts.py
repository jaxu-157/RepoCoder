"""Bounded local tool output, addressed by task and opaque content reference."""
from contextvars import ContextVar
import json
import re
import zlib
from pathlib import Path

from langchain_core.messages import ToolMessage

from app.persistence.local import digest, files, key, safe_path, store

owner = ContextVar("artifact_owner", default=None)
MAX = 2_000_000


def save(ctx, call_id, text):
    if not ctx or not ctx.run_id:
        return None
    raw = text.encode("utf8", "replace")
    if len(raw) > MAX:
        raw = raw[:MAX//2] + "\n[超过 2 MB，已省略中部]\n".encode() + raw[-MAX//2:]
    with store() as conn:
        cursor = conn.execute("INSERT INTO artifacts(repo,task,run,call,body) VALUES(?,?,?,?,?)",
                              (key(ctx.root),ctx.task_id,ctx.run_id,call_id,zlib.compress(raw)))
        conn.execute("""DELETE FROM artifacts WHERE created < unixepoch()-604800 OR
                     id IN (SELECT id FROM artifacts ORDER BY id DESC LIMIT -1 OFFSET 1000)""")
        return cursor.lastrowid


def read(ctx, artifact_id, start_line=1, count=50, keyword="", offset=0):
    if start_line < 1 or not 1 <= count <= 200 or offset < 0:
        raise ValueError(
            f"行范围或偏移量无效：start_line 必须 >= 1，count 必须在 1 到 200 之间，offset 必须 >= 0（当前 start_line={start_line}, count={count}, offset={offset}）"
        )
    with store() as conn:
        row = conn.execute("""SELECT body FROM artifacts WHERE id=? AND repo=? AND task IS ?
                    AND (task IS NOT NULL OR run=?) AND created>=unixepoch()-604800""",
                    (artifact_id, key(ctx.root), ctx.task_id, ctx.run_id)).fetchone()
    if not row:
        raise ValueError("产物已过期或不属于当前任务")
    lines = zlib.decompress(row[0]).decode("utf8","replace").splitlines()
    result = []
    for index in range(start_line-1, len(lines)):
        line = lines[index]
        if keyword and keyword.casefold() not in line.casefold():
            continue
        result.append(f"{index+1}: {line[offset:]}")
        if len(result) >= count or len(result[-1]) > 10000:
            break
    return {"total_lines":len(lines), "text":"\n".join(result)[:10000]}


def command_output(result):
    out, err = result.stdout, result.stderr
    data = {"exit_code":result.returncode, "stdout":out[-12000:], "stderr":err[-12000:], "timed_out":False}
    if max(len(out),len(err)) > 12000 and owner.get():
        from app.execution.jobs import current_job
        job = current_job.get()
        ref = save(owner.get(), job.call if job else "command", out + "\n--- stderr ---\n" + err)
        if ref:
            data["artifact_id"] = ref
    return data


def version(root, rel):
    try:
        path = safe_path(root, rel)
        if path.stat().st_size <= MAX:
            return digest(path.read_bytes())
        stat = path.stat()
        return f"{stat.st_size}:{stat.st_mtime_ns}"
    except (ValueError, OSError, RuntimeError):
        return None


def source_file(rel):
    from app.agent.context.index import CODE
    path=Path(rel)
    return path.suffix.lower() in CODE | {".toml",".sql",".vue",".html",".css",".scss",".cs",".kt",".swift",".hpp",".cc",".rb",".php",".sh",".ps1"} or path.name in ("package.json","requirements.txt","go.mod","Makefile","CMakeLists.txt")


def inventory(root):
    paths = {}
    for rel,path in files(root):
        if source_file(rel):
            try:
                info = path.stat()
                paths[rel]=(info.st_mtime_ns,info.st_size,info.st_ino)
            except OSError:
                return "unstable"
        if len(paths)>5000:
            return "limited"
    return paths


def revision(paths):
    return paths if isinstance(paths,str) else digest(json.dumps(paths,sort_keys=True).encode())


def source_revision(root):
    return revision(inventory(root))


def annotate(ctx, calls, output, before=None):
    indexed = {c["id"]:c for c in calls}
    after = inventory(ctx.root) if before is not None else None
    delta=[]
    if isinstance(before,dict) and isinstance(after,dict):
        delta=sorted(p for p in before.keys() | after.keys() if before.get(p)!=after.get(p))
    stamp=revision(after) if after is not None else None
    for part in output if isinstance(output, list) else [output]:
        data = part if isinstance(part,dict) else getattr(part,"update",None)
        if not isinstance(data,dict):
            continue
        for msg in data.get("messages",[]):
            if not isinstance(msg, ToolMessage):
                continue
            if delta:
                msg.additional_kwargs["source_changes"]=delta[:80]
            if stamp:
                msg.additional_kwargs["check_revision"]=stamp
            if msg.status != "success":
                continue
            call = indexed.get(msg.tool_call_id)
            if not call:
                continue
            args = call["args"]
            if call["name"] in ("read_file","replace_text","create_file","apply_edits","read_text","edit_text","write_new"):
                paths = [edit["relative_path"] for edit in args.get("edits",[args])]
                msg.additional_kwargs["versions"] = {p:version(ctx.root,p) for p in paths}
            text = msg.content if isinstance(msg.content,str) else json.dumps(msg.content,ensure_ascii=False)
            if call["name"] in ("run_command","shell","wait_job","get_job_status","read_job_output"):
                from app.agent.workflow.selftest import nonempty,kind
                from app.agent.workflow.evidence import decoded
                result=decoded(text)
                actual="\n".join(str(result.get(k) or "") for k in ("stdout","stderr","tail")) if isinstance(result,dict) else text
                if nonempty(actual) or kind(args.get("argv"))=="smoke":
                    msg.additional_kwargs["source_revision"] = stamp or source_revision(ctx.root)
            if call["name"] in ("code_search","code_symbol","code_map"):
                try:
                    payload = json.loads(text)
                    rows = payload.get("results", payload.get("matches",[]))
                    msg.additional_kwargs["versions"] = {r["path"]:r["version"] for r in rows if r.get("version")}
                except (ValueError, AttributeError, KeyError, TypeError):
                    pass
            artifact_threshold = 24000 if call["name"] in ("read_file", "read_text") else 4000
            if len(text) > artifact_threshold and call["name"] != "read_artifact":
                ref = None
                if call["name"] in ("run_command","wait_job","get_job_status","read_job_output","shell"):
                    try:
                        result = json.loads(text)
                        ref = result.get("artifact_id")
                        text = result.get("stdout","") + "\n" + result.get("stderr","")
                    except (ValueError,AttributeError,TypeError):
                        pass
                ref = ref or save(ctx, msg.tool_call_id, text)
                if ref:
                    msg.additional_kwargs["artifact_id"] = ref
                    errors = [s[:160] for s in text.splitlines()
                              if re.search(r"error|fail|exception|traceback|异常|失败",s,re.I)]
                    msg.additional_kwargs["highlights"] = errors[-3:]
    return output


def stale(message, root, current=None, version_cache=None):
    revision = message.additional_kwargs.get("source_revision")
    if revision and revision != "limited":
        cur = current or source_revision(root)
        if cur != "limited" and (revision == "unstable" or revision != cur):
            return ["测试后源码发生变化"]
    changed = []
    for rel, value in message.additional_kwargs.get("versions", {}).items():
        if not value:
            continue
        if version_cache is not None:
            if rel not in version_cache:
                version_cache[rel] = version(root, rel)
            cur_ver = version_cache[rel]
        else:
            cur_ver = version(root, rel)
        if cur_ver != value:
            changed.append(rel)
    return changed
