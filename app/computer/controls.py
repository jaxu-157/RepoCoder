"""Session-local UIA worker. COM stays in one disposable isolated process."""
import json
import subprocess
import sys
from pathlib import Path
from queue import Empty, Queue
from threading import Thread


def _receive(pipe, replies):
    try:
        for line in pipe:
            if b"WORKER_RESULT:" in line:
                replies.put(line.partition(b"WORKER_RESULT:")[2])
    finally:
        replies.put(None)


class Worker:
    """A timeout destroys the pipe and its queue, never reuse late replies."""
    process = None
    hits = 0
    starts = 0

    def __init__(self, script=__file__):
        self.script = str(Path(script).resolve())

    def query(self, hwnd, box, timeout, ref):
        return self.request([hwnd,box,ref],timeout)

    def request(self, payload, timeout):
        if self.process is None:
            self.replies = Queue()
            self.process = subprocess.Popen(
                [sys.executable, "-I", "-u", self.script],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self.starts += 1
            self.reader = Thread(target=_receive, args=(self.process.stdout, self.replies),
                                 name="desktop-worker-result", daemon=True)
            self.reader.start()
        self.process.stdin.write((json.dumps(payload) + "\n").encode())
        self.process.stdin.flush()
        reply = self.replies.get(timeout=timeout)
        if reply is None:
            raise OSError("desktop worker exited")
        nodes, hit = json.loads(reply)
        if not isinstance(nodes, list):
            raise ValueError("desktop worker unavailable")
        self.hits += int(hit)
        return nodes

    def close(self):
        proc, self.process = self.process, None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=2)
            finally:
                self.reader.join(1)
                proc.stdout.close()
                proc.stdin.close()


def inspect(hwnd, box, timeout=4, *, worker=None, ref=None):
    client = worker or Worker()
    try:
        return client.query(hwnd, box, timeout, ref)
    except (Empty, ValueError, OSError, subprocess.SubprocessError):
        client.close()
        raise RuntimeError("UIA 不可用或读取超时，请改用 OCR 重新观察") from None
    finally:
        if worker is None:
            client.close()


def page_identity(url):
    """Match a specific document without persisting its query, path or fragment."""
    from urllib.parse import urlsplit
    from hashlib import sha256
    if not isinstance(url,str) or len(url)>8192 or not url.startswith(("https://","http://")):
        return
    parsed = urlsplit(url)
    if not parsed.hostname or parsed.username is not None:
        return
    return {"origin":f"{parsed.scheme}://{parsed.netloc}",
            "address_hash":sha256(url.rstrip("/").removesuffix("#").rstrip("/").encode()).hexdigest()}


def walk(root, box, cache=None, *, shallow=False):
    import logging
    from collections import deque
    from hashlib import blake2s

    from comtypes import COMError

    left, top, right, bottom = box
    queue = deque([(root, None, 0)])
    nodes = []
    visited = 0
    while queue and visited < 300 and len(nodes) < 100:
        item, parent, depth = queue.popleft()
        visited += 1
        try:
            if item.IsPassword:
                continue
            bounds = item.BoundingRectangle
            a, b = max(left, bounds.left), max(top, bounds.top)
            c, d = min(right, bounds.right), min(bottom, bounds.bottom)
            if not item.IsOffscreen and a < c and b < d:
                identity = str(
                    (list(item.GetRuntimeId()), item.AutomationId, item.ControlTypeName)
                )
                ref = blake2s(identity.encode(), digest_size=8).hexdigest()
                node = {
                    "ref": ref,
                    "parent": parent,
                    "role": item.ControlTypeName,
                    "name": (item.Name or "")[:140],
                    "box": [a - left, b - top, c - left, d - top],
                    "enabled": bool(item.IsEnabled),
                    "focused": bool(item.HasKeyboardFocus),
                }
                if node["role"]=="TabItemControl":
                    try:
                        node["selected"] = bool(item.GetSelectionItemPattern().IsSelected)
                    except (COMError,OSError,AttributeError,TypeError):
                        pass
                if node["role"] in ("CheckBoxControl", "ToggleButtonControl"):
                    try:
                        node["toggle"] = int(item.GetTogglePattern().ToggleState)
                    except (COMError, OSError, AttributeError, TypeError):
                        node["toggle"] = None
                if cache is not None:
                    cache[ref] = item
                nodes.append(node)
                parent = ref
            if not shallow and depth < 16:
                child = item.GetFirstChildControl()
                while child and len(queue) + visited < 300:
                    queue.append((child, parent, depth + 1))
                    child = child.GetNextSiblingControl()
        except (COMError, OSError, AttributeError, TypeError, ValueError):
            # Providers may invalidate individual elements while a window repaints.
            logging.getLogger(__name__).debug("UIA element is unavailable")
    # Only the active web document. An address being typed doesn't prove navigation.
    if not shallow and cache and nodes and any(s in nodes[0]["name"] for s in
            ("Google Chrome","Microsoft Edge","Brave","Firefox","Chromium")):
        docs = [n for n in nodes if n["role"]=="DocumentControl" and n["name"]]
        if len(docs)==1:
            doc = cache[docs[0]["ref"]]
            for getter in ("GetValuePattern","GetLegacyIAccessiblePattern"):
                try:
                    page = page_identity(getattr(doc,getter)().Value)
                    if page:
                        docs[0]["page"] = page
                        break
                except (COMError,OSError,AttributeError,TypeError,ValueError,LookupError):
                    continue
    return nodes


if __name__ == "__main__":
    import ctypes

    import uiautomation as auto

    ctypes.windll.user32.SetThreadDpiAwarenessContext(-4)
    ctypes.windll.user32.GetForegroundWindow.restype = ctypes.c_void_p
    cache = {}
    scope = None
    for line in sys.stdin.buffer:
        try:
            hwnd, box, ref = json.loads(line)
            if ctypes.windll.user32.GetForegroundWindow() != hwnd:
                raise ValueError("foreground changed")
            # Cache only COM handles. Re-read live identity, bounds, enabled and
            # toggle state. A changed or detached element forces rediscovery.
            hit = False
            if ref and scope == (hwnd, box) and ref in cache:
                nodes = walk(cache[ref], box, shallow=True)
                if len(nodes) == 1 and nodes[0]["ref"] == ref:
                    a, b, c, d = nodes[0]["box"]
                    leaf = auto.ControlFromPoint(box[0]+(a+c)//2, box[1]+(b+d)//2)
                    hit = leaf is not None and list(leaf.GetRuntimeId()) == list(cache[ref].GetRuntimeId())
            if not hit:
                cache.clear()
                scope = hwnd, box
                nodes = walk(auto.ControlFromHandle(hwnd), box, cache)
            result = [nodes, hit]
        except Exception:
            cache.clear()
            result = [None, False]
        print("WORKER_RESULT:" + json.dumps(result, ensure_ascii=True), flush=True)
