"""User-selected local execution permission mode."""

ASK = "ask"
FULL = "full"
MODES = {ASK, FULL}


def validate(mode: str) -> str:
    if mode not in MODES:
        raise ValueError("权限模式必须是 ask 或 full")
    return mode
