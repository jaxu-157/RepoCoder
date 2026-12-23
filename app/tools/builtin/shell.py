import os
import subprocess
from pathlib import Path
from app.config import DEFAULT_COMMAND_SECONDS, MAX_COMMAND_SECONDS, positive_int_env
from app.security.process_runner import run_process
from app.security.sandbox.windows import run_host_process
from app.security.sandbox.resources import command_access
from app.integrations.python_env import selected
from app.agent.context.artifacts import command_output


def _command_timeout(timeout_seconds: int | None) -> int:
    timeout = (positive_int_env("REPOCODER_COMMAND_TIMEOUT_SECONDS", DEFAULT_COMMAND_SECONDS)
               if timeout_seconds is None else timeout_seconds)
    if type(timeout) is not int or not 1 <= timeout <= MAX_COMMAND_SECONDS:
        raise ValueError(f"命令超时必须在 1 到 {MAX_COMMAND_SECONDS} 秒之间")
    return timeout


def run_command(root: Path, argv: list[str],
                timeout_seconds: int | None = None) -> dict:
    if not argv:
        raise ValueError("命令不能为空")
    
    timeout = _command_timeout(timeout_seconds)
    try:
        result = run_process(
            argv,
            cwd=root,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {
            "exit_code": None,
            "stdout": "",
            "stderr": f"命令运行超过 {timeout} 秒",
            "timed_out": True,
        }

    return command_output(result)


def run_host_command(root: Path, argv: list[str],
                     timeout_seconds: int | None = None) -> dict:
    """Run only after the exact model tool call received human approval."""
    if not argv:
        raise ValueError("命令不能为空")
    timeout = _command_timeout(timeout_seconds)
    environment = {
        name: value for name, value in os.environ.items()
        if name.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP",
                            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"}
    }
    try:
        with command_access(root, argv):
            result = run_host_process(argv, cwd=root, environment=environment,
                                      timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"exit_code": None, "stdout": "",
                "stderr": f"命令运行超过 {timeout} 秒", "timed_out": True}
    return command_output(result)


def run_full_command(root: Path, argv: list[str],
                     timeout_seconds: int | None = None) -> dict:
    """Run in the user's host session with the user's environment in full mode."""
    if not argv:
        raise ValueError("命令不能为空")
    timeout = _command_timeout(timeout_seconds)
    runtime = selected(root) if Path(argv[0]).name.lower() in {
        "python", "python.exe", "python3", "python3.exe", "py", "py.exe",
        "pip", "pip.exe", "pip3", "pip3.exe",
    } else None
    try:
        with command_access(root, argv):
            result = run_host_process(argv, cwd=root, environment=dict(os.environ),
                                      timeout=timeout, runtime=runtime)
    except subprocess.TimeoutExpired:
        return {"exit_code": None, "stdout": "",
                "stderr": f"命令运行超过 {timeout} 秒", "timed_out": True}
    return command_output(result)
