"""Task-scoped control tools. Child and supervisor models never receive this registry."""
import time
from typing import Literal

from langchain.tools import ToolRuntime, tool
from app.agent.context import WorkspaceContext
from app.agent.assistants import spawn, children, child, notify_child
from app.config import MAX_COMMAND_SECONDS, MAX_CHILD_MODEL_CALLS
from app.execution.jobs import job_info, JobStopped, wake_for_deadline
from app.persistence.coordination import rows, control, stop_requested, inbox


def _wait(ctx, fetch, seconds, *, watch_deadline=False):
    if not 0 <= seconds <= MAX_COMMAND_SECONDS:
        raise ValueError(f"等待时间应为 0 到 {MAX_COMMAND_SECONDS} 秒")
    end = time.monotonic()+seconds
    while True:
        result = fetch()
        if result["status"] not in ("queued","starting","running","stopping"):
            return result
        if stop_requested(ctx.task_id):
            raise JobStopped("用户已暂停")
        if inbox(ctx.task_id):
            return {**result,"pending_user_message":True}
        if watch_deadline and wake_for_deadline(ctx, result):
            return {**result, "wake_reason":"deadline_near",
                    "advice":"进程仍在运行。核对进度和剩余时间，需要时立即用 extend_job 延时，勿重复启动。"}
        if time.monotonic() >= end:
            return {**result, "wake_reason":"wait_elapsed"}
        time.sleep(min(.5,max(0,end-time.monotonic())))


@tool
def spawn_agent(task:str,runtime:ToolRuntime[WorkspaceContext],
                sandbox:Literal["inherit","readonly","isolated"]="inherit",budget:int=MAX_CHILD_MODEL_CALLS,
                profile:Literal["general","coding","research","computer_use"]="general")->dict:
    """由执行 Agent 分派独立子任务。task 应写明必要背景、目标、边界和验证要求，子 Agent 不继承对话。最多 6 个并发，每个预算 1 到 100 次，默认 100 次，共享执行总预算与单轮预算。inherit 复用权限，readonly 禁网只读，isolated 独立身份仍共用仓库。research 只读无命令，coding 用仓库工具，computer_use 仅桌面，须完全访问和 inherit，独占至结束。"""
    return spawn(runtime.context,task,sandbox,budget,profile)


@tool
def list_agents(runtime:ToolRuntime[WorkspaceContext])->list:
    """列出本任务近期子 Agent、运行状态和结果摘要。"""
    return children(runtime.context.task_id)


@tool
def send_message(agent_id:int,message:str,runtime:ToolRuntime[WorkspaceContext])->str:
    """给本轮运行中的子 Agent 补充要求，下次模型调用前接收。"""
    return notify_child(runtime.context,agent_id,message)


@tool
def wait_agent(agent_id:int,runtime:ToolRuntime[WorkspaceContext],seconds:int=600)->dict:
    """等待本轮子 Agent 并读取结论。等待本身不调用模型，用户补充要求时提前返回。"""
    return _wait(runtime.context,lambda:child(runtime.context,agent_id),seconds)


@tool
def interrupt_agent(agent_id:int,runtime:ToolRuntime[WorkspaceContext])->str:
    """中断本轮指定子 Agent 及其命令。"""
    return notify_child(runtime.context,agent_id)


@tool
def list_jobs(runtime:ToolRuntime[WorkspaceContext])->list:
    """列出当前任务的活跃和最近作业，deadline 是超时截止时间。"""
    return rows("""SELECT id,run_id,label,status,started,deadline,executable FROM jobs
                WHERE task_id=? ORDER BY (finished IS NULL) DESC,id DESC LIMIT 20""",runtime.context.task_id)


@tool
def get_job_status(job_id:int,runtime:ToolRuntime[WorkspaceContext])->dict:
    """查询作业状态、解释器和最近输出。"""
    return job_info(runtime.context.task_id,job_id)


@tool
def read_job_output(job_id:int,runtime:ToolRuntime[WorkspaceContext])->dict:
    """获取作业缓存的输出和退出码。"""
    return job_info(runtime.context.task_id,job_id)


@tool
def wait_job(job_id:int,runtime:ToolRuntime[WorkspaceContext],seconds:int=7200)->dict:
    """等待作业、用户消息或截止预警。seconds 仅控制等待，等待结束不会停止作业。deadline_near 时评估是否 extend_job。"""
    return _wait(runtime.context,lambda:job_info(runtime.context.task_id,job_id),seconds,watch_deadline=True)


def _control(ctx,jid,action,seconds=0):
    if not rows("""SELECT id FROM jobs WHERE id=? AND task_id=? AND
        (run_id=? OR agent_id IN (SELECT id FROM agents WHERE parent_run_id=?))""",
        jid,ctx.task_id,ctx.run_id,ctx.run_id):
        raise ValueError("只能控制自己或本轮子 Agent 的命令")
    return control(ctx.task_id,jid,action,seconds)


@tool
def stop_job(job_id:int,runtime:ToolRuntime[WorkspaceContext])->str:
    """停止本轮指定作业，不中断其他作业。"""
    return _control(runtime.context,job_id,"stop")


@tool
def extend_job(job_id:int,seconds:int,runtime:ToolRuntime[WorkspaceContext])->str:
    """将本轮运行中作业的时限增加 1 至 86400 秒，到期后无法延长。"""
    return _control(runtime.context,job_id,"extend",seconds)


PARALLEL_TOOLS=[spawn_agent,list_agents,send_message,wait_agent,interrupt_agent,list_jobs,
                get_job_status,read_job_output,wait_job,stop_job,extend_job]
