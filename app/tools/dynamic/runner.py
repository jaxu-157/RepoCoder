import json
import os
import subprocess
from pathlib import Path
from app.config import positive_int_env
from app.security.process_runner import run_process
from app.security.sandbox.windows import run_host_process
from app.integrations.python_env import selected
from app.security.permissions import validate


def run_tool_in_subprocess(
    source_path: Path,
    args: dict,
    cwd: Path,
    timeout: int | None = None,
    permission_mode: str = "ask",
) -> object:
    validate(permission_mode)
    worker = Path(__file__).resolve().parent / "worker.py"
    if timeout is None:
        timeout = positive_int_env("REPOCODER_TASK_TOOL_TIMEOUT_SECONDS", 300)

    try:
        argv = ["python", "-X", "utf8", str(worker), str(source_path.resolve())]
        payload = json.dumps(args, ensure_ascii=False)
        if permission_mode == "full":
            process = run_host_process(argv, cwd=cwd, timeout=timeout,
                                       environment=dict(os.environ), runtime=selected(cwd),
                                       input_text=payload)
        else:
            process = run_process(argv, cwd=cwd, timeout=timeout,
                                  input_text=payload,
                                  readable_paths=(worker, source_path))
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"工具运行超过 {timeout} 秒") from error

    if process.returncode != 0:
        raise RuntimeError(f"工具进程失败：{process.stderr[-2000:]}")

    try:
        response = json.loads(process.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError("工具进程没有返回有效 JSON") from error

    if not response.get("ok"):
        raise RuntimeError(response.get("error", "工具运行失败"))

    return response["result"]
