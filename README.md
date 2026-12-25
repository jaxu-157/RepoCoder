# RepoCoder

RepoCoder 是一款运行在 Windows 上的本地 **Coding Agent Harness**，面向跨文件、跨步骤的长周期软件工程任务。打开一个代码仓库并用自然语言描述目标后，它不仅能检索代码、批量修改文件和运行测试，还通过动态计划、执行留证、测试验收、失败自纠错、断点恢复与系统级沙箱隔离，让长任务在出错或中断时依然可控。

可以在浏览器工作台跟进长任务，也可以在终端里直接提问。两个入口共享本机任务历史与执行检查点，方便随时切换。

[核心能力](#核心能力) · [长任务可靠性与边界](#长任务可靠性与边界) · [实战案例](#实战案例palletsclick-issue-257) · [下载与安装](#下载与安装) · [配置模型](#配置模型) · [启动](#启动) · [第一个任务](#第一个任务) · [权限与本地数据](#权限与本地数据) · [常见问题](#常见问题)

## 核心能力

| 使用场景 | RepoCoder 提供的能力 |
| --- | --- |
| 熟悉陌生仓库与资料 | 结合代码地图、`code_symbol` 合并源码提取、`ripgrep` 预过滤检索与整块紧凑行号读取快速定位实现；支持为任务按权限挂载参考目录及 PDF、Word、PPT 资料，或检索公开文档 |
| 跨文件修改与可信验收 | 唯一文本匹配与行范围批量编辑，返回紧凑 unified diff；自动维护阶段证据台账（命令输出、文件哈希与 Git diff），改码后按文件变更增量失效，收尾前基于台账与证据做只读验收 |
| 长周期自主执行与自纠错 | 动态维护阶段计划与验收条件，统一复用目标仓库 `.venv` / Python 环境并支持子目录 `cwd` 与默认 UTF-8；记录近期失败、受阻先查资料再换路，支持动态上下文压缩、暂停续跑与冲突保护快照撤销 |
| 跨任务经验与能力扩展 | 自动沉淀可跨任务复用的方法经验、Skill 与测试习惯，并随使用效果持续优胜劣汰与自我修订；支持沙箱复测动态工具、MCP 与最多 6 路并发子 Agent |
| Windows 桌面控制（可选） | 基于 UIA / OCR / 视觉与独立策略进程支持常规桌面、网页操作及轻量低延迟交互，带用户接管优先、新标签保护与急停机制 |

## 长任务可靠性与边界

- **动态计划、阶段证据台账与增量验收**：任务目标会被拆解为带验收条件的阶段计划（保留用户原始要求不被降级）。每个阶段验收通过时会自动将关键 `tool_call_id`、通过命令摘要与非文档文件哈希沉淀进阶段证据台账（`stage_ledger`）；后续改码仅按文件哈希使受影响阶段失效，历史基线阶段保持有效并在最终只读验收时直接增量复用，避免长任务反复重跑或因上下文压缩丢失早期证据。
- **失败自纠错、受阻先学习与断点恢复**：工具报错后会记录近期失败，引导核对副作用、修正参数或切换路线；多次受阻时会先暂停盲试，优先查阅已有 Skill 或官方文档再推进。可在工作台「思考」旁或 CLI（`/learning`、`--learning`）按需切换 **停止 / 低 / 中 / 高** 4 档学习强度。长任务状态与检查点保存在本机 SQLite，崩溃恢复时保守处理未确认写入，也可随时向独立预算的只读监管 Agent 询问进度。
- **跨任务复用与能力管理**：经真实任务验证有效的方案会过滤敏感信息后沉淀为可复用的用户级 Skill，并在后续任务中根据实际效果自动修订或淘汰，避免过时经验污染上下文。在工作台「能力管理」中可查看方法经验、启停共享工具或审查任务专属工具（受限纯数据转换经 AppContainer 沙箱复测可自动共享，涉及文件或命令的工具需人工审查）。详见[执行与验收](docs/reliability.md)。
- **Windows 桌面控制（Computer Use）与适用边界**：纯桌面任务由主 Agent 直接操作，混合任务可通过 `spawn_agent(profile="computer_use")` 分派桌面步骤并同步跑代码与测试；同一时间仅允许一个输入控制者，用户接管优先，双击 `Esc` 或 `Ctrl+Alt+F12` 可随时急停。常规桌面/网页表单操作及轻量低延迟交互（如简单 1D 目标跟踪）可稳定工作；受限于控件识别与截图视觉链路，不适用于高频零容错的复杂 2D 实时策略场景（如贪吃蛇类实时游戏）或缺少标准控件的自绘界面。详见[桌面控制与测评](docs/computer_use.md)。

## 实战案例：pallets/click Issue #257

在真实开源仓库 [`pallets/click`](https://github.com/pallets/click) 的长周期需求 [Issue #257（互斥选项组 / Mutually Exclusive Options）](https://github.com/pallets/click/issues/257) 上，RepoCoder（`full` 权限模式）在单次任务中自主完成了端到端交付，并在**首次最终验收即通过**：

- **端到端自主闭环（总耗时 7.2 分钟）**：自动克隆仓库、创建并复用目标仓库本地 `.venv`、通过 2,597 项基线测试；随后完成核心设计与实现（`click.MutuallyExclusiveGroup`、`Option(group=...)`、`Command._parse_args` 参数互斥校验、`Option.to_info_dict()`），并同步更新 `docs/options.md`、`docs/api.md` 与 `CHANGES.md`。
- **完整验证与静态检查通过**：新增 `tests/test_option_groups.py`（**22 项新测试全部通过**），运行默认全量测试 **2,619 passed**（`109 skipped, 31000 deselected, 1 xfailed`），全仓 `ruff check --no-fix src tests`（`All checks passed!`）与 `mypy --platform linux`（29 个源码文件零报错）均通过。
- **上下文与验收效率**：整轮任务共触发 2 次动态上下文压缩与 1 次最终验收（17.8s），文件重复切片读取次数降至 **0 次**；对未执行的默认排除压力测试（31,000 项 `stress`）、`pyright` 与 Sphinx 文档构建在交付结论中如实披露，不做越界宣称。

## 下载与安装

以下命令在 Windows PowerShell 中运行。日常使用无需安装 Docker、MySQL 或 Redis。

### 1. 准备环境

| 依赖 | 用途 |
| --- | --- |
| [Python](https://www.python.org/downloads/windows/) 3.12，建议使用 64 位版本 | 运行 RepoCoder |
| [Git for Windows](https://git-scm.com/download/win) | 克隆仓库和查看 Git 差异 |
| [MinGW-w64](https://www.mingw-w64.org/downloads/) 的 `g++` | 编译 Windows 命令沙箱。将编译器所在的 `bin` 目录加入 `PATH` |
| [Node.js](https://nodejs.org/) 和 npm | 仅构建浏览器工作台需要。建议 Node.js 22.12 或更高版本 |

安装后重新打开 PowerShell，检查命令能否识别。只用 CLI 可以跳过最后两行。

```powershell
python --version
git --version
g++ --version
node --version
npm.cmd --version
```

### 2. 获取源码

```powershell
git clone https://github.com/jaxu-157/RepoCoder.git
Set-Location RepoCoder
```

也可以[下载 ZIP](https://github.com/jaxu-157/RepoCoder/archive/refs/heads/main.zip)，解压后在包含 `cli.py` 和 `requirements.txt` 的目录打开 PowerShell。

### 3. 安装依赖并构建沙箱

确认 `python --version` 显示的是准备使用的 Python 版本，然后执行以下命令。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\native\build.ps1
```

构建成功后会打印 `sandbox_launcher_v2.exe` 的安装路径。后续命令直接使用 `.venv` 中的解释器，无需手动激活环境。如需启用桌面控制或 LSP，可按需安装 `requirements/computer-use.txt` 或 `requirements/lsp.txt`。

## 配置模型

准备一个支持工具调用的 OpenAI 兼容聊天接口和 API 密钥。在 **RepoCoder 根目录** 创建 `.env` 文件，与 `gui.py` 放在同一层。

```powershell
notepad.exe .env
```

以 DeepSeek 为例，将下面的地址、模型 ID 和密钥替换为服务商提供的实际值，保存文件。

```dotenv
REPOCODER_BASE_URL=https://api.deepseek.com
REPOCODER_MODEL=替换为账号可用的模型ID
REPOCODER_API_KEY=替换为自己的API密钥
```

确认文件名是 `.env`，避免保存为 `.env.txt`。修改配置后重启工作台或 CLI。已有的系统或进程环境变量会优先于文件中的同名配置。多模型切换、Qwen、OpenAI 和思考模式见[模型配置](docs/models.md)。

> **隐私与费用**　RepoCoder 在本机执行工具。使用远程模型时，相关代码、对话和工具输出可能发送给模型服务商并产生费用。请使用获准处理该项目的服务，妥善保管密钥，避免提交 `.env`。

## 启动

### 浏览器工作台

双击 `Start-RepoCoder.cmd`，或在 RepoCoder 目录运行以下命令。

```powershell
.\Start-RepoCoder.cmd
```

首次启动会自动安装前端依赖并构建界面，完成后打开 [http://127.0.0.1:8765/](http://127.0.0.1:8765/)。使用期间保持启动窗口打开。下次双击同一个脚本即可。

### 命令行

将示例路径换成你希望助手处理的项目目录。路径可以包含空格。

```powershell
.\.venv\Scripts\python.exe cli.py -C "D:\projects\my-app"
```

进入终端后输入 `/help` 查看命令。以 `/` 开头的命令按 Enter 执行。输入多行任务描述时，Enter 换行，先按 Esc 再按 Enter 提交。

| 命令 | 用途 |
| --- | --- |
| `/ask` | 针对仓库提问 |
| `/new` | 按提示填写仓库、目标、预算和权限，启动长任务 |
| `/status` | 查看当前任务进度和预算 |
| `/resume` | 搜索并打开历史任务 |
| `/learning` | 查看或切换失败学习挡位（`off` / `low` / `medium` / `high`，启动时也可用 `--learning`） |

## 第一个任务

建议先选一个熟悉的小型 Git 项目，确认已有修改已保存。**安装 RepoCoder 的目录**用来启动助手，**主仓库**是你要让助手处理的项目。两者可以放在不同位置。

1. 在工作台左侧新建任务，选择主仓库，保留默认的「按需审批」。如果是 Python 项目，可在右侧「Python 环境」选择该项目已有的解释器。
2. 先发一条只读请求，确认打开了正确的仓库。

   > 只阅读文件，不修改代码，不运行命令。找出这个项目的启动入口和测试目录，列出对应的文件路径，并告诉我如何运行测试。

3. 核对文件路径后，再给出一个范围明确的修改任务。例如，项目已有分页函数时可以这样写。

   > 给分页函数增加可选的 offset 参数，默认值为 0，保留现有调用方式。负数应抛出 ValueError。请补充边界测试，运行相关测试，并说明修改了哪些文件。

4. 在任务区展开工具记录，检查实际运行的测试命令和输出。遇到审批请求时，确认命令、路径和用途后再决定是否允许。
5. 打开右侧「改动」检查差异。这里也会显示任务开始前已有的工作区改动。需要调整时，在同一任务继续说明要求，或查看本轮文件快照并撤销改动。

之后可从左侧历史记录重新打开任务。任务暂停时，留空输入框并点击「继续」即可恢复执行。更多操作见[工作台指南](docs/gui.md)和[终端指南](docs/cli.md)。

## 执行额度

新任务默认不限执行模型的累计调用次数。使用按量计费的服务时，建议在「高级设置」填写上限，例如 30 次。已有任务保留原额度，可在「任务预算」或 CLI 中输入新的上限，设为 0 取消限制（CLI 使用 `/budget 0`）。调用次数不能直接换算为费用。

最多并行运行 6 个子 Agent，每个默认最多调用 100 次，实际调用计入主任务和单轮额度。监管 Agent 单独计数。在线官方应用帮助默认开启，可用 `REPOCODER_DESKTOP_DOCS=0` 关闭。

## 权限与本地数据

- **按需审批**为默认模式。普通命令和动态工具在 Windows AppContainer + Job Object 中隔离运行，申请宿主机权限的命令需按调用指纹确认。固定文件工具会检查访问路径。
- **完全访问**允许命令和一般动态工具直接以当前 Windows 用户权限运行。自动共享的数据转换仍使用沙箱。只在信任仓库及其脚本时使用。MCP 工具保留各自的审批配置，桌面控制还需单独启用。
- **本地存储**使用 SQLite。任务历史和执行检查点分别保存在 `%LOCALAPPDATA%\RepoCoder\data` 下的 `repocoder.db` 和 `checkpoints.db` 中。

## 常见问题

**找不到 g++ 或提示沙箱启动器缺失**

在新的 PowerShell 窗口运行 `Get-Command g++`。确认可以找到 MinGW-w64 编译器后，回到 RepoCoder 目录重新执行 `.\native\build.ps1`。详见[沙箱构建说明](native/README.md)。

**工作台打不开，或更新代码后界面仍是旧版本**

检查 Node.js 版本，关闭旧工作台服务后手动重新构建。以下示例同时将端口改为 8766，适用于默认端口已被占用的情况。

```powershell
npm.cmd ci --prefix ui
npm.cmd run build --prefix ui
.\.venv\Scripts\python.exe gui.py --port 8766
```

**模型请求失败或无法调用工具**

确认 `.env` 的位置和实际文件名，检查服务地址、密钥和模型 ID 是否对应同一个服务，并确认模型支持工具调用。配置变更后重启程序。分享报错前请隐藏密钥和私有代码。

## 更多文档

- [执行、纠错与验收](docs/reliability.md) · [自测与 Harness 能力](docs/harness_capabilities.md)
- [上下文、仓库检索与记忆](docs/workspace_knowledge.md) · [权限审批](docs/approvals.md)
- [MCP 工具接入](docs/mcp.md) · [Windows 桌面控制](docs/computer_use.md) · [开发者测评与复现](evaluations/README.md)
