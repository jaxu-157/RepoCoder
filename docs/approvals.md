# 审批流程

模型返回工具调用后，`app/agent/workflow/graph.py` 先经过统一的 `approval_gate`，再执行工具。仓库内编辑、常规沙箱命令和用户预先指定的外部文件按现有权限直接运行；需要宿主机权限的命令与明显的删除或 Git 历史重置命令暂停等待用户；`install_dependency` 经过独立模型审查，判断不明确时交给用户。对危险命令的识别是额外的启发式检查，不能识别任意脚本内的所有副作用。

任务可以选择 `ask`（按需审批，默认）或 `full`（完全访问）。`ask` 延续上述行为。`full` 让普通 `run_command`、动态工具及其启用测试在 Windows 宿主机执行，并使用当前用户的进程环境；无需逐条命令审批，也不会对明显的删除或 Git 重置命令暂停。安装依赖仍校验包名格式，但不进行独立模型审查。选择会记录在任务和每次运行中；任务运行或等待审批期间不能切换。既有任务默认 `ask`。只读诊断命令与只读监管 Agent 仍使用只读沙箱，MCP 工具沿用各自配置的审批策略。固定文件工具仍按原有路径校验；通过完全访问的宿主命令则可访问当前用户有权访问的其他路径。`full` 不会自动增加新的工具（如桌面操作），也不提供管理员提权。

人工审批请求与 LangGraph checkpoint 一起保存。CLI 会显示运行编号、工作目录、工具名、完整参数和理由。批准或拒绝后，使用同一运行编号恢复。拒绝会作为工具错误返回给模型。重新打开 CLI 后，可以输入 `/approve 运行编号` 直接处理普通问答或长任务的审批。已经打开长任务时，也可以用 `/approve` 处理当前任务的审批。一次批准仅绑定当前工具调用的 ID 和参数。

在 `ask` 模式，`run_command` 默认仍在 AppContainer 中运行。只有模型明确提供 `host_access=True` 和理由，且用户批准该批工具调用后，才会执行该条宿主机命令。宿主执行使用固定工作目录、参数数组、受限环境变量和超时，**不经 Windows AppContainer**；批准前应查看完整参数。

AppContainer 命令现在默认具有互联网出站能力。若本机使用回环地址代理而沙箱无法通过它访问外网，公开数据文件可通过 `download_public_file` 下载到仓库：该工具在宿主进程里按公开 URL、跳转、目标路径和大小限制执行下载，不授予任意宿主命令权限。宿主权限审批仍适用于 `host_access=True`。

`install_dependency` 仅接受包名或 `包名==版本`，不接受任意 URL、路径或 pip 参数。先检查当前仓库选定的 Python 环境，已有兼容版本时直接复用。缺少依赖时，受控安装程序从 PyPI 获取二进制 wheel，在 `%LOCALAPPDATA%\RepoCoder\data\python` 中为当前仓库创建受管环境。PyTorch 可指定 CPU 或 CUDA 构建，wheel 从 PyTorch 官方索引获取。受管环境会复用所选环境中的现有依赖，仓库内遗留的 `.repocoder_deps` 不再注入 Python 路径。

`read_webpage` 仅访问公开的 HTTP(S) 地址，并检查每次跳转目标；不会把本机或私有地址当成普通网页读取。

审查结果保存在 `approvals` 表，可用 `app.persistence.db.get_approvals(run_id)` 查看。自动审查会增加一次独立模型调用，不计入任务执行模型的 `model_calls_used`。网页地址在连接前进行 DNS/IP 检查，但 DNS 重绑定仍是这个轻量实现的限制；需要更强网络隔离时，应使用受控代理或底层出站规则。

MCP 工具使用 RepoCoder 本地配置的 `auto`、`review`、`human` 模式；未列出的工具不可用。具体配置与边界见 [MCP 工具接入](mcp.md)。

运行数据库和 LangGraph checkpoint 默认保存在 `%LOCALAPPDATA%\RepoCoder\data`，避免目标仓库恰好是 RepoCoder 自身时，沙箱命令直接改写审批记录。首次启动会把仓库根目录中已有的数据库复制过去，并保留旧文件供核对。依赖安装使用目标仓库外的基础 Python 与 pip；如果基础 Python 位于目标仓库内，安装请求会被拒绝。
