"""Progressively expose optional schemas from the already authorized registry."""
import re
from langchain_core.tools import StructuredTool
from langchain_core.messages import AIMessage

GROUPS = {
    "documents": (r"pdf|ppt|docx|幻灯片|文档|课件", {"read_pdf_page","read_docx","read_pptx_slide"}),
    "web": (r"网页|上网|网络|在线|下载|网址|https?://|web|browser|浏览器", {"download_public_file","read_webpage"}),
    "python": (r"python|环境|安装|依赖|训练|pip|conda", {"select_python_environment","inspect_python_environment","list_python_environments","install_dependency"}),
    "extend": (r"工具|扩展|skill|tool|修订|学习", {"create_task_tool_draft","revise_task_tool_draft","save_task_tool_tests","activate_task_tool_draft","create_task_skill","revise_user_skill"}),
}


def category(name):
    if name.startswith("shared_"):
        return "shared"
    if name.startswith("mcp_"):
        return "desktop" if name.startswith("mcp_desktop_") else "mcp"
    return next((g for g,(_,names) in GROUPS.items() if name in names),"")


def discovery(tools):
    catalog = [(t.name,category(t.name),str(t.description)[:96]) for t in tools if category(t.name)]

    def discover_tools(query: str) -> list[dict]:
        """按工具名、用途关键词或组名查找并在下一轮加载工具。组有 documents/web/python/extend/shared/desktop/mcp。"""
        words = query.casefold().split()[:8]
        def score(row):
            name, group, desc = row
            return sum(10 if w==name else 5 if w==group else 2 if w in name else int(w in desc.casefold())
                       for w in words)
        return [{"name":name,"group":g,"description":desc}
                for name,g,desc in sorted((r for r in catalog if score(r)),key=score,reverse=True)[:12]]
    return StructuredTool.from_function(discover_tools)


def select(tools, query, messages):
    by_name = {t.name:t for t in tools}
    if "discover_tools" not in by_name:
        return tools
    active = {g for g,(pattern,_) in GROUPS.items() if re.search(pattern,query,re.I)}
    if re.search(r"桌面|键鼠|鼠标|窗口|computer.use|截图|desktop",query,re.I):
        active.add("desktop")
    if re.search(r"浏览器|playwright|mcp|browser|网页|网站|官网|在线查询",query,re.I):
        active.add("mcp")
    keep = set()
    # Cap the schema cost even with many connected MCP servers.
    if "mcp" in active:
        active.remove("mcp")
        candidates = [name for name in by_name if category(name)=="mcp"]
        candidates.sort(key=lambda n:(not n.endswith(("_browser_navigate","_browser_tabs","_browser_snapshot",
                                                       "_browser_click","_browser_type")),n))
        keep.update(candidates[:8])
    for m in messages[-18:]:
        if isinstance(m, AIMessage):
            for c in m.tool_calls:
                name = c["name"]
                keep.add(name)
                if name=="discover_tools" and isinstance(c["args"].get("query"),str):
                    keep.update(r["name"] for r in by_name[name].func(c["args"]["query"]))
                if category(name) in GROUPS:
                    active.add(category(name))
                if category(name)=="desktop":
                    active.add("desktop")
    if "desktop" in active and not re.search(r"游戏|实时|控制器|回放|跟踪|react|controller|history",query,re.I):
        active.remove("desktop")
        keep.update(("mcp_desktop_window","mcp_desktop_observe","mcp_desktop_act"))
    return [t for t in tools if not category(t.name) or category(t.name) in active
            or t.name in keep or t.name in query or t.name=="mcp_desktop_window"]
