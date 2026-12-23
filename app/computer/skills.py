"""User-wide desktop recipes. Persist only reviewed vocabulary, never arbitrary UI text."""
import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

from app.persistence.local import store
from .apps import labels

BROWSER = ("切换窗口用 observe(focus_hwnd=目标)，禁止 Alt+Tab，会触发接管。不要复用旧页面，浏览器优先用完整 UIA 观察后 Ctrl+T 新建，确认 created 后将 Ctrl+L、text、Enter 合为一批。"
           "搜索结果用作线索，官网优先找具体条目的详情页，在同一观察中核对标题和日期，按纵坐标同一行绑定数据，必须精确匹配完整版本号，系列首发日期不能当作具体版本的发布日期。"
           "查找用 Ctrl+F 与单行 text，查找框单独按 Esc 退出，重新观察后再导航。失败后换路线，如进入详情链接、滚动或局部 OCR，"
           "不要反复尝试不同输入方式。已核对的事实及时保留，进入下一阶段。")

TIPS = {
    "new-tab": ("notepad", "新建标签优先用当前 new_tab_ref 或标签栏 + / 添加新标签页，允许键盘且版本支持时可试 Ctrl+N。独立回读标签数增加、新空白页已选中后才输入，不能覆盖原文档。"),
    "table": ("notepad", "普通表格用 | 分列、换行分行，一批 text 输入多行，分段用 OCR expected_lines 核对。要求原生表格时先核对版本与格式菜单，不用纯文本冒充。"),
    "calculate": ("calculator", "标准计算器按 UIA 名称或数字别名批量 clicks，read_after 核对中间值，结束独立观察表达式和显示。"),
    "new-tab-key": ("notepad", "键盘获准时可用 Ctrl+N，检查新增标签和空白编辑区。"),
    "new-tab-button": ("notepad", "使用新增标签按钮的本帧 ref，回读标签变化和编辑区。"),
    "multiline": ("notepad", "一次 text 发送多行，随后 OCR expected_lines 按行核对。"),
    "batch": ("calculator", "用 clicks 合并连续按键，等号后检查 UIA 的新表达式和显示。"),
    "browser-new-tab": ("browser", "浏览器优先完整 UIA 观察后用 Ctrl+T 新建标签，确认 selected=created 后将 Ctrl+L、text、Enter 合为一批跳转。"),
    "browser-detail-nav": ("browser", "官网核对版本与发布日期时优先进入具体条目详情页，按纵坐标同一行绑定精确版本号与日期。"),
    "browser-find-esc": ("browser", "页内查找用 Ctrl+F 与单行 text，查找栏单独按 Esc 退出；查找受阻时立即改走滚动或详情页链接。"),
    "browser-tab-key": ("browser", "使用 Ctrl+T 新建浏览器空白标签页，并独立回读 selected=created。"),
    "browser-address-batch": ("browser", "确认新建标签后，在同一批内用 Ctrl+L + 网址 + Enter 导航。"),
    "explorer-save-direct": ("explorer", "另存为或打开文件对话框中，优先用 fields 直接向「文件名」输入框写入完整路径（如 %USERPROFILE%\\Desktop\\文件名.txt）再按 Enter 一步保存，避免在左侧目录树反复盲点。"),
    "explorer-address": ("explorer", "文件资源管理器跳转目录可用 Alt+D 或 Ctrl+L 聚焦地址栏后输入路径并按 Enter；弹窗提示覆盖时点击「是(Y)」或按 Alt+Y 确认。"),
    "explorer-save-path": ("explorer", "在保存对话框的文件名框内直接输入 %USERPROFILE%\\Desktop\\文件名 并回车保存。"),
    "explorer-overwrite": ("explorer", "遇到同名文件覆盖确认弹窗时，按 UIA 确认按钮或 Alt+Y 完成覆盖。"),
}
DEFAULT = {
    "notepad": ["new-tab", "table"],
    "calculator": ["calculate"],
    "browser": ["browser-new-tab", "browser-detail-nav", "browser-find-esc"],
    "explorer": ["explorer-save-direct", "explorer-address"],
}
METHODS = {
    "notepad": ["new-tab-key", "new-tab-button", "multiline"],
    "calculator": ["batch"],
    "browser": ["browser-tab-key", "browser-address-batch"],
    "explorer": ["explorer-save-path", "explorer-overwrite"],
}
NEW = {"添加新标签页","新建标签页","新建选项卡","添加新选项卡","打开新的标签页","add new tab","new tab","open a new tab","+"}
BROWSER_ALIASES = {"browser", "chrome", "google chrome", "edge", "microsoft edge", "firefox", "brave", "chromium", "浏览器"}
EXPLORER_ALIASES = {"explorer", "file explorer", "文件资源管理器", "资源管理器", "另存为", "save as", "save_dialog", "保存对话框"}


