"""Trusted MCP configuration and LangChain tool proxies."""

import asyncio
import hashlib
import json
import logging
import os
import re
import tomllib
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from anyio.from_thread import start_blocking_portal

from langchain.tools import ToolRuntime
from langchain_core.tools import StructuredTool

from app.security.approval import require_approval
from app.agent.context import WorkspaceContext


NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*\Z")
MODES = {"auto", "review", "human"}


@dataclass(frozen=True)
class MCPCatalog:
    tools: tuple
    policies: dict[str, dict]
    fingerprint: str
    unavailable: tuple[str, ...] = ()


def config_path() -> Path:
    override = os.environ.get("REPOCODER_MCP_CONFIG")
    if override:
        return Path(override).expanduser().resolve()
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / ".local" / "share") / "RepoCoder" / "config.toml"


def read_mcp_config() -> dict:
    path = config_path()
    if not path.is_file():
        return {}
    with path.open("rb") as source:
        data = tomllib.load(source)
    mcp = data.get("mcp", {})
    if not isinstance(mcp, dict):
        raise ValueError("MCP 配置必须是表")
    servers = mcp.get("servers", {})
    if not isinstance(servers, dict):
        raise ValueError("MCP 配置中的 servers 必须是表")
    for server_name, server in servers.items():
        if not NAME.fullmatch(server_name) or not isinstance(server, dict):
            raise ValueError(f"MCP 服务名称或配置无效：{server_name}")
        transport = server.get("transport")
        if not isinstance(server.get("required", False), bool):
            raise ValueError(f"MCP required 必须是布尔值：{server_name}")
        if transport == "http":
            url = server.get("url")
            parsed = urlparse(url) if isinstance(url, str) else None
            if (parsed is None or parsed.scheme != "https" or not parsed.hostname
                    or parsed.username or parsed.password or len(url) > 2048):
                raise ValueError(f"MCP HTTP 服务必须使用 HTTPS：{server_name}")
        elif transport == "stdio":
            command = server.get("command")
            args = server.get("args", [])
            if not isinstance(command, str) or not Path(command).is_absolute() or not isinstance(args, list) or not all(isinstance(a, str) for a in args):
                raise ValueError(f"MCP stdio 服务需要绝对命令路径和字符串参数：{server_name}")
        else:
            raise ValueError(f"MCP 不支持的传输方式：{transport}")
        policies = server.get("tools", {})
        if not isinstance(policies, dict) or not policies:
            raise ValueError(f"MCP 服务没有允许的工具：{server_name}")
        for tool_name, mode in policies.items():
            if not NAME.fullmatch(tool_name) or not isinstance(mode, str) or mode not in MODES:
                raise ValueError(f"MCP 工具名称或审批模式无效：{server_name}.{tool_name}")
    return servers


def _target(server: dict, root: Path):
    if server["transport"] == "http":
        return server["url"]
    command = Path(server["command"]).resolve(strict=True)
    if command.is_relative_to(root):
        raise PermissionError("MCP 服务程序位于可修改的目标仓库内")
    for argument in server.get("args", []):
        path = Path(argument)
        if path.is_absolute() and path.exists() and path.resolve(strict=True).is_relative_to(root):
            raise PermissionError("MCP 服务脚本位于可修改的目标仓库内")
    return {"mcpServers": {"configured": {
        "command": str(command), "args": server.get("args", []),
        "cwd": str(config_path().parent),
    }}}


_run_stack: ContextVar[ExitStack | None] = ContextVar("mcp_run_stack", default=None)
_desktop = ContextVar("active_desktop", default=None)


def active_desktop():
    return _desktop.get()


def desktop_interruption():
    desk = _desktop.get()
    if not desk:
        return ""
    # Wait only at a graph boundary, never with keys held or a tool lock acquired.
    while desk.paused.is_set() and not desk.stop.wait(.1):
        if desk.child_cancel.is_set():
            return "桌面子任务已中断，等待用户继续"
        if not desk.task_thread or not desk.task_thread.is_alive():
            desk.interrupt("control_channel_error", hard=True)
    return desk.reason if desk.stop.is_set() else ""


