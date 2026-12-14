from itertools import islice

from langchain.tools import ToolRuntime, tool

from app.agent.context import WorkspaceContext
from app.security.external_files import directory_entry, selected_directory
from app.tools.builtin.edit import create_file, replace_text
from app.tools.external import read_material


@tool
def list_reference_directories(runtime: ToolRuntime[WorkspaceContext]) -> list[dict]:
    """列出当前任务的参考目录、目录 ID 和读写权限。"""
    return [
        {"directory_id": index, "path": str(grant.path),
         "mode": "write" if grant.writable else "read"}
        for index, grant in enumerate(runtime.context.external_files)
        if grant.kind == "directory"
    ]


def _entries(root):
    for current, directories, names in root.walk(follow_symlinks=False):
        safe_dirs = []
        for name in sorted(directories):
            try:
                directory_entry(root, (current / name).relative_to(root).as_posix())
                safe_dirs.append(name)
            except (ValueError, OSError):
                continue
        directories[:] = safe_dirs
        for name in sorted(names):
            relative_path = (current / name).relative_to(root).as_posix()
            try:
                target = directory_entry(root, relative_path)
                if target.is_file():
                    yield relative_path, target
            except (ValueError, OSError):
                continue


@tool
def list_reference_files(runtime: ToolRuntime[WorkspaceContext], directory_id: int, offset: int = 0) -> dict:
    """按目录 ID 列出参考目录中的文件，每页最多 200 个。"""
    if offset < 0:
        raise ValueError("offset 不能为负数")
    root = selected_directory(runtime.context.external_files, directory_id)
    names = [name for name, _ in islice(_entries(root), offset, offset + 201)]
    return {"files": names[:200], "next_offset": offset + 200 if len(names) > 200 else None}


@tool
def search_reference_text(runtime: ToolRuntime[WorkspaceContext], directory_id: int, keyword: str) -> list[dict]:
    """在指定参考目录的前 5000 个文件中搜索 UTF-8 文本，最多返回 100 条。"""
    if not keyword:
        raise ValueError("关键词不能为空")
    root = selected_directory(runtime.context.external_files, directory_id)
    matches = []
    for relative_path, target in islice(_entries(root), 5000):
        try:
            if target.stat().st_size > 2_000_000:
                continue
            with target.open(encoding="utf-8") as stream:
                for number, line in enumerate(stream, 1):
                    if keyword in line:
                        matches.append({"file": relative_path, "line": number, "text": line.rstrip()[:1000]})
                        if len(matches) == 100:
                            return matches
        except (OSError, UnicodeError):
            continue
    return matches


@tool
def read_reference_file(
    runtime: ToolRuntime[WorkspaceContext], directory_id: int, relative_path: str,
    page_number: int = 1, slide_number: int = 1, start_line: int = 1,
    max_lines: int = 100, start_char: int = 0,
) -> dict:
    """读取参考目录内的相对路径，支持文本、PDF、DOCX 和 PPTX。"""
    root = selected_directory(runtime.context.external_files, directory_id)
    path = directory_entry(root, relative_path)
    return {"path": relative_path, "content": read_material(
        path, page_number, slide_number, start_line, max_lines, start_char,
    )}


@tool
def replace_reference_text(
    runtime: ToolRuntime[WorkspaceContext], directory_id: int,
    relative_path: str, old_text: str, new_text: str,
) -> str:
    """在用户授权读写的参考目录内修改现有 UTF-8 文本文件。"""
    root = selected_directory(runtime.context.external_files, directory_id, for_write=True)
    directory_entry(root, relative_path, for_write=True)
    return replace_text(root, relative_path, old_text, new_text)


@tool
def create_reference_file(
    runtime: ToolRuntime[WorkspaceContext], directory_id: int, relative_path: str, content: str,
) -> str:
    """在用户授权读写的参考目录内创建 UTF-8 文本文件。"""
    root = selected_directory(runtime.context.external_files, directory_id, for_write=True)
    directory_entry(root, relative_path, for_write=True)
    return create_file(root, relative_path, content)
