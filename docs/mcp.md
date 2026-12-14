# MCP 工具接入

RepoCoder 是 MCP Host。工具配置保存在 `%LOCALAPPDATA%\RepoCoder\config.toml`，与目标仓库分离。可从仓库根目录的 `config.example.toml` 复制示例。`REPOCODER_MCP_CONFIG` 可覆盖配置路径，供测试或不同启动环境使用。

配置示例：

```toml
[mcp.servers.langchain_docs]
transport = "http"
url = "https://docs.langchain.com/mcp"

[mcp.servers.langchain_docs.tools]
search_docs_by_lang_chain = "auto"
query_docs_filesystem_docs_by_lang_chain = "auto"
submit_feedback = "review"
```

只加载配置中列出的工具；其他工具不会发送给模型。模型看到的工具名以 `mcp_服务名_` 开头。RepoCoder 在每次运行开始时发现工具，并为该次运行固定模型和执行节点使用的目录。若待审批时 MCP 配置或工具参数格式改变，旧审批不能继续使用。

服务暂时无法连接时，默认跳过该服务并在日志中说明；模型会收到该服务不可用的提示。若任务要求连接失败就终止，可在服务配置中设置 `required = true`。

审批模式：

- `auto`：配置拥有者已允许的常规调用，直接执行。远程工具的参数会发送给服务端，因此只应用于可信服务和合适的资料。
- `review`：独立模型仅根据用户目标、最近的用户指令、工具名和完整参数检查是否有明确授权；符合时自动通过，不确定时暂停询问用户，明显不相关时拒绝。
- `human`：每次等待用户批准。拒绝会作为工具错误返回给执行模型。

服务声明的 `readOnlyHint` 等标注不决定权限；本地配置决定工具是否可见和审批模式。MCP 工具本身在执行时还核对本次调用的审批凭据。所有 MCP 工具调用及审批决定分别进入现有 `tool_calls` 与 `approvals` 表。`review` 调用会额外使用一次独立模型请求。

HTTP 目前要求 HTTPS。也支持可信的本地 stdio 服务，写法如下：

```toml
[mcp.servers.local_docs]
transport = "stdio"
command = "C:/absolute/path/to/python.exe"
args = ["C:/absolute/path/to/server.py"]

[mcp.servers.local_docs.tools]
search_docs = "auto"
```

stdio 服务是由 RepoCoder 启动的独立宿主机进程，**不会自动受 `run_command` 的 AppContainer 沙箱限制**。其程序和脚本应放在目标仓库之外；只配置你信任的服务。RepoCoder 不从目标仓库加载 MCP 配置。LangChain 的 MCP 接口目前属于 beta；版本升级后应运行连接试验。

本次接入仅使用 MCP Tools；Resources、Prompts、服务端授权与长期连接池尚未接入 RepoCoder 工作流。
