"""Bounded progress checks derived from checkpointed messages, per executing agent."""
from dataclasses import dataclass
import re

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent.workflow.evidence import COMMANDS, POLLING, WRITES, decoded, digest, observe
from app.persistence.trace import extract_tool_calls


@dataclass(frozen=True)
class Diagnosis:
    advice: str = ""
    repeats: int = 0
    stop_actions: tuple[str, ...] = ()
    consumption: bool = False
    pause: bool = False

    def blocks(self, calls):
        return any(action(c["name"], c["args"]) in self.stop_actions for c in calls)


def action(name, args):
    if name.startswith("mcp_desktop_"):
        args = {k: v for k, v in args.items() if k != "frame"}
    if name in COMMANDS:
        args = {k: args.get(k) for k in ("argv", "cwd", "readonly", "host_access", "timeout_seconds")}
    if name.endswith("_browser_snapshot"):
        args = {}  # Depth and output path don't change the active page.
    return digest([name, args])


# Twelve normal batches including six parallel tool replies per batch.
HISTORY_MESSAGES = 96
WARN_BATCHES = 8
PAUSE_BATCHES = 12


def _batches(messages):
    # A new instruction starts a new window. Never mix concurrent siblings or
    # count six identical calls in one model response as six failed attempts.
    groups = []
    end = len(messages)
    for i in range(end - 1, max(-1, end - HISTORY_MESSAGES - 1), -1):
        item = messages[i]
        if isinstance(item, ToolMessage) and item.additional_kwargs.get("source_changes"):
            break
        if isinstance(item, HumanMessage):
            break
        if isinstance(item, AIMessage):
            if item.tool_calls:
                records = extract_tool_calls(messages[i:end])
                if records:
                    groups.append(records)
                    if len(groups) == PAUSE_BATCHES:
                        break
            end = i
    return reversed(groups)


def _step(record):
    name, args = record["tool_name"], record["arguments"]
    obs = observe(record)
    if name in POLLING or obs.outcome in ("pending", "cancelled"):
        return None
    key = action(name, args)
    failed = obs.outcome not in ("ok", "completed")
    if not failed and (name in WRITES or name in {"mcp_desktop_act", "mcp_desktop_react"}
                       or name.endswith(("_browser_click", "_browser_type"))):
        return None
    if obs.kind == "browser":
        # The MCP server rotates artifact paths and block ids on every navigation.
        text = re.sub(r"(?:page|console)-[\dTZ.-]+\.(?:yml|log)|\[ref=e\d+\]|Snapshot r\d+",
                      "", obs.text)
        result = obs.url if name.endswith("_browser_navigate") and obs.url else text
    else:
        result = obs.text
    return (key, digest([obs.outcome, obs.exit_code, result]), name, obs.outcome, failed)


# Count model batches, not tokens or individual calls. Only apply hard stops
# to failed work and known exploration tools with no new observable evidence.
EXPLORATION = {"discover_tools", "read_file", "read_text", "list_files", "files", "search_text", "search",
               "code_map", "code_search", "code_symbol", "code_lsp", "read_artifact",
               "search_reference_text", "read_reference_file", "list_reference_files"}


def _consumption(batches):
    seen = set()
    yields = []
    for batch in batches:
        fresh = False
        for rec in batch:
            name = rec["tool_name"]
            obs = observe(rec)
            if name in POLLING or obs.outcome in ("pending", "cancelled"):
                break
            if obs.outcome not in ("ok", "completed"):
                continue
            if name not in EXPLORATION and not name.endswith("_browser_snapshot"):
                # Writes, completed commands, plan updates and unknown successful
                # integrations may all represent progress.
                break
            body = obs.text.strip()
            if body in ("", "[]", "{}", "null"):
                continue
            if name == "code_search":
                data = decoded(rec["result"])
                if isinstance(data, dict) and isinstance(data.get("results"), list):
                    # Latency, ranking and order can vary for the same snippets.
                    keys = {digest([name, hit.get("path"), hit.get("start"), hit.get("text")])
                            for hit in data["results"] if isinstance(hit, dict)}
                    fresh |= bool(keys - seen)
                    seen.update(keys)
                    continue
            key = _step(rec)[1] if name.endswith("_browser_snapshot") else digest([name, body])
            fresh |= key not in seen
            seen.add(key)
        else:
            yields.append(fresh)
            continue
        seen.clear()
        yields.clear()

    count = len(yields)
    if count < WARN_BATCHES:
        return Diagnosis()
    low = count - sum(yields)
    if low >= count - 2 and not any(yields[-2:]):
        advice = (f"最近 {count} 批工具中有 {low} 批失败、返回空结果或未提供新内容。"
                  "立即调整剩余计划，停止低产出检索，改用独立来源或已有证据推进；仅确需用户信息才询问。")
        return Diagnosis(advice, consumption=True, pause=count >= PAUSE_BATCHES)
    if count >= PAUSE_BATCHES:
        return Diagnosis(f"已连续探索 {count} 批。请归纳与目标相关的证据，"
                         "判断能否交付或进入下一步，避免无目的扩大搜索。", consumption=True)
    return Diagnosis()


def diagnose(messages):
    if not messages or not isinstance(messages[-1], ToolMessage):
        return Diagnosis()
    batches = list(_batches(messages))
    consumption = _consumption(batches) if len(batches) >= WARN_BATCHES else Diagnosis()
    if consumption.pause:
        return consumption
    history = []
    for batch in batches:
        items = [_step(r) for r in batch if r["tool_name"] != "update_plan"]
        if None in items:
            history.clear()
        elif items:
            history.append(tuple(sorted(items)))
    for width in range(1, min(4, len(history) // 2) + 1):
        pattern = history[-width:]
        times = 1
        while history[-width*(times+1):-width*times] == pattern:
            times += 1
        steps = [s for group in pattern for s in group]
        failures = [s for s in steps if s[-1]]
        if times < (2 if failures else 3):
            continue
        names = " → ".join("+".join(s[2] for s in group) for group in pattern)
        advice = f"最近 {names[:180]} 已重复 {times} 次，结果未变化。"
        if any(s[3] == "blank" for s in steps):
            advice += "快照仍为 about:blank。检查目标地址和浏览器会话是否保留，不能据此声称已读到页面。"
        elif any(s[3] in ("unknown", "launch_error") for s in failures):
            advice += "没有可靠的退出结果，先核对可执行文件路径、环境和已有产物，不要推断超时。"
        elif failures:
            advice += "先检查失败原因及已产生的副作用。"
        advice += "停止原样重试，换一种验证或修复方法。无安全替代方案时说明阻塞和未完成项。"
        # Permit a new strategy, but stop another identical failing cycle.
        blocked = tuple(s[0] for s in pattern[0]) if failures and times >= 3 else ()
        return Diagnosis(advice + consumption.advice, times, blocked, consumption.consumption)
    if consumption.advice:
        return consumption
    # Varying arguments can mask a stalled strategy (e.g. different pwsh
    # scripts when pwsh itself won't launch). Advise early before the longer consumption window.
    tail = history[-4:]
    if len(tail) == 4 and all(all(s[-1] for s in group) for group in tail):
        return Diagnosis("连续四批工具均未取得有效结果。先核对共同的环境、路径或会话问题，"
                         "改用可验证的替代方案；若无法继续，请报告阻塞。")
    return Diagnosis()
