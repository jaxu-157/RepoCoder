from langchain.tools import ToolRuntime, tool

from app.agent.context import WorkspaceContext
from app.tools.builtin.files import list_files, read_file, search_text
from app.tools.builtin.git import git_status, git_diff
from app.tools.builtin.edit import replace_text, create_file, TextEdit, apply_edits
from app.tools.builtin.shell import run_command
from app.tools.builtin.shell import run_host_command
from app.security.approval import classify_call, require_approval
from app.tools.builtin.web import download_public_file, read_webpage
from app.tools.builtin.pdf import read_pdf_page
from app.tools.builtin.docx import read_docx
from app.tools.builtin.pptx import read_pptx_slide



@tool("list_files")
def list_files_tool(runtime: ToolRuntime[WorkspaceContext]) -> list[str]:
    """列出当前工作仓库中的文件。"""
    return list_files(runtime.context.root)

@tool("read_file")
def read_file_tool(
    relative_path: str,
    runtime:ToolRuntime[WorkspaceContext],
    start_line: int = 1,
    max_lines: int = 100,
) -> list[dict]:
    """读取当前工作仓库中指定文件的若干行。"""
    return read_file(runtime.context.root, relative_path, start_line, max_lines)


@tool("search_text")
def search_text_tool(
    keyword: str,
    runtime: ToolRuntime[WorkspaceContext],
    max_results: int = 100,
) -> list[dict]:
    """在当前工作仓库的文本文件中搜索关键词。"""
    return search_text(runtime.context.root, keyword, max_results)


@tool("git_status")
def git_status_tool(runtime: ToolRuntime[WorkspaceContext]) ->str:
    """查看当前仓库中已修改、已暂存和未跟踪的文件。"""
    result = git_status(runtime.context.root)
    return result or "工作区没有文件变化"


@tool("git_diff")
def git_diff_tool(
    runtime: ToolRuntime[WorkspaceContext],
    staged: bool = False,
) -> str:
    """查看当前仓库的具体代码改动。staged=True查看已暂存的改动。"""
    result = git_diff(runtime.context.root, staged)
    return result or "这个范围没有代码改动"


@tool("replace_text")
def replace_text_tool(
    runtime: ToolRuntime[WorkspaceContext],
    relative_path: str,
    old_text: str,
    new_text: str,
) -> str:
    """在工作仓库的文件中替换文本；旧文本必须恰好出现一次。"""
    return replace_text(
        runtime.context.root,
        relative_path,
        old_text,
        new_text,
    )
    

@tool("run_command")
def run_command_tool(
    runtime: ToolRuntime[WorkspaceContext],
    argv: list[str],
    host_access: bool = False,
    reason: str = "",
    timeout_seconds: int | None = None,
    yield_time_ms: int | None = None,
    readonly: bool = False,
) -> dict:
    """执行 argv 命令。按需审批模式默认在 Windows 沙箱，完全访问模式默认在宿主机。长任务中 yield_time_ms=0..30000 可提前返回 job_id，省略则同步等待。readonly=True 使用仓库只读、无出站网络的沙箱。timeout_seconds 是命令硬时限，默认 14400 秒（可由环境覆盖），可指定 1 到 259200 秒。原样重试已超时的长命令需在 reason 说明恢复依据。按需审批模式仅在沙箱和受限工具无法完成时设置 host_access=True 并说明 reason，以请求人工审批。"""
    full_access = (getattr(runtime.context, "permission_mode", "ask") == "full"
                   and not getattr(runtime.context, "readonly", False))
    if host_access and getattr(runtime.context, "external_files", ()) and not full_access:
        raise PermissionError("附带外部资料时，只能在主仓库沙箱内运行命令")
    needs_approval = classify_call({
        "name": "run_command",
        "args": {"argv": argv, "host_access": host_access, "reason": reason},
    }, runtime.context) == "human"
    if not full_access and (host_access or needs_approval):
        require_approval(runtime, "run_command")
    from app.tools.builtin.shell import run_full_command
    function = (run_command if readonly else run_full_command) if full_access else (
        run_host_command if host_access else run_command)
    if getattr(runtime.context, "run_id", None) and runtime.context.task_id:
        from app.execution.jobs import Job
        job = Job(runtime, argv)
        job.readonly |= readonly
        job.check_retry(reason)
        if host_access and job.readonly and not full_access:
            raise PermissionError("只读模式不支持宿主命令")
        if host_access and yield_time_ms is not None and not full_access:
            raise ValueError("经审批的宿主命令只支持同步执行")
        return job.execute(function, runtime.context.root, argv, timeout_seconds, yield_time_ms)
    if readonly or yield_time_ms is not None:
        raise ValueError("异步作业和只读命令需要长任务")
    return function(runtime.context.root, argv, timeout_seconds)


@tool("create_file")
def create_file_tool(
    runtime: ToolRuntime[WorkspaceContext],
    relative_path: str,
    content: str,
) -> str:
    """在当前工作仓库创建新文件；如果文件已存在，则报错且不覆盖。"""
    return create_file(runtime.context.root, relative_path, content)


@tool("apply_edits")
def apply_edits_tool(
    edits: list[TextEdit],
    runtime: ToolRuntime[WorkspaceContext],
) -> list[str]:
    """按顺序修改一个或多个现有文件。每处编辑提供 relative_path、old_text 和 new_text；全部匹配成功后才写入。"""
    return apply_edits(runtime.context.root, edits)


@tool("read_webpage")
def read_webpage_tool(url: str) -> dict:
    """读取指定网页的标题和正文，用于查看用户提供的在线资料。"""
    return read_webpage(url)


@tool("download_public_file")
def download_public_file_tool(
    runtime: ToolRuntime[WorkspaceContext],
    url: str,
    relative_path: str,
    max_mb: int = 100,
) -> dict:
    """下载公开 URL 的文件到当前仓库。可用于真实数据集；已有文件不会被覆盖。无需宿主命令审批。"""
    return download_public_file(runtime.context.root, url, relative_path, max_mb)


@tool("read_pdf_page")
def read_pdf_page_tool(
    relative_path: str,
    runtime: ToolRuntime[WorkspaceContext],
    page_number: int = 1,
    start_char: int = 0,
) -> dict:
    """读取工作仓库内 PDF 的指定页；页码从 1 开始，可用 start_char 继续读取长页面。"""
    return read_pdf_page(
        runtime.context.root,
        relative_path,
        page_number,
        start_char,
    )
    
    
@tool("read_docx")
def read_docx_tool(
    relative_path: str,
    runtime: ToolRuntime[WorkspaceContext],
    start_char: int = 0,
) -> dict:
    """读取工作仓库内 DOCX 的段落和表格；可用 start_char 继续读取。"""
    return read_docx(runtime.context.root, relative_path, start_char)


@tool("read_pptx_slide")
def read_pptx_slide_tool(
    relative_path: str,
    runtime: ToolRuntime[WorkspaceContext],
    slide_number: int = 1,
    start_char: int = 0,
) -> dict:
    """读取工作仓库内 PPTX 的指定幻灯片文字和表格；编号从 1 开始。"""
    return read_pptx_slide(
        runtime.context.root,
        relative_path,
        slide_number,
        start_char,
    )
