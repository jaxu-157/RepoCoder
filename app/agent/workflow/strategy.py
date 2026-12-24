"""Deterministic recovery hints, strategy-level pivot tracking, and verified fact ledger."""
import os
import re
from app.agent.workflow.progress import action
from app.persistence.trace import extract_tool_calls
from app.agent.workflow.evidence import observe, POLLING

HINTS = {
    "uncertain": "先只读核对产物、进程或界面，确认未生效前禁止重放写入。",
    "permission": "遵守授权范围和拒绝决定，处理独立部分，不绕过权限。",
    "arguments": "核对工具 schema、必填项和示例，修正参数再调用。",
    "environment": "核对工作目录、解释器、依赖和现有环境，必要时按授权安装。",
    "location": "重新列出目录或搜索实际位置，不猜路径。",
    "network": "检查连接，仅读操作可有限重试，改用获准的其他来源。",
    "desktop": "核实焦点、当前标签及已生效内容，切换定位方式或换一条解决路线。",
    "test": "提取首个失败断言，定位原因，修复后跑针对性测试再回归。",
    "method": "检查前置条件和副作用，换工具、数据源或实现方式。",
}
ROUTE_PIVOTS = {
    "in_page_find": "页内查找（Ctrl+F/查找栏）已多次受阻。放弃当前查找路线（必要时先按 Esc 关闭查找栏），改用滚动页面、点击详情页链接或利用已有搜索线索推进。",
    "window_focus": "窗口切换/聚焦多次受阻。先调用 window(action='list') 核对真实句柄和标题，确认目标窗口未最小化或被弹窗遮挡后再切换。",
    "uia_tab_nav": "标签页或地址栏导航多次受阻。改用完整 UIA 观察确认当前标签归属，或通过快捷键 Ctrl+T 新建并回读后再输入网址。",
    "uia_input": "当前控件输入方式多次失败。不要在同一控件上反复换输入参数，改用其他可点击入口、快捷键或不同页面路径达成同一目标。",
    "ocr_read": "连续识别未取得新进展。缩小 region 做局部 OCR、切回 UIA 读取控件文字，或直接进入目标详情页。",
    "shell_command": "当前命令路线多次失败。核对环境/路径后更换命令参数或替代工具。",
    "file_edit": "当前文件编辑路线多次失败。先回读文件当前版本与上下文再重新构造修改。",
    "web_read": "当前网页读取路线多次失败。更换目标 URL 或通过可访问的官方索引页跳转。",
    "realtime_manual_loop": "你正在用手动 act + observe 回合制操作实时动态画面（每轮延迟数秒，极易超时或撞毁）。立即停止手动试探，改用 mcp_desktop_controller(action='start', start_keys=['space'], dry_run=False, ...) 启动本地 30 FPS 闭环控制；若上次控制器失败，先分析返回结果里的 trace 轨迹定位死因再修正策略。",
}
POLICY = ("按当前目标选择成本低且可靠的方法。失败先查已生效内容，再修参数或直接更换解决路线；"
          "不要在已受阻的单一操作方式上反复硬撞。可查已有技能、获准文档或构建并测试任务工具。"
          "路线不通时主动调整未完成计划，保留用户要求和验收标准，充分利用已核实的阶段性事实推进剩余缺口。"
          "不得修改自身运行框架、权限或绕开限制。仅在确需用户输入或无安全路径时报告具体阻塞。")


import json
from app.persistence.storage import trusted_data_dir

LEARNING_MODES = ("off", "low", "medium", "high")
LEARNING_TOOLS = frozenset({
    "load_skill",
    "read_skill_resource",
    "read_webpage",
    "create_task_skill",
    "revise_user_skill",
})
SETTINGS_FILE = trusted_data_dir() / "learning_settings.json"


def _read_settings_file() -> dict:
    if not SETTINGS_FILE.is_file():
        return {}
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def get_learning_settings() -> dict:
    """Return effective learning_mode and max_route_pivots (env override > saved file > defaults)."""
    return {
        "learning_mode": learning_mode(),
        "max_route_pivots": max_route_pivots(),
    }


def save_learning_settings(
    *, learning_mode_value: str | None = None, max_route_pivots_value: int | None = None
) -> dict:
    """Persist learning_mode and max_route_pivots to trusted data dir for GUI/CLI/worker sharing."""
    current = _read_settings_file()
    if learning_mode_value is not None:
        cleaned = str(learning_mode_value).strip().lower()
        if cleaned not in LEARNING_MODES:
            raise ValueError(f"学习强度必须为 {', '.join(LEARNING_MODES)} 之一")
        current["learning_mode"] = cleaned
    if max_route_pivots_value is not None:
        pivots = int(max_route_pivots_value)
        if not 1 <= pivots <= 10:
            raise ValueError("最大换路次数必须在 1 到 10 之间")
        current["max_route_pivots"] = pivots
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SETTINGS_FILE)
    return {
        "learning_mode": current.get("learning_mode", "medium"),
        "max_route_pivots": int(current.get("max_route_pivots", 5)),
    }


