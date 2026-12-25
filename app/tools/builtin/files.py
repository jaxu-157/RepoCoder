import fnmatch
import re
import shutil
import subprocess
from pathlib import Path

IGNORED_DIRS = {
    ".git",
    ".venv",
    "venv",
    ".repocoder_deps",
    "__pycache__",
    "node_modules",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
}
MAX_READ_LINES = 500
MAX_READ_CHARS = 24_000


def _resolve_in_root(root: Path, relative_path: str) -> Path:
    base = root.resolve()
    clean = (relative_path or "").strip()
    target = base if not clean or clean == "." else (base / clean).resolve()
    if not target.is_relative_to(base):
        raise ValueError(f"路径不在工作仓库内：{relative_path}")
    return target


def _matches_glob(rel_posix: str, pattern: str) -> bool:
    if not pattern:
        return True
    name = Path(rel_posix).name
    return fnmatch.fnmatch(rel_posix, pattern) or fnmatch.fnmatch(name, pattern)


def list_files(
    root: Path,
    path: str = "",
    glob: str = "",
    max_results: int = 500,
) -> list[str]:
    base = root.resolve()
    start = _resolve_in_root(base, path)
    if not start.exists():
        raise FileNotFoundError(path or ".")
    if start.is_file():
        rel = start.relative_to(base).as_posix()
        return [rel] if _matches_glob(rel, glob) else []

    result = []
    limit = max(1, min(int(max_results), 5000))
    for current_dir, dirs, filenames in start.walk():
        dirs[:] = sorted(name for name in dirs if name not in IGNORED_DIRS)
        for filename in sorted(filenames):
            full = current_dir / filename
            rel = full.relative_to(base).as_posix()
            if not _matches_glob(rel, glob):
                continue
            result.append(rel)
            if len(result) >= limit:
                return result
    return result


def read_file(
    root: Path,
    relative_path: str,
    start_line: int = 1,
    max_lines: int = 300,
) -> str:
    if start_line < 1 or not 1 <= max_lines <= MAX_READ_LINES:
        raise ValueError(
            f"读取范围不合法：start_line 必须 >= 1，max_lines 必须在 1 到 {MAX_READ_LINES} 之间（当前 start_line={start_line}, max_lines={max_lines}）"
        )

    base = root.resolve()
    target = (base / relative_path).resolve()
    if not target.is_relative_to(base):
        raise ValueError("文件不在工作仓库内")
    if not target.is_file():
        from app.tools.builtin.edit import _suggest_similar_path
        suggestion = _suggest_similar_path(base, relative_path)
        raise FileNotFoundError(f"{relative_path}{suggestion}")

    with target.open("r", encoding="utf-8", errors="replace") as file:
        all_lines = file.readlines()

    total_lines = len(all_lines)
    # Auto-expand tiny reads on small files (<= 250 lines) to avoid 4-6 micro-reads on one short file.
    effective_start = start_line
    effective_max = max_lines
    if total_lines <= 250 and max_lines < total_lines:
        effective_start = 1
        effective_max = total_lines

    selected: list[str] = []
    total_chars = 0
    end_line = effective_start - 1
    truncated_by_chars = False

    for number in range(effective_start, min(total_lines, effective_start + effective_max - 1) + 1):
        raw = all_lines[number - 1]
        line_text = f"{number} | {raw.rstrip(chr(13) + chr(10))}"
        if selected and total_chars + len(line_text) + 1 > MAX_READ_CHARS:
            truncated_by_chars = True
            break
        selected.append(line_text)
        total_chars += len(line_text) + 1
        end_line = number

    rel_display = target.relative_to(base).as_posix()
    if not selected:
        return f"# {rel_display} (empty or start_line={start_line} > total_lines={total_lines})"

    header = f"# {rel_display} (lines {effective_start}-{end_line} of {total_lines})"
    body = "\n".join(selected)
    if truncated_by_chars:
        body += f"\n[已达单次 {MAX_READ_CHARS} 字符上限，后续请从 start_line={end_line + 1} 继续读取]"
    elif end_line < total_lines:
        body += f"\n[文件共 {total_lines} 行，后续可从 start_line={end_line + 1} 继续读取]"
    return f"{header}\n{body}"


