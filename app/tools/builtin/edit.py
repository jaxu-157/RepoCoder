import os
import re
from contextlib import ExitStack
from pathlib import Path
from typing import BinaryIO, TypedDict

from app.security.sandbox.resources import file_writes
from app.execution.snapshots import writing


class TextEdit(TypedDict):
    relative_path: str
    old_text: str
    new_text: str


def _replace_once(original: str, old_text: str, new_text: str) -> str:
    """只计算替换后的内容，不写文件。"""
    if not old_text:
        raise ValueError("旧文本不能为空")

    normalized_old = old_text.replace("\r\n", "\n").replace("\r", "\n")
    parts = [re.escape(part) for part in normalized_old.split("\n")]
    pattern = re.compile(r"(?:\r\n|\n|\r)".join(parts))
    matches = list(pattern.finditer(original))

    if len(matches) != 1:
        raise ValueError(f"旧文本匹配了 {len(matches)} 处，要求恰好匹配 1 处")

    match = matches[0]
    first_ending = re.search(r"\r\n|\n|\r", original)
    newline = first_ending.group() if first_ending else "\n"

    normalized_new = new_text.replace("\r\n", "\n").replace("\r", "\n")
    replacement = normalized_new.replace("\n", newline)

    return original[:match.start()] + replacement + original[match.end():]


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


def replace_text(
    root: Path,
    relative_path: str,
    old_text: str,
    new_text: str,
) -> str:
    apply_edits(root, [TextEdit(relative_path=relative_path, old_text=old_text,
                                new_text=new_text)])
    return f"已修改 {relative_path}"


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
                    raise FileNotFoundError(relative_path)
                original[target] = target.read_bytes()
                staged[target] = original[target].decode("utf-8")
            try:
                staged[target] = _replace_once(
                    staged[target], edit["old_text"], edit["new_text"]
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
