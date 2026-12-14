"""Validate model tool batches and rebuild a safe outbound history without replaying tools."""
import json
import re
from langchain_core.messages import AIMessage, ToolMessage


def _valid(call):
    return (isinstance(call.get("id"), str) and bool(call["id"].strip())
            and isinstance(call.get("name"), str) and bool(call["name"].strip())
            and isinstance(call.get("args"), dict))


def batch_error(message):
    """Fail the whole fresh batch before approval. Never guess missing arguments."""
    invalid = getattr(message, "invalid_tool_calls", ())
    calls = message.tool_calls
    if invalid:
        call = invalid[0]
        detail = "参数必须是完整的 JSON 对象"
        try:
            json.loads(call.get("args") or "")
        except json.JSONDecodeError as exc:
            detail = f"参数 JSON 第 {exc.lineno} 行第 {exc.colno} 列有误（{exc.msg}）"
            if exc.msg == "Expecting ':' delimiter":
                key = re.search(r'"([A-Za-z_][A-Za-z0-9_]{0,63})"\s*$', exc.doc[:exc.pos])
                if key:
                    detail += f"，字段 {key[1]} 缺少值"
        except TypeError:
            pass
        return f"{str(call.get('name') or '未知工具')[:80]} 的{detail}"
    if any(not _valid(c) for c in calls) or len({c["id"] for c in calls}) != len(calls):
        return "工具名、参数或调用编号缺失，或同批编号重复"
    raw = message.additional_kwargs.get("tool_calls")
    if raw and (not isinstance(raw, list) or len(raw) != len(calls)):
        return "原始调用与解析出的工具数量不一致"
    if message.additional_kwargs.get("function_call") or (
            not calls and message.response_metadata.get("finish_reason") in ("tool_calls", "function_call")):
        return "未能解析工具调用"
    return ""


def retry_notice(error):
    return AIMessage(content=(
        f"工具调用格式错误，{error}。本批操作均未执行。"
        "请重新生成完整的工具调用，每个参数都要有值，可省略可选字段。"
        "请勿重做之前已成功的操作。"
    ))


def paired_history(messages):
    """Only for model requests. Never mutate checkpoint data or fabricate success."""
    result = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        i += 1
        if isinstance(msg, ToolMessage):
            continue  # orphan or duplicate result
        if not isinstance(msg, AIMessage):
            result.append(msg)
            continue
        problem = batch_error(msg)
        if not msg.tool_calls and not problem:
            result.append(msg)
            continue
        calls = {}
        for call in msg.tool_calls:
            if _valid(call):
                calls.setdefault(call["id"], call)
        replies = {}
        while i < len(messages) and isinstance(messages[i], ToolMessage):
            reply = messages[i]
            i += 1
            if reply.tool_call_id in calls:
                replies.setdefault(reply.tool_call_id, reply)
        if problem:
            # Strip provider-specific copies too. Keep only parsed calls with
            # stable IDs, including the valid part of a historical mixed batch.
            note = f"历史工具调用格式错误，{problem}。无效调用未执行。根据本轮要求核对结果后再决定是否补做。"
            content = [*msg.content, note] if isinstance(msg.content, list) else f"{msg.content}\n{note}"
            msg = AIMessage(content=content, tool_calls=list(calls.values()))
        result.append(msg)
        for call_id in calls:
            result.append(replies.get(call_id) or ToolMessage(
                content="工具结果缺失，执行情况未知。先核实现状，不要直接重放。",
                tool_call_id=call_id, status="error"))
    return result
