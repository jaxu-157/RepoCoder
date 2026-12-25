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


def _resolve_cwd(root: Path, cwd: str = "") -> Path:
    base = root.resolve()
    if not cwd or not cwd.strip() or cwd.strip() == ".":
        return base
    target = (base / cwd).resolve()
    if not target.is_relative_to(base):
        raise ValueError(f"cwd 必须在工作仓库内：{cwd}")
    if not target.is_dir():
        raise ValueError(f"cwd 目录不存在：{cwd}")
    return target


def run_command(root: Path, argv: list[str],
                timeout_seconds: int | None = None,
                cwd: str = "") -> dict:
    if not argv:
        raise ValueError("命令不能为空")
    
    timeout = _command_timeout(timeout_seconds)
    workdir = _resolve_cwd(root, cwd)
    try:
        result = run_process(
            argv,
            cwd=workdir,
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


def _utf8_env(env: dict[str, str]) -> dict[str, str]:
    merged = dict(env)
    merged.setdefault("PYTHONUTF8", "1")
    merged.setdefault("PYTHONIOENCODING", "utf-8")
    return merged


def _host_env(env: dict[str, str], root: Path, workdir: Path) -> dict[str, str]:
    """Align host command PATH/VIRTUAL_ENV with the workspace .venv or python_env.selected(root)."""
    import sys

    merged = _utf8_env(env)
    path_key = next((k for k in merged if k.upper() == "PATH"), "PATH")
    path_entries = [p for p in merged.get(path_key, "").split(os.pathsep) if p]

    # 1. Prefer an explicit local .venv / venv in workdir or root.
    chosen_prefix: Path | None = None
    chosen_kind = ""
    for base in dict.fromkeys((workdir, root)):
        for name in (".venv", "venv"):
            cand = base / name
            if (cand / "Scripts" / "python.exe").is_file():
                chosen_prefix = cand.resolve()
                chosen_kind = "project"
                break
        if chosen_prefix:
            break

    # 2. Otherwise align with python_env.selected(root) (supports user selection, conda, or non-conflicting reusable venv).
    if chosen_prefix is None:
        try:
            rt = selected(root)
            chosen_prefix = rt.prefix.resolve()
            chosen_kind = rt.kind
        except (ValueError, OSError):
            chosen_prefix = None

    # 3. Only strip RepoCoder's own running venv when a different runtime was chosen.
    app_prefix = Path(sys.prefix).resolve()
    if app_prefix != Path(sys.base_prefix).resolve() and chosen_prefix != app_prefix:
        app_scripts = {
            str(app_prefix / "Scripts").lower(),
            str(app_prefix / "bin").lower(),
            str(app_prefix).lower(),
        }
        path_entries = [
            p for p in path_entries
            if str(Path(p).resolve()).lower() not in app_scripts
        ]
        venv_key = next((k for k in merged if k.upper() == "VIRTUAL_ENV"), None)
        if venv_key:
            try:
                if Path(merged[venv_key]).resolve() == app_prefix:
                    merged.pop(venv_key, None)
            except OSError:
                pass

    # 4. Prepend the chosen runtime's Scripts/prefix so python/pytest/ruff/mypy/cmd all stay consistent.
    if chosen_prefix is not None:
        add_dirs: list[str] = []
        scripts_dir = chosen_prefix / "Scripts"
        if scripts_dir.is_dir():
            add_dirs.append(str(scripts_dir))
        if (chosen_prefix / "python.exe").is_file():
            add_dirs.append(str(chosen_prefix))
        lower_add = {d.lower() for d in add_dirs}
        path_entries = [p for p in path_entries if p.lower() not in lower_add]
        path_entries = add_dirs + path_entries
        if chosen_kind in ("project", "managed", "repocoder"):
            merged["VIRTUAL_ENV"] = str(chosen_prefix)
        elif chosen_kind == "conda":
            merged["CONDA_PREFIX"] = str(chosen_prefix)

    merged[path_key] = os.pathsep.join(path_entries)
    return merged


def run_host_command(root: Path, argv: list[str],
                     timeout_seconds: int | None = None,
                     cwd: str = "") -> dict:
    """Run only after the exact model tool call received human approval."""
    if not argv:
        raise ValueError("命令不能为空")
    timeout = _command_timeout(timeout_seconds)
    workdir = _resolve_cwd(root, cwd)
    environment = _host_env({
        name: value for name, value in os.environ.items()
        if name.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP",
                            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
                            "PYTHONUTF8", "PYTHONIOENCODING"}
    }, root, workdir)
    try:
        with command_access(root, argv):
            result = run_host_process(argv, cwd=workdir, environment=environment,
                                      timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"exit_code": None, "stdout": "",
                "stderr": f"命令运行超过 {timeout} 秒", "timed_out": True}
    return command_output(result)


def run_full_command(root: Path, argv: list[str],
                     timeout_seconds: int | None = None,
                     cwd: str = "") -> dict:
    """Run in the user's host session with the user's environment in full mode."""
    if not argv:
        raise ValueError("命令不能为空")
    timeout = _command_timeout(timeout_seconds)
    workdir = _resolve_cwd(root, cwd)
    runtime = selected(root) if Path(argv[0]).name.lower() in {
        "python", "python.exe", "python3", "python3.exe", "py", "py.exe",
        "pip", "pip.exe", "pip3", "pip3.exe",
    } else None
    try:
        with command_access(root, argv):
            result = run_host_process(argv, cwd=workdir, environment=_host_env(os.environ, root, workdir),
                                      timeout=timeout, runtime=runtime)
    except subprocess.TimeoutExpired:
        return {"exit_code": None, "stdout": "",
                "stderr": f"命令运行超过 {timeout} 秒", "timed_out": True}
    return command_output(result)
