import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


from app.execution.jobs import current_job
from app.integrations.python_env import selected, Runtime


def _launch_command(*args, **kwargs):
    job = current_job.get()
    return (job.launch if job else subprocess.run)(*args, **kwargs)


class SandboxError(RuntimeError):
    pass


def _launcher_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise SandboxError("LOCALAPPDATA 未设置，无法找到原生沙箱启动器")
    launcher = Path(local_app_data) / "RepoCoder" / "bin" / "sandbox_launcher_v2.exe"
    if not launcher.is_file():
        raise SandboxError(
            f"原生沙箱启动器不存在：{launcher}。请先运行 native/build.ps1"
        )
    return launcher


def _journal_directory() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise SandboxError("LOCALAPPDATA 未设置，无法保存沙箱恢复记录")
    directory = Path(local_app_data) / "RepoCoder" / "sandbox_runs_v2"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


@contextmanager
def _sandbox_lock():
    # Short interprocess critical section for profile and ACL updates only.
    import msvcrt

    lock_path = _journal_directory() / "runs.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR)
    try:
        if os.fstat(descriptor).st_size == 0:
            os.write(descriptor, b"\0")
        deadline = time.monotonic() + 1800
        while True:
            os.lseek(descriptor, 0, os.SEEK_SET)
            try:
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                job = current_job.get()
                if job:
                    job.wait_for_sandbox()
                if time.monotonic() >= deadline:
                    raise SandboxError("等待其他沙箱运行结束超时")
                time.sleep(0.2)
        try:
            yield
        finally:
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(descriptor)


def _write_journal(path: Path, profile: str, sid: str | None,
                   granted: list[Path]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({
        "profile": profile,
        "sid": sid,
        "paths": [str(item) for item in granted],
    }), encoding="utf-8")
    temporary.replace(path)


def _cleanup_journal(path: Path, launcher: Path) -> None:
    record = json.loads(path.read_text(encoding="utf-8"))
    profile = record["profile"]
    sid = record["sid"]
    if not re.fullmatch(r"RepoCoder\.Run\.[0-9a-f]{32}", profile):
        raise SandboxError(f"非法沙箱恢复记录：{path}")
    if sid is not None and not re.fullmatch(r"S-1-15-2-(?:\d+-){6}\d+", sid):
        raise SandboxError(f"非法沙箱 SID：{path}")
    errors = []
    if sid is not None:
        for item in reversed(record["paths"]):
            path_to_revoke = Path(item)
            if not path_to_revoke.exists():
                continue
            try:
                _revoke(path_to_revoke, sid)
            except Exception as error:
                errors.append(str(error))
    try:
        deleted = subprocess.run(
            [str(launcher), "--delete", profile],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, shell=False,
        )
        if deleted.returncode != 0:
            errors.append(f"删除 AppContainer 失败：{deleted.stderr}")
    except Exception as error:
        errors.append(f"删除 AppContainer 失败：{error}")
    if errors:
        raise SandboxError("；".join(errors))
    path.unlink()


def _cleanup_stale_runs(launcher: Path) -> None:
    from .pool import sweep
    sweep(launcher)


PYTHON_NAMES = {"python", "python.exe", "python3", "python3.exe", "py", "py.exe"}


def _resolve_executable(name: str, cwd: Path, runtime=None) -> Path:
    if not name:
        raise ValueError("命令不能为空")
    if name.lower() in PYTHON_NAMES:
        return runtime.python if runtime else Path(sys.executable)
    if runtime and Path(name).name == name:
        tool = shutil.which(name, path=str(runtime.prefix/"Scripts"))
        if tool and Path(tool).resolve().is_relative_to(runtime.prefix):
            return Path(tool).resolve()
    candidate = Path(name)
    if candidate.is_absolute() or candidate.parent != Path("."):
        candidate = (cwd / candidate).resolve()
    else:
        found = shutil.which(name)
        if found is None:
            raise FileNotFoundError(name)
        candidate = Path(found).resolve()
    if not candidate.is_file():
        raise FileNotFoundError(str(candidate))
    return candidate


def _grant(path: Path, sid: str, permission: str) -> None:
    inheritance = "(OI)(CI)" if path.is_dir() else ""
    result = subprocess.run(
        [_icacls_path(), str(path), "/grant", f"*{sid}:{inheritance}{permission}"],
        capture_output=True, text=True, encoding="mbcs", errors="replace",
        timeout=240, shell=False,
    )
    if result.returncode != 0:
        raise SandboxError(f"授权失败 {path}: {result.stderr or result.stdout}")


def _revoke(path: Path, sid: str) -> None:
    result = subprocess.run(
        [_icacls_path(), str(path), "/remove:g", f"*{sid}"],
        capture_output=True, text=True, encoding="mbcs", errors="replace",
        timeout=240, shell=False,
    )
    if result.returncode != 0:
        raise SandboxError(f"撤销授权失败 {path}: {result.stderr or result.stdout}")


def _icacls_path() -> str:
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    return str(system_root / "System32" / "icacls.exe")


def _runtime_read_paths(runtime: Runtime) -> list[Path]:
    paths: list[Path] = []
    prefix = runtime.prefix
    base = runtime.base
    if runtime.parent and runtime.parent != base:
        paths.append(runtime.parent / "Lib/site-packages")
    if prefix != base:
        paths.append(prefix)
    paths.extend([base / "Lib", base / "DLLs", base / "python.exe",
                  base / "zlib.dll"])
    # Conda keeps DLL dependencies of standard-library extensions (for
    # example _ctypes.pyd -> ffi-8.dll) here rather than under DLLs.
    paths.append(base / "Library" / "bin")
    paths.extend(base.glob("python*.dll"))
    return [path for path in paths if path.exists()]


