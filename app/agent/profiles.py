"""Server-side model profiles. Only opaque profile IDs and modes reach the GUI."""

import hashlib
import math
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

from app.config import positive_int_env

try:
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
except PermissionError:
    pass

ENDPOINTS = {
    "deepseek": "https://api.deepseek.com",
    "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "openai": "https://api.openai.com/v1",
}
MODES = {
    "deepseek": ("off", "low", "high", "max"),
    "qwen": ("auto", "off", "on"),
    "openai": ("auto", "off", "minimal", "low", "medium", "high", "xhigh"),
    "compatible": ("auto",),
}
ROLES = ("summary", "review", "subagent", "approval", "supervisor", "discussion")


@dataclass(frozen=True)
class Profile:
    name: str
    provider: str
    model: str
    endpoint: str
    key: str = field(repr=False)
    mode: str
    prices: tuple[float, ...] = ()
    window: int = 32768

    @property
    def uid(self):
        # Changing the model or endpoint must not redirect a saved task silently.
        identity = f"{self.provider}\n{self.endpoint}\n{self.model}"
        return self.name + "-" + hashlib.sha256(identity.encode()).hexdigest()[:12]

    @property
    def selection(self):
        return f"{self.uid}:{self.mode}"

    @property
    def modes(self):
        if self.provider == "openai":
            if self.model.startswith(("gpt-4", "gpt-3.5")):
                return ("auto",)
            if self.model.startswith("gpt-5.4-mini"):
                return ("auto", "off", "low", "medium", "high", "xhigh")
        return MODES[self.provider]

    def with_mode(self, mode):
        if mode not in self.modes:
            raise ValueError(
                f"{self.name} 不支持该推理设置，可选 {', '.join(self.modes)}"
            )
        return replace(self, mode=mode)

    def cost(self, inputs, outputs, cached):
        if not self.prices or inputs is None or outputs is None:
            return None
        price_in, price_out, price_cache = self.prices
        if cached is None and price_cache != price_in:
            return None
        hits = cached or 0
        if not 0 <= hits <= inputs:
            return None
        return (
            (inputs - hits) * price_in + hits * price_cache + outputs * price_out
        ) / 1_000_000


def _profile(name):
    prefix = "REPOCODER_" + ("" if name == "default" else name.upper() + "_")

    def read(key, fallback=""):
        return os.getenv(prefix + key, "").strip() or fallback

    endpoint = read("BASE_URL").rstrip("/")
    host = urlparse(endpoint).hostname
    inferred = next(
        (k for k, v in ENDPOINTS.items() if urlparse(v).hostname == host), "compatible"
    )
    if host and host.startswith("dashscope-") and host.endswith(".aliyuncs.com"):
        inferred = "qwen"
    provider = read("PROVIDER", name if name in ENDPOINTS else inferred).lower()
    if provider not in MODES:
        raise ValueError(f"{prefix}PROVIDER 无效")
    endpoint = endpoint or ENDPOINTS.get(provider, "")
    model, key = read("MODEL"), read("API_KEY")
    if not key or not model or not endpoint:
        raise ValueError(f"请检查 {prefix}MODEL、{prefix}API_KEY 和服务地址")
    url = urlparse(endpoint)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username
        or url.query
        or url.fragment
    ):
        raise ValueError(f"{prefix}BASE_URL 应为 API 根地址")
    switch = read("THINKING", "auto").lower()
    effort = read("REASONING_EFFORT").lower()
    if switch in ("0", "false", "disabled", "off"):
        mode = "off"
    elif switch in ("1", "true", "enabled", "on"):
        mode = effort or {"deepseek": "high", "openai": "medium"}.get(provider, "on")
    elif switch == "auto":
        mode = effort or MODES[provider][0]
    else:
        raise ValueError(f"{prefix}THINKING 应为 true、false 或 auto")
    prices = ()
    if read("PRICES"):
        try:
            prices = tuple(float(p) for p in read("PRICES").split(","))
            if len(prices) != 3 or any(not math.isfinite(v) or v < 0 for v in prices):
                raise ValueError
        except ValueError:
            raise ValueError(
                f"{prefix}PRICES 应为每百万 Token 的输入、输出、缓存输入三项非负单价"
            ) from None
    common = positive_int_env("REPOCODER_CONTEXT_WINDOW_TOKENS", 32768)
    window = positive_int_env(prefix + "CONTEXT_WINDOW_TOKENS", common)
    return Profile(
        name, provider, model, endpoint, key, mode, prices, window
    ).with_mode(mode)


def profiles():
    names = ["default"] if os.getenv("REPOCODER_MODEL", "").strip() else []
    for name in os.getenv("REPOCODER_PROFILES", "").lower().split(","):
        name = name.strip()
        if not name:
            continue
        if not re.fullmatch("[a-z][a-z0-9_]{0,31}", name) or name in {
            "vision",
            "embedding",
            "default",
        }:
            raise ValueError("REPOCODER_PROFILES 包含无效的配置名")
        names.append(name)
    return [_profile(n) for n in dict.fromkeys(names)]


def resolve(selection="", purpose="execution", *, available=None):
    items = profiles() if available is None else available
    if not items:
        raise ValueError("请先在 .env 中配置模型和 API 密钥")
    role = (
        os.getenv(f"REPOCODER_{purpose.upper()}_PROFILE", "").strip()
        if purpose in ROLES
        else ""
    )
    spec = (
        role or selection or os.getenv("REPOCODER_PROFILE", "").strip() or items[0].name
    )
    name, _, mode = spec.partition(":")
    for item in items:
        if name in (item.name, item.uid):
            return item.with_mode(mode) if mode else item
    raise ValueError(f"{purpose} 的模型配置已变更或不可用，请重新选择")


def catalog():
    items = profiles()
    if not items:
        return {"models": [], "default": "", "roles": {}}
    default = resolve(available=items)
    return {
        "models": [
            {
                "id": p.uid,
                "provider": p.provider,
                "model": p.model,
                "name": p.name,
                "modes": p.modes,
                "mode": p.mode,
                "window": p.window,
            }
            for p in items
        ],
        "default": default.selection,
        "roles": {
            r: resolve(purpose=r, available=items).selection
            for r in ROLES
            if os.getenv(f"REPOCODER_{r.upper()}_PROFILE", "").strip()
        },
    }


def for_run(run_id, purpose):
    from app.persistence.coordination import rows

    if run_id is None:
        return resolve(purpose=purpose)
    result = rows("SELECT model_profile FROM runs WHERE id=?", run_id)
    if not result:
        raise ValueError("执行记录不存在，无法确认使用的模型")
    return resolve(result[0]["model_profile"], purpose)
