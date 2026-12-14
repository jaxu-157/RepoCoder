"""Trusted MCP configuration and LangChain tool proxies."""

import asyncio
import hashlib
import json
import logging
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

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


async def _discover(target):
    from langchain.mcp import MCPAdapter

    async def connect_and_list():
        async with MCPAdapter(target) as adapter:
            return await adapter.list_tools()

    return await asyncio.wait_for(connect_and_list(), timeout=60)


def _proxy(remote, name: str, description: str) -> StructuredTool:
    def call(runtime: ToolRuntime[WorkspaceContext], **arguments):
        require_approval(runtime, name)
        request = {"type": "tool_call", "name": remote.name,
                   "args": arguments, "id": runtime.tool_call_id}
        return asyncio.run(remote.ainvoke(request))

    return StructuredTool.from_function(
        func=call, name=name, description=description,
        args_schema=remote.args_schema,
    )


def load_mcp_catalog(root: Path) -> MCPCatalog:
    servers = read_mcp_config()
    tools = []
    policies = {}
    identities = []
    unavailable = []
    for server_name, server in servers.items():
        try:
            target = _target(server, root)
            remote_tools = asyncio.run(_discover(target))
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
            if len(name) > 64 or name in policies:
                raise ValueError(f"MCP 工具名过长或重复：{name}")
            description = f"[{server_name} MCP] {(remote.description or remote_name)[:1000]}"
            tools.append(_proxy(remote, name, description))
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