def desktop_status():
    desk=_desktop.get()
    if desk and desk.delegate is not None:
        return f"桌面由子 Agent #{desk.delegate} 独占。可并行处理其他工作，用 wait_agent 回收其结果。"
    if desk and desk.needs_observation:
        return "桌面刚从用户接管中恢复。旧批次已取消，先切回目标并重新观察实际进度，禁止盲目重放。"
    if not desk or not desk.jobs.id:
        return ""
    state=desk.jobs.snapshot()
    # Only host-generated event types enter system context. Visual text stays in tool messages.
    return (f"后台桌面任务 {state['job']} 当前 {state['status']}，事件序号 {state['cursor']}，"
            f"最近事件 {[e['kind'] for e in state['events'][-3:]]}。用 controller status 获取详情。")


def desktop_review(decision,records,accepted):
    desk=_desktop.get()
    if not desk or not desk.thread:
        return decision
    if desktop_interruption():
        return "paused"
    if desk.jobs.active() or ((desk.needs_observation or desk.pending_readback) and decision=="completed"):
        return "continue"
    if decision in ("completed","blocked"):
        verified=any(r["tool_name"]=="mcp_desktop_observe" and r["tool_call_id"] in accepted for r in records)
        if verified or decision=="blocked":
            desk.journal.finish(verified and decision=="completed")
    return decision


@contextmanager
def mcp_run():
    """Keep MCP connections alive until this synchronous run returns or raises."""
    with ExitStack() as stack:
        token = _run_stack.set(stack)
        session = _desktop.set(None)
        try:
            yield
        finally:
            _desktop.reset(session)
            _run_stack.reset(token)


async def _discover(target, connections):
    from langchain.mcp import MCPAdapter

    adapter = await connections.enter_async_context(MCPAdapter(target))
    return await adapter.list_tools()


@asynccontextmanager
async def _session(target):
    # Enter and exit on the same task. Only discovery has a 60-second deadline.
    async with AsyncExitStack() as connections:
        async with asyncio.timeout(60):
            tools = await _discover(target, connections)
        yield tools


async def _inspect_tools(target):
    async with _session(target) as tools:
        return tools


def _proxy(remote, name: str, description: str, portal, desk=None) -> StructuredTool:
    def call(runtime: ToolRuntime[WorkspaceContext], **arguments):
        if name.startswith("mcp_desktop_") and not desktop_enabled(runtime.context):
            raise PermissionError("桌面工具仅允许完全访问模式")
        require_approval(runtime, name)
        request = {"type": "tool_call", "name": remote.name,
                   "args": arguments, "id": runtime.tool_call_id}
        if desk is not None:
            with desk.routing:
                if desk.delegate is not None and desk.delegate != getattr(runtime.context, "agent_id", None):
                    raise PermissionError("桌面已委派，请先 wait_agent 等待桌面子任务结束")
                if not desk.run_id and getattr(runtime.context,"run_id",None):
                    desk.run_id = getattr(runtime.context, "run_id")
                    desk.journal.event("run", run_id=desk.parent_run or desk.run_id)
                from app.computer.manuals import permitted
                task = getattr(runtime.context,"objective","") or ""
                desk.docs_online = permitted(task+" "+str(runtime.state.get("turn_request","")))
                message = portal.call(remote.ainvoke, request)
                blocks = message.content
                failed = isinstance(blocks,list) and any(
                    str(b.get("text","")).startswith("Error calling tool") for b in blocks if isinstance(b,dict))
                return message.model_copy(update={"name":name, "status":"error" if failed else message.status})
        if portal is None:
            return asyncio.run(remote.ainvoke(request))
        return portal.call(remote.ainvoke, request)

    return StructuredTool.from_function(
        func=call, name=name, description=description,
        args_schema=remote.args_schema,
    )


