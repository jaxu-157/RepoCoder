from pathlib import Path
from app.config import positive_int_env
from app.security.process_runner import run_process


def _resolve_git_dir(root: Path, cwd: str = "") -> Path:
    base = root.resolve()
    if cwd and cwd.strip() and cwd.strip() != ".":
        target = (base / cwd).resolve()
        if not target.is_relative_to(base):
            raise ValueError(f"cwd 必须在工作仓库内：{cwd}")
        if not target.is_dir():
            raise ValueError(f"cwd 目录不存在：{cwd}")
        return target
    if (base / ".git").exists():
        return base
    repos = []
    try:
        for child in sorted(base.iterdir()):
            if child.is_dir() and not child.name.startswith(".") and (child / ".git").exists():
                repos.append(child)
                if len(repos) > 1:
                    break
    except OSError:
        pass
    if len(repos) == 1:
        return repos[0]
    return base


def _run_git(root: Path, *args: str, cwd: str = "") -> str:
    workdir = _resolve_git_dir(root, cwd)
    result = run_process(
        ["git", *args],
        cwd=workdir, readonly=True,
        timeout=positive_int_env("REPOCODER_GIT_TIMEOUT_SECONDS", 180),
    )

    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip())

    return result.stdout


def git_status(root: Path, cwd: str = "") -> str:
    return _run_git(root, "status", "--short", cwd=cwd)


def git_diff(root: Path, staged: bool = False, cwd: str = "") -> str:
    args = ["diff", "--no-ext-diff"]
    if staged:
        args.append("--cached")
    return _run_git(root, *args, cwd=cwd)
