"""Short-lived Python LSP client. The server comes from the host venv only."""
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from urllib.parse import urlparse
from urllib.parse import unquote

from app.persistence.local import safe_path


def lookup(root, action, path, line=1, column=1):
    target = safe_path(root, path)
    if target.suffix not in (".py", ".pyi") or target.stat().st_size > 500_000:
        raise ValueError("Python LSP 支持 500 KB 以内的 .py 和 .pyi 文件")
    if line < 1 or column < 1:
        raise ValueError("行列从 1 开始")
    site = Path(sys.prefix) / "Lib" / "site-packages"
    node, server = site/"nodejs_wheel/node.exe", site/"basedpyright/langserver.index.js"
    if not node.is_file() or not server.is_file():
        return {"available":False,"hint":"当前环境没有 basedpyright，请改用 code_symbol"}
    text = target.read_text(encoding="utf-8-sig")
    uri = target.as_uri()
    results = queue.Queue()
    def receive():
        try:
            while True:
                headers = {}
                while True:
                    raw = proc.stdout.readline()
                    if not raw:
                        return
                    if not raw.strip():
                        break
                    k,v = raw.split(b":",1)
                    headers[k.lower()] = v
                size = int(headers[b"content-length"])
                if size > 12_000_000:
                    return
                results.put(json.loads(proc.stdout.read(size)))
        finally:
            results.put(None)

    def send(**payload):
        body = json.dumps({"jsonrpc":"2.0",**payload}).encode()
        proc.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode()+body)
        proc.stdin.flush()

    def wait(identifier):
        deadline = time.monotonic()+18
        while time.monotonic()<deadline:
            try:
                obj = results.get(timeout=max(.01,deadline-time.monotonic()))
            except queue.Empty:
                break
            if obj is None:
                raise RuntimeError("Python 语言服务提前退出")
            if "method" in obj and "id" in obj:
                send(id=obj["id"], result=None)
            elif identifier is not None and obj.get("id")==identifier:
                if "error" in obj:
                    raise ValueError(obj["error"]["message"])
                return obj.get("result")
            elif obj.get("method")=="textDocument/publishDiagnostics" and identifier is None:
                data = obj["params"]
                if unquote(data["uri"]).casefold()==unquote(uri).casefold():
                    return data["diagnostics"]
        raise TimeoutError("语言服务超时，可改用 code_symbol")

    env = {k:v for k,v in os.environ.items() if k.upper() in
           {"SYSTEMROOT","WINDIR","TEMP","TMP","LOCALAPPDATA","USERPROFILE"}}
    env["PATH"] = str(Path(sys.executable).parent)
    with subprocess.Popen([node,server,"--stdio"], cwd=site, env=env,
                          stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                          creationflags=subprocess.CREATE_NO_WINDOW) as proc:
        reader = threading.Thread(target=receive,daemon=True)
        reader.start()
        try:
            send(id=1,method="initialize",params={"processId":os.getpid(),
                "rootUri":root.as_uri(),"capabilities":{},
                "workspaceFolders":[{"uri":root.as_uri(),"name":root.name}]})
            wait(1)
            send(method="initialized",params={})
            send(method="workspace/didChangeConfiguration",params={"settings":{
                "python":{"pythonPath":sys.executable},"basedpyright":{"analysis":{
                    "diagnosticMode":"workspace" if action=="references" else "openFilesOnly"}}}})
            send(method="textDocument/didOpen",params={"textDocument":{
                "uri":uri,"languageId":"python","version":1,"text":text}})
            diagnostics = wait(None)
            if action=="diagnostics":
                return [{"line":d["range"]["start"]["line"]+1, "message":d["message"][:600],
                         "severity":d.get("severity")} for d in diagnostics[:50]]
            params={"textDocument":{"uri":uri},"position":{"line":line-1,"character":column-1}}
            if action=="references":
                params["context"]={"includeDeclaration":True}
            send(id=2,method="textDocument/"+action,params=params)
            found = wait(2) or []
            matches = []
            for location in found if isinstance(found,list) else [found]:
                u = urlparse(location.get("uri") or location["targetUri"])
                if u.scheme!="file" or u.netloc:
                    continue
                file = Path(unquote(u.path).lstrip("/")).resolve()
                if file.is_relative_to(root):
                    start = (location.get("range") or location["targetRange"])["start"]
                    matches.append({"path":file.relative_to(root).as_posix(),"line":start["line"]+1,
                                    "column":start["character"]+1})
            return matches[:100]
        finally:
            proc.kill()
            proc.wait()
            reader.join(2)
