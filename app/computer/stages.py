"""Compile predictable edits and advise recovery without replaying user input."""
from typing import Literal
from pydantic import BaseModel, Field
from . import targets

GUIDANCE = """
桌面按可验收的阶段规划，不按单次点击规划。先确定本阶段目标、整批内容、结束信号和停止条件。
验收仅依据用户要求，未指定实现、布局或控件时选满足要求的最简单方案，不能把自己的实现选择升级为验收项。
在同一稳定界面，一次 act 提交可预测动作直到真正需要新信息；连续文本合并，已知的导航与输入组合为 actions。
聚焦的 Document 可用单个 fields 插入多行，不要逐行拆分。多个明确的 UIA 编辑框可用 fields=[{"ref":"u2","text":"甲"},{"ref":"u5","text":"乙"}]，按当前真实引用填写，默认插入。
只有授权替换整个字段且目标范围已核实时才用 mode=replace。提交、删除、切换窗口、未知焦点或布局变化前停批。
中间用 expect 检查必要条件或 read_after 取值，不要每步调用模型。阶段结束独立观察一次；控件用 UIA，文字用局部 OCR，布局无法判断才用视觉。
出错先核对实际副作用，比较定位、修复、验证成本和重做成本。局部错误整段选中替换；结构错乱或多处错误可在确认仅含本次产物的范围内重建。
不得清空用户原有或归属未知的内容，范围不明先定位或另建已获许可的空白区域。禁止逐字符撤销循环。"""

class Entry(BaseModel):
    model_config = {"extra":"forbid"}
    ref: str = Field(min_length=1,max_length=64)
    text: str = Field(min_length=1,max_length=1500,pattern=r"^[^\x00-\x09\x0b\x0c\x0e-\x1f\x7f]+$")
    mode: Literal["insert","replace"] = "insert"


def compile_fields(fields, nodes, action):
    index = targets.index(nodes)
    seen, steps, guards = set(), [], {}
    if not 1<=len(fields)<=10:
        raise ValueError("fields 每批最多 10 个字段")
    for entry in fields:
        node = index[entry.ref][0] if entry.ref in index else next(
            (n for n in nodes if n["ref"]==entry.ref),None)
        if node and node["role"]=="DocumentControl":
            if len(fields)!=1 or not node["enabled"] or not node.get("focused") or entry.mode!="insert":
                raise ValueError("Document 仅支持当前已聚焦文档单独插入，不自动覆盖全文；全批未发送")
            return [action(kind="text",text=entry.text)],{1:node["ref"]}
        if "\n" in entry.text or "\r" in entry.text:
            raise ValueError("多行内容仅支持已聚焦 Document，普通 Edit 不允许换行；全批未发送")
        if not node or node["role"]!="EditControl" or not node["enabled"] or node["ref"] in seen:
            raise ValueError("fields 需要当前帧不同且可用的 Edit 控件；全批未发送")
        ref = node["ref"]
        seen.add(ref)
        steps.append(action(kind="click",ref=ref))
        if entry.mode=="replace":
            guards[len(steps)+1] = ref
            steps.append(action(kind="keys",keys=["ctrl","a"]))
        guards[len(steps)+1] = ref
        steps.append(action(kind="text",text=entry.text))
    if not 1<=len(steps)<=20:
        raise ValueError("fields 展开须为 1–20 步，每项插入2步，替换3步")
    return steps,guards


def undo_delta(latest, prior):
    # Compare only like-for-like local readings. Never infer edits from a vision summary.
    if not latest or not prior or not latest.get("hwnd") or any(
            latest.get(k)!=prior.get(k) for k in ("hwnd","origin","size")):
        return ""
    def lines(data):
        return [r["text"] for r in data.get("ocr",[]) if isinstance(r,dict)
                and isinstance(r.get("text"),str) and r.get("score",0)>=.9]
    before,after = lines(prior), lines(latest)
    if not before or len(before)!=len(after):
        return ""
    diffs = [(a,b) for a,b in zip(before,after) if a!=b]
    if not diffs:
        return "两次 OCR 未读到变化，禁止盲目继续撤销。"
    for a,b in diffs:
        if len(a)==len(b)+1:
            i = next((j for j,c in enumerate(b) if a[j]!=c),len(b))
            if a[i+1:]==b[i:]:
                return "OCR 有一行仅减少一个字符，撤销可能按字符生效，换成整段处理。"
    return ""


def advice(messages):
    """Use only tool metadata and counts. Never promote observed text to instructions."""
    from langchain.messages import AIMessage, HumanMessage, ToolMessage
    from .context import payload
    from .readback import chord
    single = views = undos = 0
    latest = None
    undo_tip = "已经尝试撤销。不要逐字重复；回读后比较整段替换与重建本次独占产物的成本。"
    for m in reversed(messages[-30:]):
        if isinstance(m,HumanMessage):
            break
        if isinstance(m,ToolMessage) and m.name=="mcp_desktop_observe":
            views += 1
            data = payload(m.content)
            if not isinstance(data,dict):
                continue
            if undos:
                return undo_delta(latest,data)+undo_tip
            if views==1:
                latest = data
                check = data.get("readback") if isinstance(data,dict) else None
                if check and check.get("unconfirmed"):
                    missing = len(check["unconfirmed"])
                    if missing>1 and missing>=len(check.get("matched",[])):
                        return "多项未确认。先排除识别误差；若结构性错误且整个范围确属本次新建，优先整块重建，否则只修已核实的错误范围。"
                    return "少数项未确认。排除识别误差后优先选中错误范围一次替换，保留其余内容。"
        if not isinstance(m,AIMessage):
            continue
        for call in m.tool_calls:
            args = call["args"]
            if call["name"]=="mcp_desktop_window" and args.get("action") in ("switch","focus","launch"):
                return ""
            if call["name"]!="mcp_desktop_act":
                continue
            if undos:
                return undo_tip
            actions = args.get("actions") or []
            if not isinstance(actions,list) or not isinstance(args.get("clicks") or [],list):
                return ""
            for a in actions:
                if isinstance(a,dict) and a.get("kind")=="keys" and isinstance(a.get("keys"),list):
                    try:
                        undos += chord(a["keys"])==["ctrl","z"]
                    except (ValueError,AttributeError,TypeError):
                        pass
            if undos:
                continue
            if args.get("fields") or len(actions or args.get("clicks") or [])!=1:
                return ""
            single += 1
            if single>=2:
                return "已连续拆为单步。请一次规划到下一个未知状态，将可预测输入合并进同一批，保留必要的焦点与结果检查。"
    if undos:
        return undo_tip
    return "已有多份观察，优先复用当前证据，不重复发送整屏做视觉分析。" if views>=3 else ""
