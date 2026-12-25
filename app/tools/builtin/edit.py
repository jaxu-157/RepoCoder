import difflib
import os
import re
from contextlib import ExitStack
from pathlib import Path
from typing import BinaryIO, NotRequired, TypedDict

from app.security.sandbox.resources import file_writes
from app.execution.snapshots import writing


class TextEdit(TypedDict):
    relative_path: str
    old_text: str
    new_text: str
    start_line: NotRequired[int]
    end_line: NotRequired[int]


def _line_number_at(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _closest_block_hint(original: str, old_text: str, base_line: int = 1) -> str:
    orig_lines = original.splitlines()
    old_lines = old_text.splitlines()
    if not orig_lines or not old_lines or len(orig_lines) > 10000:
        return ""
    window = len(old_lines)
    target_norm = "\n".join(line.strip() for line in old_lines)
    first_norm = old_lines[0].strip()
    best_ratio = 0.0
    best_idx = -1
    step = 1
    for i in range(0, max(1, len(orig_lines) - window + 1), step):
        if first_norm and len(orig_lines) > 400:
            # Fast pre-filter for large files when first line is non-empty.
            cand_first = orig_lines[i].strip()
            if first_norm[:20] not in cand_first and difflib.SequenceMatcher(None, first_norm, cand_first).quick_ratio() < 0.55:
                continue
        candidate = "\n".join(line.strip() for line in orig_lines[i : i + window])
        ratio = difflib.SequenceMatcher(None, target_norm, candidate).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_idx = i
    if best_idx < 0 or best_ratio < 0.45:
        return ""
    start = base_line + best_idx
    end = start + min(window, len(orig_lines) - best_idx) - 1
    preview = orig_lines[best_idx].strip()[:100]
    return f"；最接近位置约为第 {start}-{end} 行（相似度 {best_ratio:.0%}，首行：{preview!r}）"


def _suggest_similar_path(root: Path, relative_path: str) -> str:
    needle = Path(relative_path).as_posix().lstrip("./")
    if not needle:
        return ""
    hits: list[str] = []
    for current_dir, dirs, filenames in root.walk():
        dirs[:] = [
            d for d in dirs
            if d not in {".git", ".venv", "venv", ".repocoder_deps", "__pycache__", "node_modules"}
        ]
        for filename in filenames:
            rel = (current_dir / filename).relative_to(root).as_posix()
            if rel.endswith("/" + needle) or rel == needle:
                hits.append(rel)
                if len(hits) >= 3:
                    return f"（仓库内存在相近路径：{', '.join(hits)}）"
    return f"（仓库内存在相近路径：{', '.join(hits)}）" if hits else ""


def _replace_once(
    original: str,
    old_text: str,
    new_text: str,
    start_line: int | None = None,
    end_line: int | None = None,
) -> str:
    """只计算替换后的内容，不写文件。支持可选 1-indexed 行范围限定。"""
    if not old_text:
        raise ValueError("旧文本不能为空")

    prefix = ""
    suffix = ""
    search_body = original
    base_line = 1

    if start_line is not None or end_line is not None:
        lines = original.splitlines(keepends=True)
        total = len(lines)
        lo = 1 if start_line is None else start_line
        hi = total if end_line is None else end_line
        if lo < 1 or hi < lo or lo > max(total, 1):
            raise ValueError(
                f"行范围不合法：start_line={start_line}, end_line={end_line}（文件共 {total} 行）"
            )
        prefix = "".join(lines[: lo - 1])
        search_body = "".join(lines[lo - 1 : hi])
        suffix = "".join(lines[hi:])
        base_line = lo

    normalized_old = old_text.replace("\r\n", "\n").replace("\r", "\n")
    parts = [re.escape(part) for part in normalized_old.split("\n")]
    pattern = re.compile(r"(?:\r\n|\n|\r)".join(parts))
    matches = list(pattern.finditer(search_body))

    if len(matches) == 0:
        hint = _closest_block_hint(search_body, normalized_old, base_line=base_line)
        if not hint and len(original) > 2_000_000 and start_line is None and end_line is None:
            hint = "（大文件建议传入 start_line/end_line 限定范围以提高定位准确性）"
        raise ValueError(f"旧文本匹配了 0 处，要求恰好匹配 1 处{hint}")
    if len(matches) > 1:
        hit_lines = [str(base_line - 1 + _line_number_at(search_body, m.start())) for m in matches[:8]]
        more = "..." if len(matches) > 8 else ""
        raise ValueError(
            f"旧文本匹配了 {len(matches)} 处（第 {', '.join(hit_lines)}{more} 行），请补充上下文或传入 start_line/end_line 限定范围"
        )

    match = matches[0]
    first_ending = re.search(r"\r\n|\n|\r", original)
    newline = first_ending.group() if first_ending else "\n"

    normalized_new = new_text.replace("\r\n", "\n").replace("\r", "\n")
    replacement = normalized_new.replace("\n", newline)

    updated_body = search_body[:match.start()] + replacement + search_body[match.end():]
    return prefix + updated_body + suffix


def _open_for_update(path: Path) -> BinaryIO:
    """Keep other Windows writers and renames out during verification and write."""
    from _winapi import CloseHandle, CreateFile
    import msvcrt

    # GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ, OPEN_EXISTING
    handle = CreateFile(str(path), 0xC0000000, 1, 0, 3, 0x80, 0)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)
    except BaseException:
        CloseHandle(handle)
        raise
    return os.fdopen(fd, "r+b")


