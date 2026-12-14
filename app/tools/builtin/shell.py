import os
import subprocess
from pathlib import Path
from app.config import DEFAULT_COMMAND_SECONDS, MAX_COMMAND_SECONDS, positive_int_env
from app.security.process_runner import run_process
from app.security.sandbox.windows import run_host_process
from app.security.sandbox.resources import command_access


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

    return {
        "exit_code": result.returncode,
        "stdout": result.stdout[-12000:],
        "stderr": result.stderr[-12000:],
        "timed_out": False,
    }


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
    return {"exit_code": result.returncode, "stdout": result.stdout[-12000:],
            "stderr": result.stderr[-12000:], "timed_out": False}
