"""Read-only tools shared by the parent and delegated runs."""
from typing import Literal
from langchain.tools import tool, ToolRuntime
from langchain_core.tools import StructuredTool
from app.agent.context import WorkspaceContext
from app.agent.context import artifacts
from app.agent.context.index import navigate
from app.agent.context.retrieval import search
from app.integrations.language import lookup


@tool
def read_artifact(artifact_id:int, runtime:ToolRuntime[WorkspaceContext], start_line:int=1,
                  count:int=50, keyword:str="", offset:int=0):
    """按行或关键词读取本任务的长输出；start_line 从 1 开始，count 范围为 1 到 200，offset >= 0 跳过行首字符。"""
    return artifacts.read(runtime.context,artifact_id,start_line,count,keyword,offset)


@tool
def code_map(runtime:ToolRuntime[WorkspaceContext], path:str="", offset:int=0, limit:int=40):
    """按路径前缀查看仓库符号地图，包含类、方法、导入、文档标题和位置。"""
    return navigate(runtime.context.root,"map",path=path,offset=offset,limit=limit)


@tool
def code_symbol(symbol:str, action:Literal["definition","references","callers","source"],
                runtime:ToolRuntime[WorkspaceContext], path:str="", offset:int=0, limit:int=20):
    """按名称或 Class.method 定位定义、引用候选、调用方或源码片段。修改前核对最新原文。"""
    return navigate(runtime.context.root,action,symbol,path,offset,limit)


@tool
def code_lsp(path:str, action:Literal["definition","references","diagnostics"],
             runtime:ToolRuntime[WorkspaceContext], line:int=1, column:int=1):
    """Python 语言服务。定义和引用使用从 1 开始的行和 UTF-16 列。缺少服务时用 code_symbol。"""
    return lookup(runtime.context.root,action,path,line,column)


@tool
def code_search(query:str,runtime:ToolRuntime[WorkspaceContext],limit:int=8,
                mode:Literal["lexical","structure","hybrid"]="hybrid",path:str=""):
    """按自然语言检索本仓库代码与文档，可选 path 限定目录或文件前缀，返回路径、版本、行号、片段和各召回通道排名。"""
    return search(runtime.context.root,query,limit,mode,path=path)


KNOWLEDGE = [read_artifact,code_map,code_symbol,code_lsp,code_search]


def for_child(ctx):
    from types import SimpleNamespace
    runtime = SimpleNamespace(context=ctx)
    def bind(item):
        def invoke(**kwargs):
            return item.func(runtime=runtime,**kwargs)
        return StructuredTool.from_function(invoke,name=item.name,description=item.description,
                                            args_schema=item.tool_call_schema)
    return [bind(item) for item in KNOWLEDGE]
