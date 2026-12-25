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
COMPACT_AT_TOKENS = CONTEXT_WINDOW_TOKENS * 75 // 100
KEEP_RECENT_TOKENS = CONTEXT_WINDOW_TOKENS * 20 // 100
MAX_MODEL_INPUT_TOKENS = CONTEXT_WINDOW_TOKENS * 85 // 100
MAX_TOOL_RESULT_CHARS = 16_000
READ_FILE_RESULT_CHARS = 24_000


def _estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    total = len(text)
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii = total - ascii_chars
    # English/code averages ~3.5-4 chars/token; CJK averages ~1.5 chars/token.
    return max(1, int(ascii_chars / 3.5 + non_ascii / 1.5))


def _message_text(message: BaseMessage) -> str:
    content = message.content
    if isinstance(content, str):
        parts = [content]
    else:
        parts = [str(content)]
    tool_calls = getattr(message, "tool_calls", None)
    if tool_calls:
        parts.append(str(tool_calls))
    return "\n".join(parts)


def estimated_tokens(messages: list[BaseMessage], tools=None) -> int:
    # Vendor replay fields are sent outside the standard chat message body.
    replay = sum(
        _estimate_text_tokens((m.additional_kwargs.get("provider_replay") or {}).get("value", ""))
        for m in messages
    )
    body = sum(_estimate_text_tokens(_message_text(m)) + 4 for m in messages)
    tool_tokens = _estimate_text_tokens(str(tools)) if tools else 0
    return replay + body + tool_tokens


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
    version_cache = {}
    # Only condense historical observations. The current frame always retains its controls.
    from app.computer.context import payload
    import json
    latest_read_idx: dict[tuple, int] = {}
    for idx, msg in enumerate(messages):
        if (isinstance(msg, ToolMessage) and msg.name in ("read_file", "read_text")
                and msg.status == "success"):
            text = str(msg.content)
            if text.startswith("# "):
                header = text.split("\n", 1)[0]
                ver_key = tuple(sorted((msg.additional_kwargs.get("versions") or {}).items()))
                latest_read_idx[(msg.name, header, ver_key)] = idx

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
            if (message.name in ("read_file", "read_text") and message.status == "success"
                    and content.startswith("# ")):
                header = content.split("\n", 1)[0]
                ver_key = tuple(sorted((meta.get("versions") or {}).items()))
                if latest_read_idx.get((message.name, header, ver_key), index) > index:
                    content = f"[重复读取已折叠：{header}，请见后续最新读取]"
                    message = message.model_copy(update={"content": content})
            if root and (meta.get("versions") or meta.get("source_revision")):
                from app.agent.context.artifacts import stale, source_revision
                if meta.get("source_revision") and revision is None:
                    revision = source_revision(root)
                changed = stale(message, root, revision, version_cache)
                if changed:
                    if message.name in ("read_file", "read_text") and index >= len(messages) - 16:
                        notice = f"[注意：文件旧版本已失效（{changed[:4]}），以下片段仅供参考，编辑该区域前请重新读取最新行]\n"
                        if len(content) > 12000:
                            content = content[:6000] + "\n[旧片段中间已省略]\n" + content[-6000:]
                        content = notice + content
                    elif message.name in ("code_search", "code_symbol", "code_map") and index >= len(messages) - 16:
                        notice = f"[注意：以下检索结果中部分文件已修改（{changed[:4]}），编辑这些文件前请重新读取最新行]\n"
                        if len(content) > 12000:
                            content = content[:6000] + "\n[旧检索结果中间已省略]\n" + content[-6000:]
                        content = notice + content
                    else:
                        content = f"旧文件版本已失效，请重新读取：{changed[:8]}"
                    message = message.model_copy(update={"content":content})
            budget = limit or MAX_TOOL_RESULT_CHARS
            if message.name in ("read_file", "read_text") and limit is None:
                budget = READ_FILE_RESULT_CHARS if index >= len(messages) - 16 else 4000
            if message.name=="mcp_desktop_observe":
                ref = None
                if messages and latest is not None and latest.tool_call_id==message.tool_call_id:
                    budget = max(budget,6500)
            if ref and message.name not in ("read_file", "read_text"):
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
    compact_at = COMPACT_AT_TOKENS if input_limit is None else input_limit * 75 // 85
    keep = KEEP_RECENT_TOKENS if input_limit is None else input_limit * 20 // 85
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