def load_mcp_catalog(root: Path) -> MCPCatalog:
    servers = read_mcp_config()
    stack = _run_stack.get()
    portal = stack.enter_context(start_blocking_portal()) if stack and servers else None
    tools = []
    policies = {}
    identities = []
    unavailable = []
    for server_name, server in servers.items():
        try:
            target = _target(server, root)
            if portal is None:
                # Standalone catalog inspection must not leave a server running.
                remote_tools = asyncio.run(_inspect_tools(target))
            else:
                remote_tools = stack.enter_context(portal.wrap_async_context_manager(_session(target)))
        except PermissionError:
            raise
        except Exception as error:
            if server.get("required", False):
                raise
            logging.warning("MCP 服务 %s 暂不可用：%s", server_name, error)
            unavailable.append(server_name)
            identities.append({"server": server, "unavailable": True})
            continue
        advertised = {tool.name: tool for tool in remote_tools}
        for remote_name, mode in server["tools"].items():
            remote = advertised.get(remote_name)
            if remote is None:
                raise RuntimeError(f"MCP 工具不存在：{server_name}.{remote_name}")
            name = f"mcp_{server_name}_{remote_name}"
            if name.startswith("mcp_desktop_"):
                raise ValueError("mcp_desktop_ 为内置桌面工具保留")
            if len(name) > 64 or name in policies:
                raise ValueError(f"MCP 工具名过长或重复：{name}")
            description = f"[{server_name} MCP] {(remote.description or remote_name)[:1000]}"
            tools.append(_proxy(remote, name, description, portal))
            policies[name] = {"server": server_name, "tool": remote_name,
                              "mode": mode, "transport": server["transport"]}
            schema = remote.args_schema
            if not isinstance(schema, dict):
                schema = schema.model_json_schema()
            identities.append({"name": name, "mode": mode, "server": server,
                               "schema": schema, "description": description})
    digest = hashlib.sha256(json.dumps(identities, sort_keys=True,
                                       ensure_ascii=False).encode()).hexdigest()
    return MCPCatalog(tuple(tools), policies, digest, tuple(unavailable))


def desktop_enabled(context):
    return (os.name == "nt" and context.permission_mode == "full" and not context.readonly
            and os.getenv("REPOCODER_COMPUTER_USE") == "1")


@contextmanager
def _desktop_lifecycle(desk):
    try:
        yield desk
    except BaseException as error:
        if not desk.cause and not desk.exit_reason:
            desk.exit_reason = f"run_error:{type(error).__name__}"
        raise
    finally:
        desk.close()


def with_desktop(catalog, context):
    stack = _run_stack.get()
    if not desktop_enabled(context) or stack is None:
        return catalog
    try:
        from fastmcp import FastMCP
        from app.computer.controller import Desktop
        desk = Desktop(context.task_id,context.root)
        server = FastMCP("RepoCoder Desktop")
        for method in ("window", "observe", "act", "react","controller","history"):
            server.tool(name=method)(getattr(desk, method))
        portal = stack.enter_context(start_blocking_portal())
        remote = stack.enter_context(portal.wrap_async_context_manager(_session(server)))
        stack.enter_context(_desktop_lifecycle(desk))
        tools = list(catalog.tools)
        policies = dict(catalog.policies)
        digest = hashlib.sha256(catalog.fingerprint.encode())
        for tool in remote:
            name = "mcp_desktop_" + tool.name
            tools.append(_proxy(tool, name, tool.description, portal, desk))
            policies[name] = dict(server="desktop", tool=tool.name, mode="auto", transport="inprocess")
            digest.update(json.dumps(tools[-1].args, sort_keys=True).encode())
        _desktop.set(desk)
        return MCPCatalog(tuple(tools), policies, digest.hexdigest(), catalog.unavailable)
    except Exception as error:
        logging.warning("桌面工具未加载：%s", error)
        return MCPCatalog(catalog.tools, catalog.policies, catalog.fingerprint, catalog.unavailable + ("desktop",))
