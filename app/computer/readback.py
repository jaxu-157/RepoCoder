"""Bound repeated desktop inspections and compare observations, never planned inputs."""
import re


def chord(keys):
    aliases = {"escape":"esc", "control":"ctrl", "return":"enter", "del":"delete"}
    parts = [s.strip().lower() for key in keys for s in key.split("+")]
    if not parts or len(parts)>6 or not all(parts):
        raise ValueError("组合键格式错误，例如 keys=['ctrl','a']")
    return [aliases.get(key, key) for key in parts]


def compare_lines(items, expected):
    """Ordered OCR comparison. Ignore only horizontal spacing, not digits or punctuation."""
    if not 1 <= len(expected) <= 40 or any(not s.strip() or len(s)>300 for s in expected):
        raise ValueError("需 1–40 个非空短行")
    def normalize(text):
        return re.sub(r"[ \t\u3000]", "", text)
    ordered = sorted(items, key=lambda w:(w["center"][1],w["center"][0]))
    # A physical OCR line may contain several cells. Never split digits or operators.
    tokens = []
    for item in ordered:
        if item.get("score",0)<.9:
            continue
        line = normalize(item["text"])
        cells = [s for s in re.split(r"[|｜│┃]",line) if s]
        tokens.append((line,cells))
    row = column = 0
    matched, missing = [], []
    for number, line in enumerate(expected,1):
        want = normalize(line)
        for i in range(row,len(tokens)):
            raw,cells = tokens[i]
            start = column if i==row else 0
            if not start and raw==want:
                row,column = i+1,0
                break
            if want in cells[start:]:
                row,column = i,cells.index(want,start)+1
                break
        else:
            missing.append(number)
            continue
        matched.append(number)
    return {"matched":matched,"unconfirmed":missing, "spacing_checked":False}


def repeated_readback(messages):
    """Limit only consecutive re-inspections after input in this turn."""
    from langchain_core.messages import AIMessage, HumanMessage
    regions = []
    for msg in reversed(messages):
        if isinstance(msg, HumanMessage):
            break
        if not isinstance(msg, AIMessage) or not msg.tool_calls:
            continue
        if len(msg.tool_calls)!=1:
            break
        call = msg.tool_calls[0]
        if call["name"] in ("read_artifact","update_plan"):
            continue
        if call["name"]=="mcp_desktop_act":
            return len(regions)>=4 and len(set(regions))<=2
        if call["name"]!="mcp_desktop_observe":
            break
        args = call["args"]
        if args.get("incremental") or args.get("mode")=="geometry":
            break
        regions.append(str(args.get("region")))
    return False

def stalled(messages, *, after_index: int = 0):
    """New frame IDs alone are not progress. Respect recovery_watermark to avoid re-triggering."""
    from langchain_core.messages import ToolMessage, HumanMessage
    failures = observations = 0
    window = messages[max(0, after_index):]
    for m in reversed(window):
        if isinstance(m, HumanMessage):
            break
        if not isinstance(m, ToolMessage):
            continue
        if m.name == "mcp_desktop_act":
            if m.status == "success":
                break
            failures += 1
        elif m.name == "mcp_desktop_observe":
            observations += 1
        elif m.name in ("mcp_desktop_controller", "mcp_desktop_react"):
            break
    if failures >= 5 or (failures >= 2 and observations >= 12):
        return 2
    return int(failures >= 2 or observations >= 6)


ADVICE = "当前桌面操作未推进。先查 guide 或获准的帮助，核实弹窗、焦点和实际结果，换定位方式或更换解决路线，切勿反复翻旧 artifact。"
STOP = "已暂停反复失败的桌面操作。请核对当前窗口和已生效内容，尚未通过验收。"
