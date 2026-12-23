"""Session-local environment & identity state for windows, tabs, and transient overlays."""
from dataclasses import dataclass, field
import re
from time import monotonic

NEW = re.compile(r"^(打开新的标签页|添加新选项卡|新建标签页|新标签页|添加新标签页|新建选项卡|新建标签|new tab|add tab|open a new tab)(?:$|[\s(（])", re.I)
CLOSE = re.compile(r"^(关闭(?:窗口|标签页|选项卡)?|close(?: tab| window)?)(?:$|[\s(（])", re.I)
FIND_EDIT = {"查找", "在网页中查找", "查找内容", "替换", "替换为", "find", "find in page", "find what", "replace", "replace with"}
FIND_CLOSE = {"关闭查找栏", "关闭查找", "关闭", "close find bar", "close find", "close"}


@dataclass
class WindowState:
    tabs: dict[str, dict] = field(default_factory=dict)
    active_tab: str | None = None
    last_title: str = ""
    overlay: str = "none"  # none | find_bar | popup_menu | dialog
    overlay_base_tab: str | None = None
    last_verified_at: float = 0.0


def tabs(nodes):
    return {n["ref"]: n for n in nodes if n.get("role") in ("TabItemControl","TabItem")}


def selected(items):
    active = [r for r,n in items.items() if n.get("selected")]
    return active[0] if len(active)==1 else None


def opening(a, nodes):
    if a.kind == "keys":
        return set(a.keys)=={"ctrl","t"} or (set(a.keys)=={"ctrl","n"} and bool(tabs(nodes)))
    if a.kind != "click":
        return False
    name = next((n["name"] for n in nodes if n.get("ref")==a.ref), a.name or "")
    return bool(NEW.match(name))


def find_bar(nodes):
    """Browser or editor find widget can temporarily replace the visible UIA tree."""
    return (not tabs(nodes) and
            any(n.get("focused") and n["role"]=="EditControl" and
                n["name"].casefold() in FIND_EDIT for n in nodes)
            and any(n["role"]=="ButtonControl" and n["name"].casefold() in FIND_CLOSE for n in nodes))


def overlay_kind(nodes, menus=None):
    """Classify transient overlays (find bar, popup menus, small dialogs) that hide TabItems."""
    if find_bar(nodes):
        return "find_bar"
    if menus or any(n.get("focused") and n.get("role") in ("MenuControl", "MenuItemControl", "Menu", "MenuItem") for n in nodes):
        return "popup_menu"
    if not tabs(nodes) and nodes and any(
        n.get("role") in ("WindowControl", "PaneControl", "DialogControl")
        and any(c.get("focused") for c in nodes)
        for n in nodes
    ) and len(nodes) <= 25:
        if any(n.get("focused") and n.get("role") in ("EditControl", "ButtonControl", "ComboBoxControl") for n in nodes):
            return "dialog"
    return "none"


def find_input(a):
    return ((a.kind=="text" and not any(s in a.text for s in ("\r","\n"))) or
            (a.kind=="keys" and tuple(sorted(a.keys)) in
             (("esc",),("escape",),("enter",),("a","ctrl"),("backspace",),("f3",),("tab",))))


def safe_overlay_input(kind, a):
    if kind == "find_bar":
        return find_input(a)
    if kind == "popup_menu":
        if a.kind in ("click", "move", "wait"):
            return True
        return a.kind == "keys" and tuple(sorted(a.keys)) in (
            ("esc",), ("escape",), ("enter",), ("up",), ("down",), ("left",), ("right",), ("tab",)
        )
    if kind == "dialog":
        if a.kind in ("click", "move", "wait"):
            return True
        return find_input(a)
    return False


