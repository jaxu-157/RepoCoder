from langchain.tools import ToolRuntime, tool

from app.agent.context import WorkspaceContext
from app.security.external_files import selected_file
from app.tools.builtin.docx import read_docx
from app.tools.builtin.edit import replace_text
from app.tools.builtin.files import read_file
from app.tools.builtin.pdf import read_pdf_page
from app.tools.builtin.pptx import read_pptx_slide


@tool("list_external_files")
def list_external_files_tool(runtime: ToolRuntime[WorkspaceContext]) -> list[dict]:
    """列出用户为本次任务指定的仓库外文件及其读取或修改权限。"""
    return [
        {
            "file_id": index,
            "path": str(grant.path),
            "mode": "write" if grant.writable else "read",
        }
        for index, grant in enumerate(runtime.context.external_files)
        if grant.kind == "file"
    ]


@tool("read_external_file")
def read_external_file_tool(
    file_id: int,
    runtime: ToolRuntime[WorkspaceContext],
    page_number: int = 1,
    slide_number: int = 1,
    start_line: int = 1,
    max_lines: int = 100,
    start_char: int = 0,
) -> dict:
    """读取用户指定的仓库外文件。先用 list_external_files 获取 file_id；PDF 用 page_number，PPTX 用 slide_number，文本用 start_line/max_lines。"""
    path = selected_file(runtime.context.external_files, file_id)
    content = read_material(path, page_number, slide_number, start_line, max_lines, start_char)
    return {"file_id": file_id, "path": str(path), "content": content}


def read_material(path, page_number, slide_number, start_line, max_lines, start_char):
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        content = read_pdf_page(path.parent, path.name, page_number, start_char)
    elif suffix == ".docx":
        content = read_docx(path.parent, path.name, start_char)
    elif suffix == ".pptx":
        content = read_pptx_slide(path.parent, path.name, slide_number, start_char)
    else:
        content = read_file(path.parent, path.name, start_line, max_lines)
    return content


@tool("replace_external_text")
def replace_external_text_tool(
    file_id: int,
    old_text: str,
    new_text: str,
    runtime: ToolRuntime[WorkspaceContext],
) -> str:
    """仅修改用户明确授予写权限的仓库外 UTF-8 文本文件；旧文本必须恰好出现一次。"""
    path = selected_file(runtime.context.external_files, file_id, for_write=True)
    if path.suffix.lower() in {".pdf", ".docx", ".pptx"}:
        raise ValueError("此工具只支持 UTF-8 文本文件")
    replace_text(path.parent, path.name, old_text, new_text)
    return f"已修改外部文件：{path}"
