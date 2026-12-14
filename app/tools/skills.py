from langchain.tools import ToolRuntime, tool

from app.agent.context import WorkspaceContext
from app.integrations.skills import create_task_skill, load_skill, read_skill_resource


@tool("create_task_skill")
def create_task_skill_tool(
    name: str, description: str, instructions: str, runtime: ToolRuntime[WorkspaceContext],
) -> str:
    """记录当前长任务中已验证且还会重复的流程。名称用小写字母、数字和连字符，正文填写使用条件与操作步骤，避免记录密钥和私有原始数据。"""
    task_id = runtime.context.task_id
    if task_id is None:
        raise ValueError("只有长任务可以创建任务专属 Skill")
    create_task_skill(task_id, name, description, instructions)
    return f"已为当前任务保存 Skill {name}，后续可用 load_skill 读取。"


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
