"""Cross-process locks live outside all workspaces. Windows releases handles on exit."""
import ctypes
import hashlib
import os
import time
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from ctypes import wintypes as wt
from pathlib import Path

from app.execution.jobs import current_job
from app.persistence.storage import trusted_data_dir

# A scope is assigned by the orchestrator, never by model-supplied identifiers.
scope = ContextVar("sandbox_scope", default=None)


def cancelled():
    job = current_job.get()
    if job:
        job.check_stop()


def pause(deadline):
    cancelled()
    if time.monotonic() > deadline:
        raise TimeoutError("资源仍被占用，请稍后重试")
    time.sleep(.15)


@contextmanager
def resource(kind, path, *, shared=False, wait=90):
    from _winapi import CreateFile, CloseHandle
    path = Path(path).resolve()
    folder = trusted_data_dir() / "locks"
    if folder.resolve().is_relative_to(path):
        raise PermissionError("资源目录不能包含 RepoCoder 控制目录")
    folder.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(os.path.normcase(str(path)).encode()).hexdigest()
    file = str(folder / (kind + "-" + key))
    deadline = time.monotonic() + wait
    while True:
        cancelled()
        try:
            # OPEN_ALWAYS, readers share only with other readers.
            handle = CreateFile(file, 0x80000000, 1 if shared else 0, 0, 4, 0x80, 0)
            break
        except OSError as exc:
            if exc.winerror != 32:
                raise
            job = current_job.get()
            if job:
                job.wait_for_sandbox()
            pause(deadline)
    try:
        yield
    finally:
        CloseHandle(handle)


@contextmanager
def file_writes(root: Path, targets):
    """Order canonical paths across processes, including overlapping batches."""
    root = root.resolve(strict=True)
    ordered = sorted(set(targets), key=lambda path: os.path.normcase(str(path)))
    with ExitStack() as stack:
        stack.enter_context(resource("write", root, shared=True))
        for target in ordered:
            if target == root or not target.is_relative_to(root):
                raise ValueError("文件不在工作仓库内")
            stack.enter_context(resource("file", target))
        # A junction or symlink may have changed while we waited.
        if any(path.resolve() != path for path in ordered):
            raise ValueError("等待编辑时文件路径发生变化，请重新读取")
        yield ordered


def _exclusive_git(argv: list[str]) -> bool:
    if Path(argv[0]).stem.casefold() != "git":
        return False
    # Treat unknown subcommands, aliases and configuration overrides conservatively.
    index = 1
    while index < len(argv) and argv[index] == "-C":
        index += 2
    return index >= len(argv) or argv[index] not in {
        "status", "diff", "show", "log", "ls-files", "rev-parse", "rev-list",
        "grep", "blame", "ls-tree", "describe", "version", "--version",
    }


@contextmanager
def command_access(root: Path, argv: list[str], *, readonly=False, runtime=False):
    """Coordinate direct commands. Never infer a script's write set from its text."""
    program = Path(argv[0]).stem.casefold()
    python = program in {"python", "python3", "py", "pythonw"}
    pip = program in {"pip", "pip3"} or (
        python and any(a == "-m" and b == "pip" for a, b in zip(argv[1:], argv[2:]))
    )
    install = pip and not readonly and any(
        arg in {"install", "uninstall", "sync"} for arg in argv[1:]
    )
    with ExitStack() as stack:
        if not readonly:
            stack.enter_context(resource("write", root, shared=not _exclusive_git(argv)))
        if runtime or python or pip:
            stack.enter_context(resource("environment", root, shared=not install))
        yield


def process_birth(pid):
    """Distinguish a dead owner from an unrelated process reusing the PID."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wt.HANDLE
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:
            return 0
        raise ctypes.WinError(ctypes.get_last_error())
    handle = wt.HANDLE(handle)
    try:
        times = [ctypes.c_ulonglong() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            raise ctypes.WinError(ctypes.get_last_error())
        return times[0].value if not times[1].value else 0
    finally:
        kernel.CloseHandle(handle)
