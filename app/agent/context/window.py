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
    return count_tokens_approximately(
        messages, tools=tools, chars_per_token=2.0
    )


def model_view(messages: list[BaseMessage]) -> list[BaseMessage]:
    """Bound tool results in the request; leave the original messages intact."""
    result = []
    for message in messages:
        if isinstance(message, ToolMessage):
            content = str(message.content)
            if len(content) > MAX_TOOL_RESULT_CHARS:
                half = MAX_TOOL_RESULT_CHARS // 2
                content = (
                    content[:half]
                    + f"\n[工具结果中间已省略，原文共 {len(content)} 字符；可缩小范围重新读取]\n"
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
) -> int:
    """Return the first message to retain, or summarized_count if no work is needed."""
    if not 0 <= summarized_count <= len(messages):
        raise ValueError("摘要位置不在消息范围内")

    recent = model_view(messages[summarized_count:])
    summary_tokens = estimated_tokens([SystemMessage(content=summary)]) if summary else 0
    if not force and estimated_tokens(recent) + summary_tokens <= COMPACT_AT_TOKENS:
        return summarized_count

    cut = len(messages)
    kept_tokens = 0
    while cut > summarized_count and kept_tokens < KEEP_RECENT_TOKENS:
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
