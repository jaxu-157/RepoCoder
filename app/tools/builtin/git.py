from pathlib import Path
from app.config import positive_int_env
from app.security.process_runner import run_process


def _run_git(root: Path, *args: str) -> str:
    result = run_process(
        ["git", *args],
        cwd=root, readonly=True,
        timeout=positive_int_env("REPOCODER_GIT_TIMEOUT_SECONDS", 180),
    )
    
    if result.returncode !=0:
        raise RuntimeError(result.stderr.strip())
    
    return result.stdout


def git_status(root: Path) -> str:
    return _run_git(root, "status", "--short")

def git_diff(root: Path, staged: bool = False) -> str:
    args = ["diff", "--no-ext-diff"]
    if staged:
        args.append("--cached")
    return _run_git(root, *args)
