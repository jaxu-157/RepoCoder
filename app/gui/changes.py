from difflib import unified_diff
from pathlib import Path

from app.tools.builtin.git import _run_git


def changed_files(root: Path) -> list[dict]:
    git_root = Path(_run_git(root, "rev-parse", "--show-toplevel").strip()).resolve()
    if git_root != root:
        raise ValueError("预览 Git 改动时，请选择仓库的根目录")
    entries = iter(_run_git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all").split("\0"))
    changes = []
    for entry in entries:
        if not entry:
            continue
        status, path = entry[:2], entry[3:]
        previous = next(entries, None) if any(code in status for code in "RC") else None
        changes.append({"path": path, "status": status, "previous": previous})
    return changes


def file_diff(root: Path, path: str) -> dict:
    item = next((entry for entry in changed_files(root) if entry["path"] == path), None)
    if item is None:
        raise ValueError("未找到这项改动，请刷新列表")
    if item["status"] == "??":
        target = (root / path).resolve(strict=True)
        if not target.is_relative_to(root) or not target.is_file() or target.stat().st_size > 300_000:
            return {"patch": "", "message": "新文件不是可预览的文本，或超出预览大小"}
        try:
            raw_text = target.read_bytes()
            if b"\0" in raw_text:
                raise ValueError("binary")
            lines = raw_text.decode("utf-8").splitlines()
        except ValueError:
            return {"patch": "", "message": "新文件不是 UTF-8 文本"}
        patch = "\n".join(unified_diff([], lines, fromfile="/dev/null",
                                       tofile=f"b/{path}", lineterm=""))
    else:
        paths = [path] + ([item["previous"]] if item["previous"] else [])
        patch = _run_git(root, "--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
                         "HEAD", "--", *paths) if _has_head(root) else _run_git(
                             root, "--literal-pathspecs", "diff", "--cached",
                             "--no-ext-diff", "--no-textconv", "--", *paths
                         ) + _run_git(root, "--literal-pathspecs", "diff", "--no-ext-diff",
                                      "--no-textconv", "--", *paths)
    return {"patch": patch[:200_000], "truncated": len(patch) > 200_000}


def _has_head(root: Path) -> bool:
    try:
        _run_git(root, "rev-parse", "--verify", "HEAD")
    except RuntimeError:
        return False
    return True
