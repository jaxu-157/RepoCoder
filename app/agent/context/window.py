"""Keep model requests bounded without deleting the task's recorded history."""

import os
from pathlib import Path

from dotenv import load_dotenv
from langchain_core.messages import BaseMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately


load_dotenv(Path(__file__).resolve().parent.parent.parent.parent / ".env")

# Set this to the context window of the model configured in .env.
CONTEXT_WINDOW_TOKENS = int(os.getenv("REPOCODER_CONTEXT_WINDOW_TOKENS", "32768"))
if CONTEXT_WINDOW_TOKENS <= 0:
    raise ValueError("REPOCODER_CONTEXT_WINDOW_TOKENS 必须大于 0")

# Approximate counting leaves room for the system prompt, tools, and next answer.
COMPACT_AT_TOKENS = CONTEXT_WINDOW_TOKENS * 55 // 100
KEEP_RECENT_TOKENS = CONTEXT_WINDOW_TOKENS * 25 // 100
MAX_MODEL_INPUT_TOKENS = CONTEXT_WINDOW_TOKENS * 80 // 100
MAX_TOOL_RESULT_CHARS = 12_000


def estimated_tokens(messages: list[BaseMessage], tools=None) -> int:
    # Vendor replay fields are sent outside the standard chat message body.
    replay = sum(len((m.additional_kwargs.get("provider_replay") or {}).get("value",""))
                 for m in messages)
    return (replay + 1) // 2 + count_tokens_approximately(
        messages, tools=tools, chars_per_token=2.0
    )


def model_view(messages: list[BaseMessage], root=None, limit=None) -> list[BaseMessage]:
    """Bound tool results in the request; leave the original messages intact."""
    from app.computer.context import request_text
    # Read-only help does not consume the controller's one-use observation.
    latest = None
    for i in range(len(messages)-1,-1,-1):
        m = messages[i]
        if m.type=="human":
            break
        if not isinstance(m,ToolMessage) or not (m.name or "").startswith("mcp_desktop_"):
            continue
        if m.name=="mcp_desktop_window" and m.status=="success" and i:
            calls = getattr(messages[i-1],"tool_calls",[])
            if len(calls)==1 and calls[0]["id"]==m.tool_call_id and calls[0]["name"]==m.name and (
                    calls[0]["args"].get("action") in ("manual","search_help","guide")):
                continue
        latest = m
        break
    result = []
    revision = None
    # Only condense historical observations. The current frame always retains its controls.
    from app.computer.context import payload
    import json
    seen_views = {}
    for index,message in enumerate(messages):
        if isinstance(message, ToolMessage):
            desktop = request_text(message, latest)
            if (message.name=="mcp_desktop_observe" and message.status=="success"
                    and message is not latest and index < len(messages)-6):
                data = payload(message.content)
                if isinstance(data,dict) and data.get("frame") and data.get("hwnd"):
                    key = (data["hwnd"],str(data.get("origin")),str(data.get("size")))
                    visible = tuple(dict.fromkeys(str(r.get("text") or r.get("name"))
                                    for k in ("controls","ocr") for r in data.get(k,[]) if isinstance(r,dict)
                                    and (r.get("name") or r.get("text"))))
                    prior = seen_views.get(key)
                    if visible and not any(data.get(k) for k in ("readback","vision","delta","detail_vision","pixels")):
                        if prior is not None:
                            added = [s for s in visible if s not in prior]
                            removed = [s for s in prior if s not in visible]
                            delta = json.dumps({"旧观察文字差异，仅供参考":key[0],"新增":added,"消失":removed},ensure_ascii=False)
                            if len(delta)<len(desktop):
                                desktop = delta
                        seen_views[key] = set(visible)
            if desktop is not None:
                message = message.model_copy(update={"content": desktop})
            content = str(message.content)
            meta = message.additional_kwargs
            ref = meta.get("artifact_id")
            if root and (meta.get("versions") or meta.get("source_revision")):
                from app.agent.context.artifacts import stale, source_revision
                if meta.get("source_revision") and revision is None:
                    revision = source_revision(root)
                changed = stale(message,root,revision)
                if changed:
                    content = f"旧文件版本已失效，请重新读取：{changed[:8]}"
                    message = message.model_copy(update={"content":content})
            budget = limit or MAX_TOOL_RESULT_CHARS
            if message.name=="mcp_desktop_observe":
                ref = None
                if messages and latest is not None and latest.tool_call_id==message.tool_call_id:
                    budget = max(budget,6500)
            if ref:
                budget = min(budget,4000)
            if len(content) > budget:
                half = budget // 2
                hint = (f"read_artifact({ref}) 可按行或关键词读取。{meta.get('highlights',[])}"
                        if ref else "可缩小范围重新读取")
                content = (
                    content[:half]
                    + f"\n[工具结果中间已省略，原文共 {len(content)} 字符；{hint}]\n"
                    + content[-half:]
                )
                message = message.model_copy(update={"content": content})
        result.append(message)
    return result


def choose_compaction_boundary(
    messages: list[BaseMessage],
    summarized_count: int,
    summary: str = "",
    *,
    force: bool = False,
    input_limit: int | None = None,
) -> int:
    """Return the first message to retain, or summarized_count if no work is needed."""
    if not 0 <= summarized_count <= len(messages):
        raise ValueError("摘要位置不在消息范围内")

    recent = model_view(messages[summarized_count:])
    summary_tokens = estimated_tokens([SystemMessage(content=summary)]) if summary else 0
    compact_at = COMPACT_AT_TOKENS if input_limit is None else input_limit * 55 // 80
    keep = KEEP_RECENT_TOKENS if input_limit is None else input_limit * 25 // 80
    if not force and estimated_tokens(recent) + summary_tokens <= compact_at:
        return summarized_count

    cut = len(messages)
    kept_tokens = 0
    while cut > summarized_count and kept_tokens < keep:
        cut -= 1
        kept_tokens += estimated_tokens(model_view([messages[cut]]))

    # A retained ToolMessage must still have its preceding AI tool call.
    while cut > summarized_count and isinstance(messages[cut], ToolMessage):
        cut -= 1

    # A large tool-call batch can make the desired recent tail reach the old
    # boundary again. Advance past one complete batch instead of giving up.
    if cut == summarized_count:
        cut = next(
            (index for index in range(summarized_count + 1, len(messages))
             if not isinstance(messages[index], ToolMessage)),
            summarized_count,
        )

    return cut
