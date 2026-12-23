"""Review-time desktop provenance. Keep raw records untouched for deterministic checks."""
from app.computer.context import payload
from .evidence import observe


def rejected_before_input(r):
    """Only known pre-dispatch rejections. Never ignore ambiguous or partial input."""
    if r["tool_name"]!="mcp_desktop_act" or r["status"]!="error":
        return False
    text = payload(r["result"])
    if not isinstance(text,str):
        return False
    import re
    return bool(re.match(
        r"^(?:Error calling tool 'act': )?(?:旧观察编号失效，请重新观察$|截图已过期，请重新观察$|"
        r"资源预检失败，全批未发送。|第 [0-9]+ 步预检失败，全批未发送。|[0-9]+ validation errors? for call\[act\]\r?\n)",
        text.strip()))


def is_input(r):
    if rejected_before_input(r):
        return False
    name = r["tool_name"]
    return name in {"mcp_desktop_act","mcp_desktop_react"} or (
        name=="mcp_desktop_controller" and r["arguments"].get("action") in ("start","update","resume")
    ) or (name=="mcp_desktop_window" and r["arguments"].get("action")=="close")


class DesktopStages:
    def __init__(self, records):
        self.reads = {}
        self.actions = {}
        self.pairs = {}
        self.baseline = {}
        self.latest = {}
        frames = {}
        pending = {}
        for i,r in enumerate(records):
            args = r["arguments"]
            if is_input(r):
                window = frames.get(args.get("frame"))
                self.actions[i] = window
                if window:
                    pending[window] = i
                continue
            if r["tool_name"]!="mcp_desktop_observe" or r["status"]!="success":
                continue
            data = payload(r["result"])
            if not isinstance(data,dict):
                continue
            window = data.get("hwnd")
            if data.get("frame") and isinstance(window,int):
                frames[data["frame"]] = window
            if args.get("incremental") or (args.get("mode")=="geometry" and not args.get("points")):
                continue
            if observe(r).outcome!="ok":
                continue
            self.reads[i] = window
            if window:
                self.baseline.setdefault(window,i)
                self.latest[window] = i
                if window in pending:
                    action = pending.pop(window)
                    if records[action]["status"]=="success":
                        self.pairs[action] = i

    def keep(self):
        # Reserve both ends per window, then recent complete pairs. Never cut a pair in half.
        keep = set()
        for w in sorted(self.latest,key=self.latest.get,reverse=True)[:8]:
            keep.update((self.baseline[w],self.latest[w]))
        for action,read in sorted(self.pairs.items(),reverse=True):
            if len(keep)>=36:
                break
            keep.update((action,read))
        return keep

    def supports(self,indices):
        if not self.actions:
            return True
        last = max(self.actions)
        cited = set(indices)
        for i in cited.intersection(self.actions):
            if not any(j>i and (not self.actions[i] or self.reads[j]==self.actions[i])
                       for j in cited.intersection(self.reads)):
                return False
        for j in cited.intersection(self.reads):
            window = self.reads[j]
            if j>last and (not self.actions[last] or self.actions[last]==window):
                return True
            if window and any(w==window and i<j for i,w in self.actions.items()) and all(
                    w and w!=window for i,w in self.actions.items() if i>j):
                return True
        return False