def _rg_candidate_files(
    base: Path,
    keyword: str,
    *,
    path: str = "",
    glob: str = "",
    is_regex: bool = False,
    case_insensitive: bool = False,
) -> list[str] | None:
    """Use ripgrep (if installed) to pre-filter matching files; return None to fall back."""
    rg = shutil.which("rg")
    if not rg:
        return None
    start = _resolve_in_root(base, path)
    if not start.exists():
        raise FileNotFoundError(path or ".")
    if start.is_file():
        rel = start.relative_to(base).as_posix()
        return [rel] if _matches_glob(rel, glob) else []

    argv = [
        rg,
        "--files-with-matches",
        "--color", "never",
        "--no-ignore",
        "--hidden",
        "--max-filesize", "2M",
    ]
    for d in sorted(IGNORED_DIRS):
        argv.extend(["-g", f"!{d}/", "-g", f"!**/{d}/"])
    if not is_regex:
        argv.append("-F")
    if case_insensitive:
        argv.append("-i")
    if glob:
        argv.extend(["-g", glob])
    argv.extend(["--", keyword, str(start)])
    try:
        proc = subprocess.run(
            argv,
            cwd=base,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 1:
        return []
    if proc.returncode != 0:
        return None
    hits: list[str] = []
    for raw in proc.stdout.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        p = Path(raw)
        full = p.resolve() if p.is_absolute() else (base / p).resolve()
        if not full.is_relative_to(base):
            continue
        rel = full.relative_to(base).as_posix()
        if _matches_glob(rel, glob):
            hits.append(rel)
            if len(hits) >= 5000:
                break
    return sorted(hits)


def search_text(
    root: Path,
    keyword: str,
    max_results: int = 100,
    path: str = "",
    glob: str = "",
    is_regex: bool = False,
    case_insensitive: bool = False,
    context_lines: int = 0,
    files_only: bool = False,
) -> str:
    if not keyword:
        raise ValueError("关键词不能为空")
    if not 1 <= max_results <= 500:
        raise ValueError(f"max_results 必须在 1 到 500 之间（当前 {max_results}）")
    context_lines = max(0, min(int(context_lines), 10))

    flags = re.IGNORECASE if case_insensitive else 0
    pattern = None
    if is_regex:
        try:
            pattern = re.compile(keyword, flags)
        except re.error as exc:
            raise ValueError(f"正则表达式无效：{exc}") from exc
    needle = keyword.casefold() if case_insensitive else keyword

    base = root.resolve()
    candidates = _rg_candidate_files(
        base,
        keyword,
        path=path,
        glob=glob,
        is_regex=is_regex,
        case_insensitive=case_insensitive,
    )
    if candidates is None:
        candidates = list_files(base, path=path, glob=glob, max_results=5000)

    if files_only:
        file_hits: list[str] = []
        for rel in candidates:
            target = (base / rel).resolve()
            if not target.is_relative_to(base) or not target.is_file():
                continue
            try:
                text = target.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if pattern is not None:
                count = len(pattern.findall(text))
            elif case_insensitive:
                count = text.casefold().count(needle)
            else:
                count = text.count(needle)
            if count:
                file_hits.append(f"{rel} ({count} hits)")
                if len(file_hits) >= max_results:
                    break
        return "\n".join(file_hits) if file_hits else "未找到匹配文件"

    blocks: list[str] = []
    match_count = 0
    for rel in candidates:
        target = (base / rel).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            continue
        try:
            lines = target.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, OSError):
            continue

        matched_indices: list[int] = []
        for idx, line in enumerate(lines):
            hit = (
                bool(pattern.search(line))
                if pattern is not None
                else (needle in (line.casefold() if case_insensitive else line))
            )
            if hit:
                matched_indices.append(idx)
                match_count += 1
                if match_count >= max_results:
                    break

        if not matched_indices:
            continue

        if context_lines == 0:
            for idx in matched_indices:
                blocks.append(f"{rel}:{idx + 1}: {lines[idx]}")
        else:
            ranges: list[list[int]] = []
            for idx in matched_indices:
                lo = max(0, idx - context_lines)
                hi = min(len(lines) - 1, idx + context_lines)
                if ranges and lo <= ranges[-1][1] + 1:
                    ranges[-1][1] = max(ranges[-1][1], hi)
                else:
                    ranges.append([lo, hi])
            hit_set = set(matched_indices)
            for lo, hi in ranges:
                chunk = [f"--- {rel}:{lo + 1}-{hi + 1} ---"]
                for idx in range(lo, hi + 1):
                    marker = ">" if idx in hit_set else " "
                    chunk.append(f"{marker}{idx + 1} | {lines[idx]}")
                blocks.append("\n".join(chunk))

        if match_count >= max_results:
            blocks.append(f"[已达到 max_results={max_results} 上限，可通过 path 或 glob 缩小范围]")
            break

    return "\n".join(blocks) if blocks else "未找到匹配内容"
