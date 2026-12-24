from app.agent.context import WorkspaceContext
from app.tools.knowledge import KNOWLEDGE
from app.tools.dynamic.adapter import make_task_tool
from app.tools.dynamic.promotion import shared_tool_specs
from app.tools.dynamic.store import load_active_tool_specs
from app.tools.builtin.agent_tools import (
    list_files_tool, read_file_tool, search_text_tool,
    git_status_tool, git_diff_tool, replace_text_tool,
    run_command_tool, create_file_tool, apply_edits_tool,
    read_webpage_tool, download_public_file_tool, read_pdf_page_tool, read_docx_tool,
    read_pptx_slide_tool,
)
from app.tools.parallel import PARALLEL_TOOLS
from app.tools.plan import update_plan_tool
from app.tools.dependencies import (
    install_dependency_tool, list_python_environments, inspect_python_environment,
    select_python_environment,
)
from app.tools.skills import (
    create_task_skill_tool,
    load_skill_tool,
    read_skill_resource_tool,
    revise_user_skill_tool,
)
from app.tools.external import (
    list_external_files_tool, read_external_file_tool, replace_external_text_tool,
)
from app.tools.reference import (
    list_reference_directories, list_reference_files, search_reference_text,
    read_reference_file, replace_reference_text, create_reference_file,
)
from app.tools.dynamic.management import (
    activate_task_tool_draft_tool,
    create_task_tool_draft_tool,
    revise_task_tool_draft_tool,
    save_task_tool_tests_tool,
)

BASE_TOOLS = [
    *KNOWLEDGE,
    list_files_tool, read_file_tool, search_text_tool,
    git_status_tool, git_diff_tool, replace_text_tool,
    run_command_tool, create_file_tool, apply_edits_tool,
    read_webpage_tool, download_public_file_tool, read_pdf_page_tool, read_docx_tool,
    read_pptx_slide_tool,
    load_skill_tool, read_skill_resource_tool,
    install_dependency_tool, list_python_environments, inspect_python_environment,
    select_python_environment,
]

TASK_CONTROL_TOOLS = [
    create_task_tool_draft_tool,
    revise_task_tool_draft_tool,
    save_task_tool_tests_tool,
    activate_task_tool_draft_tool,
]


def tools_for_context(context: WorkspaceContext) -> list:
    from .discovery import discovery
    tools = _registered(context)
    if context.task_id is not None:
        if any(t.name=="discover_tools" for t in tools):
            raise ValueError("保留工具名 discover_tools")
        tools.append(discovery(tools))
    return tools


def _registered(context: WorkspaceContext) -> list:
    tools = list(BASE_TOOLS)
    if context.task_id is not None:
        tools.extend([update_plan_tool, create_task_skill_tool, revise_user_skill_tool, *PARALLEL_TOOLS])
    if context.external_files:
        files = [grant for grant in context.external_files if grant.kind == "file"]
        directories = [grant for grant in context.external_files if grant.kind == "directory"]
        if files:
            tools.extend([list_external_files_tool, read_external_file_tool])
            if any(grant.writable for grant in files):
                tools.append(replace_external_text_tool)
        if directories:
            tools.extend([list_reference_directories, list_reference_files,
                          search_reference_text, read_reference_file])
            if any(grant.writable for grant in directories):
                tools.extend([replace_reference_text, create_reference_file])
        if context.permission_mode != "full" or context.readonly:
            tools.extend(context.mcp_tools)
            return tools
    if context.task_id is not None:
        tools.extend(TASK_CONTROL_TOOLS)
    names = {tool.name for tool in tools}

    for spec in [*shared_tool_specs(), *load_active_tool_specs(context.task_id)]:
        if spec["name"] in names:
            raise ValueError(f"工具名重复：{spec['name']}")

        tool = make_task_tool(spec, context.root,
                              "ask" if context.readonly else context.permission_mode)
        tools.append(tool)
        names.add(tool.name)

    for tool in context.mcp_tools:
        if tool.name in names:
            raise ValueError(f"工具名重复：{tool.name}")
        tools.append(tool)
        names.add(tool.name)

    return tools
