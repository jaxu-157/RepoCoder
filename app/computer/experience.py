"""Cross-task recipes use a closed action vocabulary; no page strings, paths or coordinates."""
import os
import sqlite3
import re
from app.persistence.local import store

WORK = {"代码修复": r"修复|调试|报错|bug|fix|debug", "代码检索":r"仓库|函数|模块|代码|repo|function",
        "资料":r"文件资料|文档|pdf|docx|pptx", "网页":r"网页|网站|官网|网址|browser|webpage"}
ROUTES = {"code_map":"map","code_search":"search","search_text":"search","code_symbol":"symbol",
          "code_lsp":"symbol","read_file":"file","git_diff":"diff","read_pdf_page":"document",
          "read_docx":"document","read_pptx_slide":"document","read_webpage":"web",
          "read_reference_file":"document","read_external_file":"document"}
TOPICS = {"网页":r"浏览器|查询官网|网址|网页|网站|chrome|browser|webpage",
          "表单":r"表格|表单|填写|录入|form\b|table\b",
          "文字":r"文档|记事本|文本|编辑器|编辑区|notepad|document",
          "桌面":r"桌面|窗口|控件|鼠标|desktop|computer.use"}
TIPS = {"map":"查看仓库结构","search":"搜索关键符号","symbol":"确认定义和引用",
        "file":"回读当前文件","diff":"检查改动","document":"读取已授权资料","web":"读取公开页面",
        "test":"运行相关测试并核对实际输出","snapshot":"核对页面快照和网址","uia":"按当前 UIA 控件名称定位","ocr":"局部 OCR 核对文字","vision":"在获准时用视觉核对布局",
        "tab":"新建并核对标签归属","find":"页内查找","batch":"批量操作并分段核对","field":"定位输入框后整体输入",
        "click":"按当前控件引用点击","read":"独立回读显示","help":"查看已授权的使用说明"}


def topics(request):
    return [name for name,pattern in TOPICS.items() if re.search(pattern,request,re.I)]


def listing():
    with store() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS operation_recipes(
            topic TEXT, steps TEXT, wins INTEGER DEFAULT 0, misses INTEGER DEFAULT 0,
            updated INTEGER, PRIMARY KEY(topic,steps))""")
        rows = db.execute("""SELECT * FROM operation_recipes WHERE updated>unixepoch()-7776000
            ORDER BY wins-misses DESC,updated DESC LIMIT 80""").fetchall()
        return [dict(topic=r["topic"],method=" → ".join(TIPS[k] for k in r["steps"].split()),
                     wins=r["wins"],misses=r["misses"],desktop=r["steps"].endswith(" read")) for r in rows
                if r["topic"] in (TOPICS.keys() | WORK.keys()) and all(k in TIPS for k in r["steps"].split())]


def advice(request, *, workspace=False):
    wanted = [k for k,p in WORK.items() if re.search(p,request,re.I)] if workspace else topics(request)
    if not wanted or os.getenv("REPOCODER_LEARN_METHODS","1")!="1":
        return ""
    try:
        from app.agent.context.memory import _enabled
        with store() as db:
            if not _enabled(db,"global"):
                return ""
        scoped = [r for r in listing() if r["topic"] in wanted and r["desktop"] != workspace]
        wins = [r for r in scoped if r["wins"] > r["misses"]]
        pitfalls = [r for r in scoped if r["misses"] >= 2 and r["misses"] > r["wins"]]
    except (OSError, sqlite3.Error):
        return ""
    parts = []
    methods = list(dict.fromkeys(r["method"] for r in wins))[:2]
    if methods:
        parts.append("\n同类任务已验证的操作片段，仅在当前权限和界面适用时参考：" + "；".join(methods))
    bad = list(dict.fromkeys(r["method"] for r in pitfalls))[:2]
    if bad:
        parts.append("\n同类任务中高频失败的操作路径（优先避开或改用替代路线）：" + "；".join(bad))
    return "".join(parts)


def learn(request,records,verified):
    from app.agent.workflow.stages import DesktopStages
    if os.getenv("REPOCODER_LEARN_METHODS","1")!="1":
        return
    records = [r for r in records if r.get("source","executed")=="executed"]
    if not records:
        return
    from app.agent.context.memory import _enabled
    with store() as db:
        if not _enabled(db,"global"):
            return
    from app.agent.workflow.selftest import kind
    from app.agent.workflow.evidence import observe
    route = []
    confirmed = False
    for row in records:
        name = row["tool_name"]
        step = ROUTES.get(name)
        if name.endswith("_browser_snapshot"):
            step = "snapshot"
        if name=="run_command" and kind(row["arguments"].get("argv")):
            step = "test"
        if step and row["status"]=="success" and observe(row).outcome in ("ok","completed"):
            if not route or route[-1]!=step:
                route.append(step)
            if row["tool_call_id"] in verified:
                confirmed = True
    if confirmed and len(set(route[-5:]))>=2:
        topic = next((k for k,p in WORK.items() if re.search(p,request,re.I)),None)
        if topic:
            save(topic,{" ".join(route[-5:]):True})
    if not topics(request):
        return
    stages = DesktopStages(records)
    seen = {}
    from .context import payload
    modes = {}
    for i,r in enumerate(records):
        args = r["arguments"]
        if i in stages.reads:
            mode = args.get("mode","auto")
            data = payload(r["result"])
            modes[data.get("frame")] = mode if mode in TIPS else "ocr" if data.get("ocr") else "uia"
        if r["tool_name"]!="mcp_desktop_act" or args.get("frame") not in modes:
            continue
        seq = args.get("actions") or []
        if not isinstance(seq,list) or any(not isinstance(a,dict) for a in seq):
            continue
        steps = [modes[args["frame"]]]
        if any(set(a.get("keys") or [])=={"ctrl","t"} for a in seq):
            steps.append("tab")
        if any(set(a.get("keys") or [])=={"ctrl","f"} for a in seq):
            steps.append("find")
        if args.get("fields") or any(a.get("kind")=="text" for a in seq):
            steps.append("field")
        elif args.get("clicks") or len(seq)>1:
            steps.append("batch")
        elif any(a.get("ref") and a.get("kind")=="click" for a in seq):
            steps.append("click")
        if len(steps)==1:
            continue
        recipe = " ".join(steps+["read"])
        if i in stages.pairs and records[stages.pairs[i]]["tool_call_id"] in verified:
            seen[recipe] = True
        elif r["status"]=="error":
            seen.setdefault(recipe,False)
    save(topics(request)[0],seen)


def save(topic,seen):
    if seen:
        listing()
        with store() as db:
            for recipe,passed in seen.items():
                db.execute("""INSERT INTO operation_recipes VALUES(?,?,?,?,unixepoch())
                    ON CONFLICT(topic,steps) DO UPDATE SET wins=wins+excluded.wins,
                    misses=misses+excluded.misses,updated=unixepoch()""",
                    (topic,recipe,int(passed),int(not passed)))