def _edit_summary(relative_path: str, before: str, after: str) -> str:
    before_lines = before.splitlines()
    after_lines = after.splitlines()
    delta = len(after_lines) - len(before_lines)
    delta_str = f"+{delta}" if delta > 0 else str(delta)
    diff_lines = list(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=f"a/{relative_path}",
            tofile=f"b/{relative_path}",
            n=2,
            lineterm="",
        )
    )
    # Find first changed hunk line range in the new file for quick navigation.
    loc = ""
    for line in diff_lines:
        if line.startswith("@@ "):
            m = re.search(r"\+(\d+)(?:,(\d+))?", line)
            if m:
                start = int(m.group(1))
                count = int(m.group(2)) if m.group(2) is not None else 1
                end = start + max(count - 1, 0)
                loc = f"第 {start}-{end} 行，"
            break
    header = f"已修改 {relative_path}（{loc}行数变化 {delta_str}，共 {len(after_lines)} 行）"
    if not diff_lines:
        return header
    body = "\n".join(diff_lines[2:])
    if len(body) > 1500:
        body = body[:1500] + "\n...[diff 已截断]"
    return f"{header}\n{body}"


def replace_text(
    root: Path,
    relative_path: str,
    old_text: str,
    new_text: str,
    start_line: int | None = None,
    end_line: int | None = None,
) -> str:
    edit: TextEdit = {
        "relative_path": relative_path,
        "old_text": old_text,
        "new_text": new_text,
    }
    if start_line is not None:
        edit["start_line"] = start_line
    if end_line is not None:
        edit["end_line"] = end_line
    target = (root.resolve(strict=True) / relative_path).resolve()
    before = target.read_text(encoding="utf-8") if target.is_file() else ""
    apply_edits(root, [edit])
    after = target.read_text(encoding="utf-8") if target.is_file() else ""
    return _edit_summary(relative_path, before, after)


def apply_edits(root: Path, edits: list[TextEdit]) -> list[str]:
    if not edits:
        raise ValueError("编辑列表不能为空")

    root = root.resolve(strict=True)
    targets = [(root / edit["relative_path"]).resolve() for edit in edits]
    original: dict[Path, bytes] = {}
    staged: dict[Path, str] = {}
    with file_writes(root, targets) as ordered:
        # Apply repeated edits to one file in the caller's order.
        for index, (target, edit) in enumerate(zip(targets, edits), start=1):
            relative_path = edit["relative_path"]
            if target not in staged:
                if not target.is_file():
                    suggestion = _suggest_similar_path(root, relative_path)
                    raise FileNotFoundError(f"{relative_path}{suggestion}")
                original[target] = target.read_bytes()
                staged[target] = original[target].decode("utf-8")
            try:
                staged[target] = _replace_once(
                    staged[target],
                    edit["old_text"],
                    edit["new_text"],
                    start_line=edit.get("start_line"),
                    end_line=edit.get("end_line"),
                )
            except ValueError as error:
                raise ValueError(
                    f"第 {index} 处编辑失败（{relative_path}）：{error}"
                ) from error

        # Shells do not participate in per-file locks. Validate the whole batch
        # with write handles held before changing even the first file.
        encoded = {path: text.encode("utf-8") for path, text in staged.items()}
        with ExitStack() as stack:
            streams = {}
            for target in ordered:
                if target.resolve(strict=True) != target:
                    raise ValueError("编辑时文件路径发生变化，请重新读取")
                stream = stack.enter_context(_open_for_update(target))
                if stream.read() != original[target]:
                    raise ValueError(f"编辑时文件已变化，请重新读取：{target.relative_to(root)}")
                streams[target] = stream
            for target, stream in streams.items():
                with writing(root, target, original[target], encoded[target]):
                    stream.seek(0)
                    stream.write(encoded[target])
                    stream.truncate()
                    stream.flush()

    return [str(target.relative_to(root)) for target in staged]


def create_file(root: Path, relative_path: str, content: str) -> str:
    root = root.resolve(strict=True)
    target = (root / relative_path).resolve()
    with file_writes(root, [target]):
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as file:
            data = content.encode("utf-8")
            with writing(root, target, None, data):
                file.write(data)
                file.flush()

    return f"已创建 {relative_path}"
