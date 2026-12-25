"""Incremental per-repository syntax, document and call-site index."""
import ast
import json
import re
from pathlib import Path

from app.persistence.local import digest, files, key, store

CODE = {".py",".pyi",".js",".jsx",".mjs",".cjs",".ts",".tsx",".go",".rs",".cpp",".c",".h",".java"}
DOCS = {".md",".rst",".txt",".toml",".yaml",".yml",".sql"}
PARSER = "syntax-v2"


def python_symbols(text):
    tree = ast.parse(text)
    items = []
    def visit(node, scope=""):
        if isinstance(node, (ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
            scope = (scope + "." if scope else "") + node.name
            start = min([node.lineno]+[d.lineno for d in node.decorator_list])
            items.append((start,node.end_lineno,scope,"class" if isinstance(node,ast.ClassDef) else "function"))
        elif isinstance(node,(ast.Import,ast.ImportFrom)):
            items.append((node.lineno,node.end_lineno,ast.unparse(node)[:180],"import"))
        for child in ast.iter_child_nodes(node):
            visit(child,scope)
    visit(tree)
    return items


def js_symbols(text):
    from tree_sitter import Parser, Language
    import tree_sitter_javascript
    parser = Parser(Language(tree_sitter_javascript.language()))
    stack = [(parser.parse(text.encode()).root_node,"")]
    items = []
    while stack:
        node, scope = stack.pop()
        kind = node.type
        if kind == "variable_declarator":
            value = node.child_by_field_name("value")
            if value and value.type in ("arrow_function","function_expression"):
                kind = "function_declaration"
        if kind in {"function_declaration","generator_function_declaration","method_definition",
                    "class_declaration","import_statement"}:
            name = node if kind == "import_statement" else node.child_by_field_name("name")
            if name:
                title = name.text.decode()[:180]
                scope = (scope + "." if scope else "") + title
                items.append((node.start_point.row+1,node.end_point.row+1,scope,kind.split("_")[0]))
        stack.extend((c,scope) for c in reversed(node.named_children))
    return items


def parse(rel, text):
    suffix = Path(rel).suffix.lower()
    lines = text.splitlines()
    try:
        if suffix in (".py",".pyi"):
            items = python_symbols(text)
        elif suffix in (".js",".jsx",".mjs",".cjs"):
            items = js_symbols(text)
        else:
            headings = [(i,s.strip("# ")[:140]) for i,s in enumerate(lines,1) if s.startswith("#")]
            items = [(start, headings[j+1][0]-1 if j+1 < len(headings) else len(lines), title,"section")
                     for j,(start,title) in enumerate(headings)]
    except (SyntaxError, ValueError, RecursionError, ImportError):
        items = []
    # Partition at declaration boundaries, keeping each line exactly once.
    events = {}
    for start,end,symbol,kind in items:
        events.setdefault(start,[]).append((end,symbol,kind))
        events.setdefault(end+1,[])
    events.setdefault(1,[])
    events.setdefault(len(lines)+1,[])
    active, chunks = [], []
    points = sorted(events)
    for start, stop in zip(points,points[1:]):
        active = [s for s in active if s[0] >= start]
        active.extend(events[start])
        end,symbol,kind = active[-1] if active else (stop-1,"","text")
        for line in range(start,stop,120):
            last = min(stop-1,line+119)
            body = "\n".join(lines[line-1:last])[:10000]
            if body.strip():
                chunks.append(dict(start=line,end=last,symbol=symbol,kind=kind,text=body,
                                   declaration=bool(events.get(line)),symbol_end=end))
    return chunks


def index(root):
    root = root.resolve()
    repo = key(root)
    with store() as conn:
        cache = {r["path"]:r for r in conn.execute(
            "SELECT * FROM documents WHERE repo=?", (repo,))}
    seen, updates, chunks = set(), [], []
    size = 0
    limited = False
    for rel, path in files(root):
        if path.suffix.lower() not in CODE | DOCS:
            continue
        if len(seen)>=3000 or size >= 24_000_000 or len(chunks)>=16000:
            limited = True
            break
        try:
            stat = path.stat()
            if stat.st_size > 500_000:
                limited = True
                continue
            size += stat.st_size
            stamp = f"{PARSER}:{stat.st_mtime_ns}:{stat.st_ctime_ns}:{stat.st_size}:{stat.st_ino}"
            old = cache.get(rel)
            if stat.st_size >= 100_000 and old and old["stamp"] == stamp:
                revision, pieces = old["revision"], json.loads(old["chunks"])
            else:
                raw = path.read_bytes()
                if b"\0" in raw:
                    continue
                revision = digest(raw)
                if old and old["revision"] == revision and old["stamp"].startswith(PARSER+":"):
                    revision, pieces = old["revision"], json.loads(old["chunks"])
                else:
                    pieces = parse(rel, raw.decode("utf-8-sig"))
                    updates.append((repo, rel, stamp, revision, json.dumps(pieces, ensure_ascii=False)))
        except (OSError,UnicodeError):
            continue
        seen.add(rel)
        chunks.extend(dict(p,path=rel,version=revision) for p in pieces)
    removed = cache.keys()-seen
    if updates or removed:
        with store() as conn:
            conn.executemany("DELETE FROM documents WHERE repo=? AND path=?",[(repo,r) for r in removed])
            conn.executemany("INSERT OR REPLACE INTO documents VALUES(?,?,?,?,?)",updates)
            conn.execute("DELETE FROM vectors WHERE repo=? AND model='lsa-1'",(repo,))
            active = {digest((c["path"]+"\n"+c["symbol"]+"\n"+c["text"]).encode()) for c in chunks}
            previous = conn.execute("SELECT DISTINCT hash FROM vectors WHERE repo=? AND model!='lsa-1'",(repo,))
            conn.executemany("DELETE FROM vectors WHERE repo=? AND hash=?",
                             [(repo,row[0]) for row in previous if row[0] not in active])
    return chunks, limited


def navigate(root, action, symbol="", path="", offset=0, limit=30):
    chunks,limited = index(root)
    found = []
    leaf = symbol.split(".")[-1]
    if not symbol and action != "map":
        raise ValueError("请提供符号名称")
    pattern = re.compile(r"(?<!\w)"+re.escape(leaf)+(r"\s*\(" if action=="callers" else r"(?!\w)"))
    for chunk in chunks:
        if path and not chunk["path"].startswith(path.replace("\\","/")):
            continue
        info = {k:chunk[k] for k in ("path","symbol","start","end","kind","version")}
        if action in ("references","callers"):
            if Path(chunk["path"]).suffix.lower() not in CODE:
                continue
            for i,line in enumerate(chunk["text"].splitlines(),chunk["start"]):
                if pattern.search(line) and not re.search(r"\b(?:def|function|class)\s+"+re.escape(leaf)+r"\b",line):
                    found.append({**info,"line":i,"snippet":line[:240]})
        elif not symbol or chunk["symbol"] == symbol or chunk["symbol"].endswith("."+symbol):
            if action=="source":
                numbered = "\n".join(
                    f"{ln} | {text_line}"
                    for ln, text_line in enumerate(chunk["text"].splitlines(), chunk["start"])
                )
                if (found and found[-1]["path"] == chunk["path"]
                        and found[-1]["symbol"] == chunk["symbol"]
                        and chunk["start"] == found[-1]["end"] + 1
                        and (chunk["end"] - found[-1]["start"] + 1) <= 400
                        and len(found[-1]["text"]) + len(numbered) + 1 <= 16000):
                    found[-1]["end"] = chunk["end"]
                    found[-1]["text"] += "\n" + numbered
                else:
                    found.append({**info, "text": numbered, "version": chunk["version"]})
            elif chunk["declaration"] or (not chunk["symbol"] and chunk["start"]==1 and action=="map"):
                found.append({**info,"end":chunk["symbol_end"]})
    count = max(1,min(limit,60))
    return {"matches":found[max(offset,0):max(offset,0)+count], "total":len(found),"limited":limited,
            "resolution":"静态候选，可能有同名引用；Python 可用 code_lsp 核实" if action in
            ("references","callers") else "syntax"}