def learning_mode() -> str:
    """Return configured failure-learning aggressiveness: off | low | medium | high."""
    env_raw = os.getenv("REPOCODER_LEARNING_MODE", "").strip().lower()
    if env_raw in LEARNING_MODES:
        return env_raw
    saved = str(_read_settings_file().get("learning_mode", "")).strip().lower()
    return saved if saved in LEARNING_MODES else "medium"


def max_route_pivots() -> int:
    """Maximum distinct stalled routes allowed before escalating to stop/report."""
    env_raw = os.getenv("REPOCODER_MAX_ROUTE_PIVOTS", "").strip()
    if env_raw:
        try:
            return max(1, int(env_raw))
        except ValueError:
            pass
    saved = _read_settings_file().get("max_route_pivots")
    if saved is not None:
        try:
            return max(1, int(saved))
        except (TypeError, ValueError):
            pass
    return 5


def max_recovery_attempts() -> int:
    """Generous configurable recovery cap so the agent stays autonomous instead of stopping early."""
    raw = os.getenv("REPOCODER_MAX_RECOVERY_ATTEMPTS", "12").strip()
    try:
        value = int(raw)
    except ValueError:
        return 12
    return 10**9 if value <= 0 else value


def classify(record):
    obs = observe(record)
    if record["tool_name"] in POLLING or obs.outcome in ("ok","completed","pending","cancelled"):
        return ""
    text = obs.text.lower()
    if re.search("permission|access denied|未获批准|未授权|拒绝|不允许|审批|急停|接管", text):
        return "permission"
    if obs.outcome in ("unknown","timed_out","timeout") or re.search("部分生效|可能生效|可能已生效|不确定",text):
        return "uncertain"
    if re.search("required|validation|schema|参数|必填|验收项|unexpected keyword",text):
        return "arguments"
    if record["tool_name"].startswith("mcp_desktop_"):
        return "desktop"
    if obs.outcome == "launch_error" or re.search("modulenotfound|importerror|no module|解释器|依赖",text):
        return "environment"
    if re.search("filenotfound|no such file|不存在|路径",text):
        return "location"
    if re.search("connection|timeout|网络|429|503",text):
        return "network"
    if re.search("assert|failed test|pytest|unittest",text):
        return "test"
    return "method"


def route_of(record) -> str:
    """Group tool calls into higher-level strategic routes rather than raw (tool, args) hashes."""
    name = record.get("tool_name", "")
    args = record.get("arguments") or {}
    text = str(record.get("result") or "")
    if name == "mcp_desktop_window" or (name == "mcp_desktop_observe" and args.get("focus_hwnd")):
        return "window_focus"
    if name == "mcp_desktop_observe":
        return "ocr_read"
    if name == "mcp_desktop_act":
        acts = args.get("actions") or []
        act_str = str(acts)
        if ("查找" in text or "find" in text.lower()
                or any(isinstance(a, dict) and set(a.get("keys") or []) == {"ctrl", "f"} for a in acts)):
            return "in_page_find"
        if (any(isinstance(a, dict) and set(a.get("keys") or []) in ({"ctrl", "t"}, {"ctrl", "l"}, {"alt", "d"}) for a in acts)
                or "标签" in text or "地址栏" in act_str):
            return "uia_tab_nav"
        return "uia_input"
    if name == "run_command":
        return "shell_command"
    if name in ("replace_text", "create_file", "replace_reference_text"):
        return "file_edit"
    if name == "read_webpage" or "_browser_" in name:
        return "web_read"
    return name or "general"


def remember(previous, messages):
    # Only inspect the newest complete exchange. Checkpoints preserve previous rows.
    rows = list(previous or [])
    if not messages or messages[-1].type != "tool":
        return rows
    i = len(messages)-1
    while i>0 and messages[i].type=="tool":
        i -= 1
    latest = extract_tool_calls(messages[i:])
    for record in latest:
        tool = record["tool_name"]
        key = action(tool,record["arguments"])
        kind = classify(record)
        if kind:
            rows = [r for r in rows if r["key"] != key]
            args = record["arguments"]
            variant = args.get("mode") if tool=="mcp_desktop_observe" else None
            if tool=="mcp_desktop_act":
                variant = next((k for k in ("fields","clicks","actions") if args.get(k)),None)
            if variant not in ("uia","vision","ocr","ground","auto","fields","clicks","actions"):
                variant = None
            rows.append(dict(tool=tool, key=key, kind=kind, route=route_of(record),
                             evidence=record["tool_call_id"], variant=variant))
        elif observe(record).outcome in ("ok","completed"):
            rows = [r for r in rows if r["key"] != key]
    return rows[-12:]


