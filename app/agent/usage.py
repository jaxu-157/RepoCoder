"""Record calls separately from the checkpoint's executor budget."""
import logging
import os
import sqlite3
import time
from contextvars import ContextVar

import httpx
from openai import APIStatusError, APITimeoutError

from app.persistence.coordination import connection

current_run = ContextVar("repocoder_run", default=None)


class ModelRequestTimeout(RuntimeError):
    """Only a request to the model timed out, never replay side effects."""


def invoke(model, messages, purpose, *, run_id=None):
    started = time.monotonic()
    result = None
    status = "failed"
    try:
        result = model.invoke(messages)
        status = "ok" if result is not None else "failed"
        return result
    except (APITimeoutError, httpx.TimeoutException, TimeoutError, APIStatusError, httpx.HTTPStatusError) as exc:
        if isinstance(exc, (APIStatusError, httpx.HTTPStatusError)) and exc.response.status_code not in (408, 504):
            raise
        status = "timed_out"
        raise ModelRequestTimeout("模型请求超时，请稍后重试。") from exc
    finally:
        identifier = run_id or current_run.get()
        if identifier is not None:
            usage = getattr(result, "usage_metadata", None) or {}
            if not isinstance(usage, dict):
                usage = {}
            details = usage.get("input_token_details") or {}
            cached = details.get("cache_read") if isinstance(details, dict) else None
            try:
                with connection() as conn:
                    conn.execute("""INSERT INTO model_calls(run_id,purpose,model,input_tokens,
                        output_tokens,cached_tokens,duration_ms,status) VALUES(?,?,?,?,?,?,?,?)""",
                        (identifier, purpose, os.getenv("REPOCODER_MODEL"), usage.get("input_tokens"),
                         usage.get("output_tokens"), cached,
                         round(1000*(time.monotonic()-started)), status))
            except sqlite3.Error:
                logging.exception("模型用量记录失败")
