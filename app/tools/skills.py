from langchain.tools import ToolRuntime, tool

from app.agent.context import WorkspaceContext
from app.integrations.skills import (
    create_task_skill,
    load_skill,
    read_skill_resource,
    revise_user_skill,
)


@tool("create_task_skill")
def create_task_skill_tool(
    name: str, description: str, instructions: str, runtime: ToolRuntime[WorkspaceContext],
) -> str:
    """记录当前长任务中已验证且还会重复的流程。名称用小写字母、数字和连字符，正文填写使用条件与操作步骤，避免记录密钥和私有原始数据。任务验收通过后将自动评估并晋升为持久化用户 Skill。"""
    task_id = runtime.context.task_id
    if task_id is None:
        raise ValueError("只有长任务可以创建任务专属 Skill")
    create_task_skill(task_id, name, description, instructions)
    return f"已为当前任务保存 Skill {name}，后续可用 load_skill 读取；任务验收通过后将自动评估晋升。"


@tool("revise_user_skill")
def revise_user_skill_tool(
    name: str,
    description: str,
    instructions: str,
    reason: str = "",
    runtime: ToolRuntime[WorkspaceContext] = None,
) -> dict:
    """原地修订已持久化的用户 Skill 或当前任务中已有的 Skill（无需另建 -v2 副本）；修正错误步骤后恢复其评估分以便重新验证。禁止写入密钥或私有原始数据。"""
    if runtime is None or runtime.context.task_id is None:
        raise ValueError("只有长任务可以修订 Skill")
    entry = revise_user_skill(
        name, description, instructions, reason=reason, task_id=runtime.context.task_id
    )
    return {
        "name": name,
        "scope": entry.get("scope", "user"),
        "status": entry["status"],
        "score": entry["score"],
        "revisions": entry["revisions"],
        "message": f"已修订 Skill {name}，当前评估分 {entry['score']:.2f}（第 {entry['revisions']} 次修订）。",
    }


@tool("load_skill")
def load_skill_tool(name: str, runtime: ToolRuntime[WorkspaceContext]) -> dict:
    """读取当前运行可用的 Skill。先根据系统消息中的名称与描述选择。"""
    return load_skill(name, task_id=runtime.context.task_id)


@tool("read_skill_resource")
def read_skill_resource_tool(
    name: str,
    relative_path: str,
    runtime: ToolRuntime[WorkspaceContext],
    start_char: int = 0,
    max_chars: int = 12_000,
) -> dict:
    """读取已选 Skill 目录中的文本参考资料；不会执行脚本。"""
    return read_skill_resource(name, relative_path, start_char, max_chars,
                               task_id=runtime.context.task_id)