def track_strategies(previous, messages):
    """Track consecutive failures per strategic route so the agent pivots instead of tweaking inputs."""
    table = {r["route"]: dict(r) for r in (previous or []) if isinstance(r, dict) and r.get("route")}
    if not messages or messages[-1].type != "tool":
        return list(table.values())[-8:]
    i = len(messages) - 1
    while i > 0 and messages[i].type == "tool":
        i -= 1
    latest = extract_tool_calls(messages[i:])
    history_records = extract_tool_calls(messages[-40:])
    used_controller = any(r.get("tool_name") == "mcp_desktop_controller" for r in history_records)
    used_act = any(r.get("tool_name") == "mcp_desktop_act" for r in history_records)
    for record in latest:
        route = route_of(record)
        kind = classify(record)
        if record.get("tool_name") == "mcp_desktop_controller" and not kind:
            table.pop("realtime_manual_loop", None)
        if (
            record.get("tool_name") == "mcp_desktop_observe"
            and not kind
            and used_act
            and not used_controller
            and re.search(r"游戏失败|撞墙|撞到自身|game\s*over", str(record.get("result") or ""), re.I)
        ):
            entry = table.get("realtime_manual_loop", {"route": "realtime_manual_loop", "failures": 0, "kind": "desktop"})
            entry["failures"] = entry.get("failures", 0) + 1
            entry["last_tool"] = "mcp_desktop_observe"
            table["realtime_manual_loop"] = entry
        if kind:
            entry = table.get(route, {"route": route, "failures": 0, "kind": kind})
            entry["failures"] = entry.get("failures", 0) + 1
            entry["kind"] = kind
            entry["last_tool"] = record["tool_name"]
            table[route] = entry
        elif observe(record).outcome in ("ok", "completed"):
            if route in table:
                table.pop(route, None)
            if _is_learning_record(record):
                # Cool down pre-learning stall pressure so the newly learned approach gets a fair runway.
                for item in table.values():
                    if item.get("failures", 0) >= 2:
                        item["failures"] = max(1, item["failures"] - 1)
    return list(table.values())[-8:]


def extract_facts(previous, messages):
    """Retain concise verified facts (URLs, aligned OCR rows, readback matches) across long turns."""
    facts = [dict(f) for f in (previous or []) if isinstance(f, dict)]
    if not messages or messages[-1].type != "tool":
        return facts[-12:]
    i = len(messages) - 1
    while i > 0 and messages[i].type == "tool":
        i -= 1
    latest = extract_tool_calls(messages[i:])
    seen = {(f.get("source"), f.get("summary")) for f in facts}
    for record in latest:
        if record.get("status") != "success":
            continue
        name = record["tool_name"]
        if name == "mcp_desktop_observe":
            from app.computer.context import payload, ocr_rows
            data = payload(record["result"])
            if not isinstance(data, dict):
                continue
            parts = []
            page = data.get("page")
            if isinstance(page, dict) and page.get("url"):
                parts.append(f"页面:{page.get('url')}")
            elif isinstance(page, str) and page:
                parts.append(f"页面:{page}")
            rows = [r for r in ocr_rows(data.get("ocr") or []) if " | " in r and re.search(r"\d", r)]
            if rows:
                parts.append("行数据:" + " ; ".join(rows[:4]))
            rb = data.get("readback")
            if isinstance(rb, dict) and rb.get("matched") and not rb.get("unconfirmed"):
                parts.append(f"回读全匹配({len(rb['matched'])}行)")
            if parts:
                src = f"hwnd:{data.get('hwnd', '')}"
                summary = " | ".join(parts)[:280]
                if (src, summary) not in seen:
                    seen.add((src, summary))
                    facts.append({"source": src, "summary": summary, "evidence": record["tool_call_id"]})
        elif name == "read_webpage":
            url = (record.get("arguments") or {}).get("url", "")
            if url:
                summary = str(record.get("result") or "")[:200].replace("\n", " ")
                if (url, summary) not in seen:
                    seen.add((url, summary))
                    facts.append({"source": url, "summary": summary, "evidence": record["tool_call_id"]})
    return facts[-12:]


def _is_learning_record(record: dict) -> bool:
    name = record.get("tool_name", "")
    if name in LEARNING_TOOLS:
        return True
    if name == "mcp_desktop_window":
        act = str((record.get("arguments") or {}).get("action", "")).lower()
        return act in ("manual", "guide", "search_help")
    return False


