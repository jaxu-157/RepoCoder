import os


def positive_int_env(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or not value.strip():
        return default
    try:
        number = int(value)
    except ValueError as error:
        raise ValueError(f"{name} 必须是正整数") from error
    if number < 1:
        raise ValueError(f"{name} 必须是正整数")
    return number


# SQLite and the API use 0 for an uncapped task. Keep usage counters active.
DEFAULT_TASK_MODEL_CALLS = 0
MAX_CHILD_AGENTS = 6
MAX_CHILD_MODEL_CALLS = positive_int_env("REPOCODER_MAX_CHILD_MODEL_CALLS", 300)


def task_exhausted(task):
    return task["max_model_calls"] != 0 and task["model_calls_used"] >= task["max_model_calls"]



DEFAULT_COMMAND_SECONDS = 4 * 3600
MAX_COMMAND_SECONDS = 72 * 3600
MAX_EXTENSION_SECONDS = 24 * 3600


def deadline_warning_seconds(duration: float) -> int:
    """Leave time for one model decision without nudging short probes."""
    return min(900, int(duration / 4)) if duration >= 300 else 0
