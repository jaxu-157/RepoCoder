"""Late-bind a chat client to the current run, including detached workers."""

import json
from dataclasses import dataclass, replace
from functools import lru_cache

from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage, SystemMessage
from langchain_openai import ChatOpenAI
from pydantic import Field

from app.agent.profiles import Profile, resolve
from app.config import positive_int_env


class ProviderChat(ChatOpenAI):
    """Keep vendor extensions local to their originating model and endpoint."""

    replay_scope: str = Field(default="", exclude=True)

    def _create_chat_result(self, response, generation_info=None):
        result = super()._create_chat_result(response, generation_info)
        if self.replay_scope:
            data = (
                response
                if isinstance(response, dict)
                else response.model_dump(warnings=False)
            )
            for choice, generation in zip(
                data["choices"], result.generations, strict=True
            ):
                value = choice["message"].get("reasoning_content")
                if isinstance(value, str):
                    generation.message.additional_kwargs["provider_replay"] = {
                        "scope": self.replay_scope,
                        "value": value,
                    }
        return result

    def _get_request_payload(self, input_, *, stop=None, **kwargs):
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        source = self._convert_input(input_).to_messages()
        for original, wire in zip(source, payload["messages"], strict=True):
            if not isinstance(original, AIMessage):
                continue
            wire.pop("reasoning_content", None)
            if not self.replay_scope or not payload.get("tools"):
                continue
            saved = original.additional_kwargs.get("provider_replay") or {}
            if saved.get("scope") == self.replay_scope:
                wire["reasoning_content"] = saved["value"]
            elif self.replay_scope.startswith("deepseek/"):
                # Synthetic notices and old non-thinking turns have no provider data.
                wire["reasoning_content"] = ""
        return payload


@lru_cache(maxsize=16)
def client(profile: Profile, timeout: int, retries: int):
    mode = profile.mode
    extra = {}
    scope = ""
    if profile.provider == "deepseek":
        extra["thinking"] = {"type": "disabled" if mode == "off" else "enabled"}
        if mode != "off":
            extra["reasoning_effort"] = mode
            scope = "deepseek/" + profile.uid
    elif profile.provider == "qwen":
        if mode != "auto":
            extra["enable_thinking"] = mode == "on"
        if mode != "off":
            scope = "qwen/" + profile.uid
    elif profile.provider == "openai" and mode != "auto":
        extra["reasoning_effort"] = "none" if mode == "off" else mode
    return ProviderChat(
        model=profile.model,
        api_key=profile.key,
        base_url=profile.endpoint,
        timeout=timeout,
        max_retries=retries,
        use_responses_api=False,
        extra_body=extra or None,
        replay_scope=scope,
        disable_streaming=True,
    )


@dataclass(frozen=True)
class ModelBinding:
    request_timeout: int
    max_retries: int
    tools: tuple = ()
    schema: type | None = None

    def bind_tools(self, tools):
        return replace(self, tools=tuple(tools))

    def with_structured_output(self, schema, *, method):
        if method != "function_calling":
            raise ValueError("仅支持基于工具的结构化验收")
        return replace(self, schema=schema)

    def request(self, profile, messages):
        model = client(profile, self.request_timeout, self.max_retries)
        if self.schema:
            # Thinking providers can reject forced tool_choice. Request JSON
            # instead, validate locally and keep the raw response for usage.
            if profile.provider in {"deepseek", "qwen"} and profile.mode != "off":
                schema = json.dumps(self.schema.model_json_schema(), ensure_ascii=False)
                prompt = SystemMessage(
                    content="只输出符合以下 JSON Schema 的单个 JSON 对象。\n" + schema
                )
                return model.bind(response_format={"type": "json_object"}).invoke(
                    [prompt, *messages]
                )
            model = model.bind_tools([self.schema], tool_choice=self.schema.__name__)
        elif self.tools:
            model = model.bind_tools(list(self.tools))
        return model.invoke(messages)

    def parse(self, result):
        if not self.schema:
            return result
        if (
            len(result.tool_calls) == 1
            and result.tool_calls[0]["name"] == self.schema.__name__
        ):
            return self.schema.model_validate(result.tool_calls[0]["args"])
        if (
            result.invalid_tool_calls
            or result.tool_calls
            or not isinstance(result.content, str)
        ):
            raise OutputParserException("验收结果的工具调用格式不正确")
        return self.schema.model_validate_json(result.content)

    def invoke(self, messages):
        return self.parse(self.request(resolve(), messages))


def create_model(*, timeout: int | None = None, max_retries: int = 2) -> ModelBinding:
    return ModelBinding(
        timeout or positive_int_env("REPOCODER_MODEL_TIMEOUT_SECONDS", 600), max_retries
    )