def canonical(app):
    low = (app or "").strip().casefold()
    if low in BROWSER_ALIASES or any(b in low for b in ("chrome", "edge", "firefox", "brave", "chromium", "browser", "浏览器")):
        return "browser"
    if low in EXPLORER_ALIASES or any(e in low for e in ("explorer", "资源管理器", "另存为", "save as", "save_dialog", "对话框")):
        return "explorer"
    for key in DEFAULT:
        if key in ("browser", "explorer"):
            continue
        if key in labels(app):
            return key
    raise ValueError("当前技能支持 notepad、calculator、browser 和 explorer（文件资源管理器/另存为）")


def directory():
    from app.persistence import db
    base = Path(db.DB_PATH).parent
    return (base.parent if base.name=="data" else base) / "skills" / "computer_use"


@contextmanager
def catalog():
    with store() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS desktop_methods(
            app TEXT, variant TEXT, method TEXT, uses INTEGER DEFAULT 0,
            successes INTEGER DEFAULT 0, failures INTEGER DEFAULT 0, verified TEXT,
            PRIMARY KEY(app,variant,method))""")
        db.execute("""CREATE TABLE IF NOT EXISTS desktop_recipes(
            app TEXT, variant TEXT, steps TEXT, revision INTEGER,
            PRIMARY KEY(app,variant))""")
        yield db


def stats(db, app, variant):
    return [dict(r) for r in db.execute("""SELECT *,round(1.0*successes/nullif(uses,0),3) success_rate
        FROM desktop_methods WHERE app=? AND variant=? ORDER BY success_rate DESC, successes DESC""",
        (app,variant))]


def save_recipe(db, app, variant, steps):
    target = directory() / (app+"-"+variant)
    target.mkdir(parents=True,exist_ok=True)
    path = target / "SKILL.md"
    body = f"# {app} ({variant})\n\n仅作操作参考，先核对当前界面与用户限制。\n" + "".join(
        f"\n- {key} — {TIPS[key][1]}\n" for key in steps)
    with tempfile.NamedTemporaryFile("w",encoding="utf8",dir=target,delete=False) as tmp:
        tmp.write(body)
    try:
        os.replace(tmp.name,path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    db.execute("""INSERT INTO desktop_recipes VALUES(?,?,?,1)
        ON CONFLICT(app,variant) DO UPDATE SET steps=excluded.steps,revision=revision+1""",
        (app,variant,json.dumps(steps)))


def recipe(db, app, variant):
    row = db.execute("SELECT steps,revision FROM desktop_recipes WHERE app=? AND variant=?",
                     (app,variant)).fetchone()
    if not row:
        return [],0
    # Compile only locally approved strings. A modified Markdown file cannot add instructions.
    return [s for s in json.loads(row[0]) if s in DEFAULT[app]+METHODS[app]],row[1]


def record(app, variant, method, ok):
    if method not in METHODS.get(app, ()) or variant not in ("tabs","standard"):
        raise ValueError("未知操作")
    with catalog() as db:
        db.execute("""INSERT INTO desktop_methods VALUES(?,?,?,1,?,?,CASE WHEN ? THEN CURRENT_TIMESTAMP END)
            ON CONFLICT(app,variant,method) DO UPDATE SET uses=uses+1,
            successes=successes+excluded.successes,failures=failures+excluded.failures,
            verified=coalesce(excluded.verified,verified)""",(app,variant,method,int(ok),int(not ok),ok))
        steps,_ = recipe(db, app,variant)
        if ok and method not in steps:
            save_recipe(db, app,variant,steps+[method])


def lookup(app, variant, steps=None, action="load"):
    app = canonical(app)
    expected_variant = "tabs" if app in ("notepad", "browser") else "standard"
    if variant != expected_variant:
        raise ValueError("版本应为 tabs 或 standard")
    with catalog() as db:
        if action in ("create","update"):
            db.execute("BEGIN IMMEDIATE")
        current,rev = recipe(db,app,variant)
        rows = stats(db,app,variant)
        proven = [r["method"] for r in rows if r["successes"]>r["failures"]]
        allowed = DEFAULT[app]+proven
        if action in ("create","update"):
            if bool(rev) != (action=="update"):
                raise ValueError("已有技能用 update，首次用 create")
            if not steps or len(steps)>6 or not all(s in allowed for s in steps):
                raise ValueError("只能组合 guide 返回的 allowed 技法，不可写入自由文本")
            current = list(dict.fromkeys(steps))
            save_recipe(db,app,variant,current)
            rev += 1
        chosen = [s for s in current if s in allowed]
        pitfalls = [f"{r['method']}（失败 {r['failures']}/{r['uses']} 次，优先换用其他方式）"
                    for r in rows if r["failures"] >= 2 and r["failures"] > r["successes"]]
        return dict(app=app,variant=variant,revision=rev,allowed=allowed,steps=chosen,stats=rows,
                    tips=[TIPS[s][1] for s in dict.fromkeys(chosen+DEFAULT[app])],
                    pitfalls=pitfalls)


def guidance(request):
    from .experience import advice
    return (BROWSER if re.search("浏览器|官网|网页|chrome|browser",request,re.I) else "")+advice(request)+"".join("\n"+app+"："+ "".join(TIPS[k][1] for k in keys)
                   for app,keys in DEFAULT.items() if app != "browser" and any(x in request.casefold() for x in labels(app)))


def signature(nodes, identity):
    names = [n.get("name","") for n in nodes]
    tabs = [n for n in nodes if n["role"] in ("TabItemControl","TabItem")]
    cls = (identity[1] if isinstance(identity, (tuple, list)) and len(identity) > 1 else "").lower()
    if tabs and ("notepad" in cls or any(
            s.lower().endswith((" - notepad"," - 记事本")) for s in names)):
        return "notepad","tabs",frozenset(n.get("ref") for n in tabs)
    if tabs and (any(b in cls for b in ("chrome", "edge", "mozilla", "brave", "chromium")) or any(
            re.search(r"Google Chrome|Microsoft Edge|Firefox|Brave|Chromium", s, re.I) for s in names)):
        return "browser","tabs",frozenset(n.get("ref") for n in tabs)
    if any(s in ("标准 计算器模式","Standard Calculator mode") for s in names):
        return "calculator","standard",0
    return None


class Learning:
    def __init__(self):
        self.current = self.pending = None
        self.seen = set()

    def sent(self, actions, nodes):
        self.pending = None
        if not self.current:
            return
        key,app,variant,prior_tabs,previous = self.current
        a = actions[0]
        method, expected = None,None
        if app=="notepad" and len(actions)==1:
            name = next((n["name"] for n in nodes if a.ref and n["ref"]==a.ref),"")
            if a.kind=="keys" and a.keys==["ctrl","n"]:
                method = "new-tab-key"
            elif a.kind=="click" and (a.name or name).casefold() in NEW:
                method = "new-tab-button"
            elif a.kind=="text" and len(a.text.splitlines())>=2:
                method,expected = "multiline",a.text.splitlines()
        elif app=="browser":
            if len(actions)==1 and a.kind=="keys" and set(a.keys)=={"ctrl","t"}:
                method = "browser-tab-key"
            elif (len(actions)>=2 and a.kind=="keys" and set(a.keys) in ({"ctrl","l"},{"alt","d"})
                  and any(x.kind=="text" for x in actions[1:])):
                method = "browser-address-batch"
        elif app=="calculator" and len(actions)>1 and all(x.kind=="click" for x in actions):
            if actions[-1].name in ("等于","=","Equals"):
                method = "batch"
        if method:
            self.pending = (key,app,variant,prior_tabs,previous,method,expected)

    def observed(self,key,nodes,result,expected_lines):
        sig = signature(nodes,key[1])
        lines = [r.get("name","") for r in nodes]
        expressions = [s for s in lines if s.startswith(("表达式为","Expression is"))]
        self.current = (key,*sig,expressions) if sig else None
        if self.pending:
            old,app,variant,prior_tabs,previous,method,expected = self.pending
            ok = None
            if key != old:
                self.pending = None
            elif expected and expected_lines==expected and "readback" in result:
                ok = not result["readback"]["unconfirmed"]
            elif sig and sig[:2]==(app,variant):
                if method.startswith("new-tab"):
                    selected = [n for n in nodes if n.get("selected") and n["role"] in ("TabItemControl","TabItem")]
                    if selected:
                        ok = any(n.get("ref") not in prior_tabs and re.match(r"^(无标题|未命名|Untitled)(?:$|[ .。])",n["name"],re.I) for n in selected)
                elif method=="browser-tab-key":
                    ok = result.get("resource", {}).get("selected") == "created"
                elif method=="browser-address-batch":
                    ok = bool(result.get("page") or result.get("ocr"))
                elif method=="batch":
                    ok = bool(expressions and expressions!=previous and any(
                        s.startswith(("显示为","Display is")) for s in lines))
            if ok is not None:
                self.pending = None
                record(app,variant,method,ok)
                result["skill_check"] = {"method":method,"observed":ok,"not_task_verification":True}
        if sig and sig[:2] not in self.seen:
            result["guide"] = lookup(*sig[:2])["tips"]
            self.seen.add(sig[:2])
