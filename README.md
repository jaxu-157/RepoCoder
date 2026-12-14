# RepoCoder

RepoCoder 是一个在本机运行的代码仓库 Agent。指定工作仓库和任务后，它可以读取代码与资料、修改文件、运行命令和测试，并在多轮执行中保存计划与进度。交互 CLI 和浏览器工作台共用会话历史。

模型负责提出下一步和选择工具；Python 程序负责执行工具、检查权限、记录状态。最终回答不代表代码已经正确，仍需核对工具输出、测试结果和目标仓库的 Git diff。

## 能做什么

| 能力 | 当前实现 |
| --- | --- |
| 代码任务 | 文件列表与搜索、文本读取与编辑、Git 状态与 diff、命令和测试 |
| 资料读取 | 公开网页、PDF、DOCX、PPTX；可显式授权仓库外文件或目录 |
| 长任务 | 计划与验收、上下文压缩、模型调用预算、SQLite checkpoint 恢复 |
| 协作 | 执行 Agent、只读监管 Agent、按需创建的临时子 Agent、长命令作业管理 |
| 扩展 | 通用和任务专属 Skill、配置允许的 MCP 工具、经测试启用的任务工具及手动晋升 |
| 权限 | Windows AppContainer 命令沙箱、敏感操作按次审批、仓库外资料的读写授权 |

当前实现面向 **Windows 本机使用**。CLI 与浏览器工作台调用同一套执行逻辑和数据。

## 安装

需要 Python 3.12+。构建原生命令沙箱需要 MinGW-w64 的 `g++` 在 `PATH` 中；首次构建浏览器工作台还需要 Node.js 和 npm。

在仓库根目录的 PowerShell 中运行：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
.\native\build.ps1
```

在仓库根目录创建不提交的 `.env`，填写兼容聊天与工具调用接口的模型服务配置：

```dotenv
REPOCODER_API_KEY=你的密钥
REPOCODER_BASE_URL=https://你的模型服务地址
REPOCODER_MODEL=你的模型名
```

可选：用 `REPOCODER_CONTEXT_WINDOW_TOKENS` 指定模型实际支持的上下文长度；未设置时按 32768 token 估算。修改模型配置后需重启 CLI 或工作台。需要在 RepoCoder 自身环境使用 CUDA 12.1 版 PyTorch 时，另见 `requirements-torch-cu121.txt`。

## 启动和使用

### 交互 CLI

```powershell
python cli.py --help
python cli.py task list
python cli.py
```

在交互 CLI 输入 `/new` 创建任务，`/resume` 打开已有任务，`/status` 查看进度，`/watch` 向只读监管提问，`/approve` 处理待审批操作。输入 `/help` 查看全部交互命令。完整说明见 [CLI 文档](docs/cli.md)。

### 浏览器工作台

Windows 下可双击 `Start-RepoCoder.cmd`；它会在首次缺少前端构建时安装和构建界面。也可以手动运行：

```powershell
npm ci --prefix ui
npm run build --prefix ui
python gui.py
```

默认打开 [本机工作台](http://127.0.0.1:8765/)。可选择仓库、新建或继续任务、添加仓库外资料并指定只读或读写、查看进度与 diff、处理审批。详见 [工作台文档](docs/gui.md)。

## 运行方式

```text
CLI / 浏览器工作台
    → execution：创建运行记录，长任务交给独立工作进程
    → LangGraph：模型 → 审批 → 工具 → 模型；长任务回复后进入验收
    → persistence：保存业务历史和图 checkpoint
```

一个**会话**可以包含多个长期**目标**；每次用户发问或指令形成一个**轮次**，实际执行有对应的**运行记录**。目标各自保存计划、验收条件、文件授权和执行总预算。CLI 与工作台可以打开同一目标；监管可在执行期间只读查询状态。新目标默认执行预算为 500 次模型调用，旧目标保留原预算。

代码按职责放在以下目录：

| 目录 | 作用 |
| --- | --- |
| `app/agent/` | 模型节点、图状态、上下文管理、监管和子 Agent |
| `app/execution/` | 运行编排、独立工作进程、作业与图输出记录 |
| `app/persistence/` | 业务 SQLite 表、会话历史、工具轨迹与 checkpoint 路径 |
| `app/tools/` | 固定工具、任务工具和工具注册 |
| `app/security/`、`native/` | 审批、路径授权、Windows AppContainer 沙箱 |
| `app/integrations/` | MCP、Skill、Python 环境与依赖安装 |
| `app/gui/`、`ui/` | 本机 API 和 React 工作台 |

## 数据与权限边界

业务数据库 `repocoder.db` 和 LangGraph 的 `checkpoints.db` 保存在 `%LOCALAPPDATA%\RepoCoder\data`，不放在目标仓库。任务工具、晋升后的通用工具和任务专属 Skill 也保存在该目录下。模型配置从 `.env` 或环境变量读取；MCP 配置示例见 [config.example.toml](config.example.toml) 和 [MCP 文档](docs/mcp.md)。

普通命令和动态工具在 AppContainer 受限进程内执行；固定文件工具在可信 Python 进程中校验路径。申请宿主权限的命令需要人工审批。仓库外资料必须由用户显式授权，其权限不会自动传给命令沙箱。MCP 服务是外部能力，是否可用及其审批方式由本机配置决定。详细边界见 [审批文档](docs/approvals.md) 和 [沙箱文档](native/README.md)。

运行测试：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -q
```

测试覆盖关键控制流程。实际代码任务还应检查目标仓库文件、测试输出和 diff；当前项目没有远程账户体系，也不能对任意脚本的副作用作完整判断。