def needs_learning(rows, failed_strategies=None, *, mode: str | None = None) -> bool:
    """Trigger Learn-First according to configured learning_mode (off/low/medium/high)."""
    active_mode = (mode or learning_mode()).strip().lower()
    if active_mode == "off":
        return False
    strategies = [s for s in (failed_strategies or []) if isinstance(s, dict)]
    stalled = [s for s in strategies if s.get("failures", 0) >= 2]
    max_single = max((s.get("failures", 0) for s in strategies), default=0)
    non_test_failures = [
        r for r in (rows or [])
        if r.get("kind") not in ("permission", "uncertain", "test")
    ]
    if active_mode == "high":
        # Aggressive: learn as soon as 1 route stalls (>=2) or >=2 non-test failures appear
        return max_single >= 2 or len(non_test_failures) >= 2
    if active_mode == "low":
        # Conservative: allow multiple pivots first; only learn on deep stall (>=4 routes or >=5 single)
        return len(stalled) >= 4 or max_single >= 5
    # Default "medium": allow 1-2 route pivots, then learn on >=2 stalled routes or >=3 single-route failures
    return len(stalled) >= 2 or max_single >= 3


def guidance(rows, failed_strategies=None, verified_facts=None, criteria=None, *, mode: str | None = None):
    lines = [f'{r["tool"]} {r.get("variant") or ""}（此前失败，仅供参考）：{HINTS[r["kind"]]}'
             for r in (rows or [])[-4:]]
    stalled_routes = [s for s in (failed_strategies or []) if s.get("failures", 0) >= 2]
    pivot_cap = max_route_pivots()
    if stalled_routes:
        if len(stalled_routes) >= pivot_cap:
            lines.append(
                f"【已达最大换路上限（{len(stalled_routes)}/{pivot_cap} 条路线均受阻）】：禁止继续盲目换路试探。"
                "若尚未查阅 Skill/官方文档请先完成一次只读学习，否则直接向用户清晰汇总已尝试路线与具体阻塞点："
            )
        else:
            lines.append(
                f"【策略级纠错——已受阻路线 {len(stalled_routes)}/{pivot_cap}，必须更换新路线，禁止在同路线微调参数】："
            )
        for s in stalled_routes[-pivot_cap:]:
            route = s["route"]
            pivot = ROUTE_PIVOTS.get(route, f"路线 {route} 已连续失败 {s['failures']} 次，请改用其他替代路径。")
            lines.append(f"- {route}（失败 {s['failures']} 次）：{pivot}")
        lines.append("若对当前软件快捷键或对话框操作不确定，先调用 window(action='guide'/'manual'/'search_help') 查技巧或官方帮助，再换路线执行。")
    active_mode = (mode or learning_mode()).strip().lower()
    if needs_learning(rows, failed_strategies, mode=active_mode):
        lines.append(
            f"【先学习再试探（Learn-First / 强度={active_mode}）——停止盲试】："
            "当前已多次受阻或换路线仍未打通。下一步先暂停重复试探，优先获取可靠依据："
            "1）检查可用 Skill（load_skill）或查阅项目/官方文档、公开网页（discover_tools('web') / read_webpage / 官方帮助）；"
            "2）核对具体报错、源码定义或环境前置条件后再制定新方案；"
            "3）若验证出可复用流程或专用处理函数，可用 discover_tools('extend') 沉淀为任务 Skill（create_task_skill）、修订低分用户 Skill（revise_user_skill）或构建沙箱动态工具。"
        )
    if verified_facts:
        lines.append("【已核实的阶段性事实——直接复用，不要重复查询已确认内容】：")
        for f in verified_facts[-6:]:
            lines.append(f"- [{f.get('source', '')}] {f.get('summary', '')}")
        if criteria:
            lines.append("请对照验收项仅补齐剩余信息缺口，满足后立即进入下一阶段或交付。")
    return "\n".join(lines)


def reconsider(rows, text):
    return bool(rows and rows[-1]["kind"] not in ("permission","uncertain") and
                re.search(r"无法完成|无法继续|不能完成|请自行|请手动|无法执行|cannot (?:complete|continue)|unable to", text, re.I)
                and not re.search("密码|验证码|登录|授权|审批|用户暂停|急停|接管",text))

def fresh_view(messages):
    from app.computer.context import payload
    last = messages[-1]
    if getattr(last,"name",None)!="mcp_desktop_observe" or last.status!="success":
        return False
    data = payload(last.content)
    return isinstance(data,dict) and bool(data.get("frame") and any(
        data.get(k) for k in ("controls","ocr","elements","vision")))