def _system_executable(path: Path) -> bool:
    roots = [os.environ.get("SystemRoot"), os.environ.get("ProgramFiles"),
             os.environ.get("ProgramFiles(x86)")]
    return any(path.is_relative_to(Path(root).resolve()) for root in roots if root)


def _limited_environment(scratch: Path, root: Path, runtime=None) -> dict[str, str]:
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    runtime_bin = (runtime.base if runtime else Path(sys.base_prefix).resolve()) / "Library" / "bin"
    search_path = os.environ.get("PATH", str(Path(system_root) / "System32"))
    if runtime_bin.is_dir():
        search_path = str(runtime_bin) + os.pathsep + search_path
    environment = {
        "SystemRoot": system_root,
        "WINDIR": system_root,
        "PATH": search_path,
        "PATHEXT": os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD"),
        "TEMP": str(scratch),
        "TMP": str(scratch),
        "TMPDIR": str(scratch),
        "APPDATA": str(scratch),
        "LOCALAPPDATA": str(scratch),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    if runtime:
        paths = [runtime.prefix / "Scripts", runtime.prefix, runtime.prefix / "Library/bin"]
        environment["PATH"] = os.pathsep.join([*(str(p) for p in paths), search_path])
        if runtime.prefix != runtime.base:
            environment["VIRTUAL_ENV"] = str(runtime.prefix)
        if (runtime.base / "conda-meta").is_dir():
            environment["CONDA_PREFIX"] = str(runtime.base)
    return environment


def run_sandboxed_process(
    argv: list[str],
    cwd: Path,
    timeout: int,
    input_text: str | None = None,
    readable_paths: tuple[Path, ...] = (),
    *, runtime: Runtime | None = None, readonly: bool = False,
) -> subprocess.CompletedProcess[str]:
    if os.name != "nt":
        raise SandboxError("此项目目前只实现了 Windows 原生沙箱")
    if not argv:
        raise ValueError("命令不能为空")
    root = cwd.resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(str(root))
    from .resources import command_access
    job = current_job.get()
    readonly = readonly or bool(job and job.readonly)
    if _journal_directory().resolve().is_relative_to(root):
        raise SandboxError("工作区不能包含沙箱控制目录")
    needs_runtime = (argv[0].lower() in PYTHON_NAMES or
                     Path(argv[0]).stem.lower() in {
                         "pip", "pip3", "pytest", "ruff", "black", "mypy",
                         "uvicorn", "python", "python3",
                     })
    with command_access(root, argv, readonly=readonly, runtime=runtime is not None or needs_runtime):
        # An installer may change the selected environment while we wait.
        if runtime is None and needs_runtime:
            if Path(argv[0]).is_absolute() and Path(argv[0]) == Path(sys.executable):
                runtime = Runtime("application", Path(sys.prefix), Path(sys.base_prefix))
            else:
                runtime = selected(root)
        executable = _resolve_executable(argv[0], root, runtime)
        launcher = _launcher_path()
        if launcher.is_relative_to(root):
            raise SandboxError("沙箱启动器位于目标仓库内，拒绝以可修改的启动器执行")

        return _run_one_process(argv, root, executable, launcher, timeout,
                                input_text, readable_paths, runtime, readonly)


def _run_one_process(
    argv: list[str], root: Path, executable: Path, launcher: Path,
    timeout: int, input_text: str | None,
    readable_paths: tuple[Path, ...], runtime=None, readonly=False,
) -> subprocess.CompletedProcess[str]:

    from .pool import acquire
    job = current_job.get()
    permissions = {root: "RX" if readonly else "M"}
    if not executable.is_relative_to(root) and not _system_executable(executable):
        permissions[executable] = "RX"
    if runtime or executable.is_relative_to(Path(sys.prefix).resolve()):
        base_runtime = runtime or Runtime("application", Path(sys.prefix), Path(sys.base_prefix))
        for path in _runtime_read_paths(base_runtime):
            if not path.is_relative_to(root):
                permissions[path] = "RX"
    for path in readable_paths:
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root):
            permissions[resolved] = "RX" if resolved.is_dir() else "R"
    with tempfile.TemporaryDirectory(prefix="RepoCoderSandbox-") as temp_name:
        scratch = Path(temp_name).resolve()
        with acquire(launcher, permissions, scratch, readonly) as (profile, lease):
            if job:
                job.profile = profile
                job.executable = str(executable)
                job.environment = runtime.describe() if runtime else {}
            command = [str(launcher), "--run", profile, str(root), str(executable),
                       str(lease), str(os.getpid()), "offline" if readonly else "online", *argv[1:]]
            result = _launch_command(
                command, cwd=root, input=input_text if input_text is not None else "",
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, shell=False, env=_limited_environment(scratch, root, runtime),
            )
            return subprocess.CompletedProcess(argv, result.returncode, result.stdout, result.stderr)


def run_host_process(argv: list[str], cwd: Path, timeout: int,
                     environment: dict[str, str], *,
                     runtime: Runtime | None = None,
                     input_text: str = "") -> subprocess.CompletedProcess[str]:
    """Run a human-approved or fixed broker command in a kill-on-close job."""
    if os.name != "nt" or not argv:
        raise SandboxError("宿主命令需要 Windows 和非空参数")
    root = cwd.resolve(strict=True)
    executable = _resolve_executable(argv[0], root, runtime)
    launcher = _launcher_path()
    if launcher.is_relative_to(root):
        raise SandboxError("沙箱启动器位于目标仓库内")
    command = [str(launcher), "--run-host", str(root), str(executable), *argv[1:]]
    result = _launch_command(
        command, cwd=root, env=environment, shell=False, input=input_text,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout,
    )
    return subprocess.CompletedProcess(argv, result.returncode,
                                       result.stdout, result.stderr)