class Resources:
    def __init__(self):
        self.pending = {}
        self.owned = {}
        self.known = set()
        self.created_windows = set()
        self.states: dict[tuple, WindowState] = {}

    def state_for(self, key) -> WindowState:
        st = self.states.get(key)
        if st is None:
            st = WindowState()
            self.states[key] = st
        return st

    def observe(self, key, nodes, title="", menus=None):
        current = tabs(nodes)
        st = self.state_for(key)
        if title:
            st.last_title = title
        if not current:
            ov = overlay_kind(nodes, menus)
            if key in self.known:
                if ov != "none":
                    if st.overlay == "none":
                        st.overlay_base_tab = st.active_tab
                    st.overlay = ov
                    return {
                        "tabs": len(st.tabs),
                        "selected": "created" if st.overlay_base_tab in self.owned.get(key, set()) else "existing" if st.overlay_base_tab else "unknown",
                        "overlay": ov,
                        "navigation": "当前焦点位于临时浮层，已继承底层标签归属；完成后按 Esc 或关闭浮层。",
                    }
                # Non-UIA observation (e.g. OCR): preserve last verified tab state instead of forgetting it.
                if st.tabs:
                    return {
                        "tabs": len(st.tabs),
                        "selected": "created" if st.active_tab in self.owned.get(key, set()) else "existing" if st.active_tab else "unknown",
                        "state": "cached_from_last_uia",
                    }
            return {}
        self.known.add(key)
        active = selected(current)
        owned = self.owned.setdefault(key,set())
        owned.intersection_update(current)
        prior = self.pending.pop(key,None)
        if prior and active and current.keys()-prior=={active}:
            # A scrolling tab strip can evict one old tab as the new blank tab appears.
            # The pending operation must already be a verified new-tab action.
            blank = re.match(r"^(无标题|未命名|Untitled)(?:$|[ .。])",current[active]["name"],re.I)
            shifted = (len(prior)>=3 and len(current)==len(prior)
                       and next(reversed(current))==active and blank
                       and not re.search(r"已修改|unsaved|modified without saving",current[active]["name"],re.I))
            if prior.issubset(current) or shifted:
                owned.add(active)
        st.tabs = dict(current)
        st.active_tab = active
        st.overlay = "none"
        st.overlay_base_tab = None
        st.last_verified_at = monotonic()
        return {"tabs":len(current), "selected":"created" if active in owned else "existing" if active else "unknown",
                "navigation":"新建标签后须确认选中新增页。已有页面禁止覆盖和关闭。"}

    def classify(self, key, nodes, title="", menus=None):
        """Distinguish confirmed ownership, transient overlay inheritance, stale non-UIA view, and foreign tabs."""
        items = tabs(nodes)
        owned_set = self.owned.get(key, set())
        if items:
            active = selected(items)
            if active in owned_set:
                return "confirmed_owned", active, "none"
            return ("foreign" if active else "unknown"), active, "none"
        if key not in self.known:
            return "unknown", None, "none"
        st = self.state_for(key)
        ov = overlay_kind(nodes, menus)
        if ov != "none":
            base = st.overlay_base_tab or st.active_tab
            return "transient_overlay", base, ov
        return "stale_unobserved", st.active_tab, "none"

    def preflight(self,key,nodes,actions,title,menus=None):
        items = tabs(nodes)
        active = selected(items)
        st = self.states.get(key)
        ov = overlay_kind(nodes, menus) if not items and key in self.known else "none"
        effective_tab = active if items else ((st.overlay_base_tab or st.active_tab) if st and ov != "none" else None)
        owned = effective_tab in self.owned.get(key,set())
        browser = bool(re.search(r"Google Chrome|Microsoft Edge|Firefox|Brave|Chromium",title,re.I))
        explorer = bool(re.search(r"文件资源管理器|File Explorer|另存为|Save As|打开|Open",title,re.I))
        protected = "repocoder 工作台" in title.casefold()
        opening_tab = False
        for i,a in enumerate(actions):
            keys = set(a.keys)
            label = next((n["name"] for n in nodes if n.get("ref")==a.ref),a.name or "")
            if opening(a,nodes) and not (browser and set(a.keys)=={"ctrl","n"}):
                if i or opening_tab or not items:
                    raise ValueError("请在完整 UIA 观察后单独从新建标签开始，全批未发送")
                opening_tab = True
                continue
            if a.kind in ("wait","move","scroll"):
                continue
            if protected and not opening_tab:
                raise ValueError("保护工作台。请先用完整 UIA 观察并新建标签，全批未发送")
            if (keys in ({"alt","f4"},{"ctrl","shift","w"}) or
                (a.kind in ("click","double_click") and CLOSE.match(label) and "tab" not in label.lower() and "标签" not in label)):
                raise ValueError("不关闭已有应用窗口，全批未发送")
            close = keys in ({"ctrl","w"},{"ctrl","f4"}) or (a.kind=="click" and CLOSE.match(label))
            if close and (not owned or i or len(actions)>1 or a.kind!="keys" or len(items)<2):
                raise ValueError("只能单独关闭已确认由本次执行创建的当前标签，全批未发送")
            nav = keys in ({"ctrl","l"},{"alt","d"},{"f6"})
            replace = keys=={"ctrl","a"} and any(x.kind=="text" or set(x.keys) in ({"delete"},{"backspace"},{"ctrl","v"}) for x in actions[i+1:])
            # A tab-backed editor may expose the entire existing document as one field.
            if (items and not owned and not opening_tab and a.kind=="text"
                    and any(n.get("focused") and n.get("role") in ("Document","DocumentControl")
                            for n in nodes) and not browser):
                raise ValueError("已有文档归属未确认，请先创建空白文档")
            address = re.search("地址栏|地址和搜索|address and search|search or enter|address bar",label,re.I)
            if not (owned or opening_tab) and ((nav and not explorer) or (browser and (address or (a.kind=="text" and re.match(r"https?://",a.text))))
                    or (replace and not explorer and (items or key in self.known))):
                raise ValueError("未确认当前标签归属。请先新建并核对新标签，全批未发送")
            if i+1<len(actions) and (keys in ({"ctrl","tab"},{"ctrl","shift","tab"},{"ctrl","n"}) or
                    (a.kind=="click" and a.ref in items)):
                raise ValueError("切换页面后须独立观察再继续，全批未发送")
            if opening_tab and a.kind not in ("keys","text"):
                raise ValueError("新页不能复用旧页面控件，全批未发送")
        return opening_tab
