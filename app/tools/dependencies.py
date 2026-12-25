from typing import Literal
from langchain.tools import ToolRuntime, tool

from app.security.approval import require_approval
from app.agent.context import WorkspaceContext
from app.integrations.dependencies import install_dependency
from app.integrations.python_env import listing, choose, inspect_environment


@tool("list_python_environments")
def list_python_environments(runtime: ToolRuntime[WorkspaceContext]) -> dict:
    """列出可复用的项目、Conda、系统和受管环境，返回当前选择及构建信息。"""
    return listing(runtime.context.root)


@tool("inspect_python_environment")
def inspect_python_environment(runtime: ToolRuntime[WorkspaceContext], environment_id: str = "",
                               packages: list[str] | None = None) -> dict:
    """在沙箱中验证 Python、指定依赖版本及 CUDA 实际计算。默认检查当前环境。"""
    return inspect_environment(runtime.context.root, environment_id, packages or [])


@tool("select_python_environment")
def select_python_environment(environment_id: str, runtime: ToolRuntime[WorkspaceContext]) -> dict:
    """按 list_python_environments 返回的 id 为当前仓库保存解释器选择，auto 恢复自动选择。"""
    return choose(runtime.context.root, environment_id)


@tool("install_dependency")
def install_dependency_tool(package: str, runtime: ToolRuntime[WorkspaceContext],
                            variant: Literal["auto","cpu","cu121","cu124","cu126","cu128","cu130"]="auto") -> dict:
    """按包名或包名==版本复用依赖，缺少时在仓库外创建专属环境安装 wheel。仅 torch 可选 variant。"""
    full_access = (getattr(runtime.context, "permission_mode", "ask") == "full"
                   and not getattr(runtime.context, "readonly", False))
    if not full_access:
        require_approval(runtime, "install_dependency")
    if variant == "auto":
        return install_dependency(runtime.context.root, package)
    return install_dependency(runtime.context.root, package, variant)
