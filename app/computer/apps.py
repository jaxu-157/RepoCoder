"""Windows AppsFolder discovery and exact-name activation. Never accept a command line."""
from contextlib import contextmanager
from time import perf_counter

ALIASES = (("计算器", "calculator", "windows calculator", "calc"),
           ("记事本", "notepad", "windows notepad"),
           ("画图", "paint", "microsoft paint"))


def labels(name):
    key = name.strip().casefold()
    return next((names for names in ALIASES if key in names), (key,))


@contextmanager
def catalog():
    import pythoncom
    from win32com.client import Dispatch

    pythoncom.CoInitialize()
    try:
        folder = Dispatch("Shell.Application").NameSpace("shell:AppsFolder")
        if folder is None:
            raise RuntimeError("无法读取 Windows 应用列表")
        yield folder.Items()
    finally:
        pythoncom.CoUninitialize()


def discover(query):
    with catalog() as items:
        keys = labels(query)
        names = sorted(item.Name for item in items if item.Name and
                       any(k in item.Name.casefold() for k in keys))
    return {"apps":names[:60], "total":len(names)}


def activate(name, guard):
    with catalog() as items:
        matches = [item for item in items if item.Name and item.Name.casefold() in labels(name)]
        if len(matches) != 1:
            raise ValueError(f"匹配 {len(matches)} 个应用，请先用 apps 确认唯一的完整名称")
        item = matches[0]
        display = item.Name
        guard()
        item.InvokeVerb()
        return display


def matches(windows, name):
    keys = labels(name)
    return [w for w in windows if any(w["title"].strip().casefold() == key or
            w["title"].strip().casefold().endswith(" - " + key) for key in keys)]


def open_app(native, desk, name, timeout, *, launch):
    if not name.strip() or len(name)>150:
        raise ValueError("需要应用名称 app")
    baseline = native.windows() if launch else []
    existing = matches(baseline,name) if launch else []
    if launch and not existing:
        name = activate(name,desk.guard_control)
    end = perf_counter()+timeout
    previous = None
    focused = False
    while True:
        desk.guard_control()
        found = matches(native.windows(),name)
        now = perf_counter()
        signature = sorted((w["id"], native.identity(w["id"]), w["active"]) for w in found)
        if signature != previous:
            previous, since = signature, now
        if found and now-since >= .19 and all(s[1][0] for s in signature):
            if existing and len(found)==1 and not found[0]["active"] and not focused:
                desk.guard_control()
                native.focus(found[0]["id"],"focus")
                focused = True
                previous = None
                continue
            if launch and not existing and len(found)==1 and found[0]["active"]:
                hwnd = found[0]["id"]
                if all(w["id"]!=hwnd for w in baseline) and len(baseline)<100:
                    desk.resources.created_windows.add((hwnd,native.identity(hwnd)))
            status = "existing" if existing else "found"
            return {"status":status if len(found)==1 else "ambiguous","windows":found,
                    "next":"核对窗口后 observe(focus_hwnd=目标编号,mode='uia')，标题匹配不证明应用身份"}
        if now >= end:
            return {"status":"timeout","windows":found,"next":"未取得稳定窗口，请 wait 核实，不要重复启动"}
        desk.stop.wait(min(.1,end-now))


def close_window(native, desk, hwnd, frame, timeout):
    if not frame or not desk.frame or hwnd != desk.frame[1] or hwnd != native.foreground():
        raise ValueError("仅可关闭刚观察的前台窗口，需传 hwnd 和最新 frame")
    if (hwnd,native.identity(hwnd)) not in desk.resources.created_windows:
        raise ValueError("保留执行前已有或归属不确定的窗口。无需关闭，切换到目标窗口即可。")
    if "repocoder 工作台" in str(native.title(hwnd)).casefold():
        raise ValueError("禁止关闭工作台")
    with desk.access():
        desk.begin(frame)
        desk.discard()
        identity = desk.identity
        desk.check()
        from .resources import tabs
        from . import controls
        current = controls.inspect(hwnd,desk.rect,worker=desk.uia)
        if len(tabs(current))>1 or any("已修改" in n.get("name","") or "unsaved" in n.get("name","").casefold()
                                       for n in current):
            raise ValueError("窗口可能有其他文档或未保存内容，保留窗口")
        desk.check()
        native.request_close(hwnd,identity)
        desk.pending_readback = True
        end = perf_counter()+timeout
        while True:
            desk.guard_control()
            if native.identity(hwnd) != identity:
                desk.resources.created_windows.discard((hwnd,identity))
                desk.pending_readback = False
                return {"status":"closed","hwnd":hwnd}
            if native.foreground() != hwnd or perf_counter() >= end:
                return {"status":"needs_observation","next":"窗口仍在或弹出确认框，请重新观察。不得擅自丢弃未保存内容。"}
            desk.stop.wait(.08)
