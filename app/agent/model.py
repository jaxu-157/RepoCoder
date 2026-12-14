import os
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from langchain_openai import ChatOpenAI
from app.config import positive_int_env

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
load_dotenv(PROJECT_ROOT / ".env")


def create_model(*, timeout: int | None = None,
                 max_retries: int = 2) -> ChatOpenAI:
    base_url = os.environ["REPOCODER_BASE_URL"]
    options = {
        "model": os.environ["REPOCODER_MODEL"],
        "api_key": os.environ["REPOCODER_API_KEY"],
        "base_url": base_url,
        "timeout": timeout if timeout is not None else positive_int_env("REPOCODER_MODEL_TIMEOUT_SECONDS", 600),
        "max_retries": max_retries,
    }
    if urlparse(base_url).hostname == "api.deepseek.com":
        # ChatOpenAI does not replay DeepSeek reasoning_content in tool histories.
        options["extra_body"] = {"thinking": {"type": "disabled"}}
    return ChatOpenAI(**options)
