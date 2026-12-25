"""Record calls separately from the checkpoint's executor budget."""

import logging
import sqlite3
import time
from contextvars import ContextVar

import httpx
from openai import APIStatusError, APITimeoutError

from app.agent.model import ModelBinding
from app.agent.profiles import for_run
from app.persistence.coordination import connection

current_run = ContextVar("repocoder_run", default=None)
logger = logging.getLogger(__name__)


class ModelRequestTimeout(RuntimeError):
    """Only a request to the model timed out, never replay side effects."""


def input_limit(model, purpose, fallback, *, run_id=None):
    identifier = run_id or current_run.get()
    if identifier is None or not isinstance(model, ModelBinding):
        return fallback
    return for_run(identifier, purpose).window * 85 // 100


def invoke(model, messages, purpose, *, run_id=None):
    started = time.monotonic()
    result = None
    profile = None
    identifier = run_id or current_run.get()
    status = "failed"
    try:
        if isinstance(model, ModelBinding):
            profile = for_run(identifier, purpose)
            result = model.request(profile, messages)
            answer = model.parse(result)
        else:
            result = answer = model.invoke(messages)
        status = "ok" if answer is not None else "failed"
        return answer
    except (
        APITimeoutError,
        httpx.TimeoutException,
        TimeoutError,
        APIStatusError,
        httpx.HTTPStatusError,
    ) as exc:
        if isinstance(
            exc, (APIStatusError, httpx.HTTPStatusError)
        ) and exc.response.status_code not in (408, 504):
            raise
        status = "timed_out"
        raise ModelRequestTimeout("模型请求超时，请稍后重试。") from exc
    finally:
        if identifier is not None:
            usage = getattr(result, "usage_metadata", None) or {}
            if not isinstance(usage, dict):
                usage = {}
            details = usage.get("input_token_details") or {}
            cached = details.get("cache_read") if isinstance(details, dict) else None
            metadata = getattr(result, "response_metadata", None)
            metadata = metadata if isinstance(metadata, dict) else {}
            raw = metadata.get("token_usage") or {}
            if cached is None:
                cached = raw.get("prompt_cache_hit_tokens")
            reasoning = (usage.get("output_token_details") or {}).get("reasoning")
            inputs, outputs = usage.get("input_tokens"), usage.get("output_tokens")
            cost = profile.cost(inputs, outputs, cached) if profile else None
            try:
                with connection() as conn:
                    conn.execute(
                        """INSERT INTO model_calls(run_id,purpose,model,input_tokens,
                        output_tokens,cached_tokens,duration_ms,status,provider,mode,reasoning_tokens,
                        cost_cny,served_model) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            identifier,
                            purpose,
                            profile.model if profile else None,
                            inputs,
                            outputs,
                            cached,
                            round(1000 * (time.monotonic() - started)),
                            status,
                            profile.provider if profile else None,
                            profile.mode if profile else None,
                            reasoning,
                            cost,
                            metadata.get("model_name"),
                        ),
                    )
            except sqlite3.Error:
                logger.exception("模型用量记录失败")
