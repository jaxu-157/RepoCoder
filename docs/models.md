# 模型适配与推理配置

## 开始使用

模型服务读取项目根目录的 `.env` 和进程环境变量，环境变量优先。修改后重启工作台或 CLI。工作台输入框上方选择模型和思考模式，新任务会保存选择。已有任务可以在执行和监管空闲、没有待审批操作时切换，下一轮生效。命令行新任务使用默认配置。

保留已有三项就能继续使用 DeepSeek。下方的密钥是占位符，请保留自己的真实配置。

```dotenv
REPOCODER_BASE_URL=https://api.deepseek.com
REPOCODER_MODEL=deepseek-flash
REPOCODER_API_KEY=替换为自己的密钥
```

旧配置默认关闭思考。想让新任务默认开启，可追加两行。

```dotenv
REPOCODER_THINKING=true
REPOCODER_REASONING_EFFORT=high
```

也可以只在 GUI 选「思考 → 高」。执行模型进入工具调用循环后，回传用的厂商字段随消息保存在本机 LangGraph 检查点。它们不显示在聊天区，不放入摘要，不作为业务用量写入。关闭思考或换到另一份模型配置时，客户端不会转发原配置的专用字段。**切换模型后，保留的普通消息、工具结果和代码片段仍会进入新服务的请求。** 在有保密要求的仓库中只配置获准的服务。

## 新增 Qwen 和 OpenAI

在已有配置后添加需要的服务。只使用一个额外服务时，`REPOCODER_PROFILES` 只写该名称，并只填写对应配置。每个列出的服务都要有自己的模型名和密钥。

```dotenv
REPOCODER_PROFILES=qwen,openai
REPOCODER_QWEN_MODEL=qwen3.8-flash
REPOCODER_QWEN_API_KEY=替换为百炼密钥
REPOCODER_QWEN_THINKING=true
REPOCODER_OPENAI_MODEL=gpt-5.4-mini
REPOCODER_OPENAI_API_KEY=替换为OpenAI平台密钥
```

内置 qwen 地址为百炼北京地域的 `https://dashscope.aliyuncs.com/compatible-mode/v1`，使用其他地域时设置 `REPOCODER_QWEN_BASE_URL`。openai 预设为 `https://api.openai.com/v1`。只填 API 根地址，无需追加 `/chat/completions`。OpenAI 平台需要单独开通 [API 计费](https://help.openai.com/en/articles/9039756-managing-billing-for-chatgpt-and-the-api-platform)。此适配器通过 Chat Completions 调用模型，不使用 ChatGPT 网页登录或订阅额度。

只有单一模型时也可以直接使用原来的三项。官方地址自动推断协议，其他地址默认使用通用协议。通过 `REPOCODER_PROVIDER` 可明确指定。多份配置用逗号分隔名称，例如 `qwen,openai,pro`，另设 `REPOCODER_PRO_PROVIDER=deepseek`、`REPOCODER_PRO_MODEL` 和 `REPOCODER_PRO_API_KEY`。额外服务不会借用原配置的密钥。

| 协议 | 思考选项 | 发给服务的参数 |
|---|---|---|
| [deepseek](https://api-docs.deepseek.com/zh-cn/guides/thinking_mode/) | off、low、high、max | thinking.type，开启时附带 reasoning_effort |
| [qwen](https://help.aliyun.com/zh/model-studio/deep-thinking) | auto、off、on | enable_thinking |
| [openai](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) | auto、off、minimal、low、medium、high、xhigh，实际取值取决于型号 | reasoning_effort，off 对应 none |
| compatible | auto | 只发通用聊天和工具参数 |

auto 沿用服务默认行为。OpenAI 初次使用建议选 auto，再按所选型号的文档调整。仅支持带工具调用的 Chat Completions 模型。仅提供 Responses API 的型号无法直接接入。视觉、向量服务仍使用各自配置。

## 为不同角色指定模型

默认各角色跟随任务。下面是独立分配的例子，按需添加。配置名 default 指原来的三项，冒号后填写上表的思考选项。

```dotenv
REPOCODER_PROFILE=default:high
REPOCODER_SUMMARY_PROFILE=default:off
REPOCODER_REVIEW_PROFILE=qwen:on
REPOCODER_SUBAGENT_PROFILE=openai:auto
REPOCODER_SUPERVISOR_PROFILE=default:low
REPOCODER_APPROVAL_PROFILE=default:off
REPOCODER_DISCUSSION_PROFILE=qwen:off
```

执行模型按任务保存，角色覆盖从服务进程环境读取，修改覆盖会影响重启后的后续调用。工作台「独立配置」可查看。任务使用的模型名称或地址变更后，请重新选择。切换真实厂商时建议新开任务，便于比较结果。保持同一任务时，手动切换不会清空原有工具记录和普通对话。升级前尚未指定模型的旧任务跟随默认配置，直到手动选择。

## 上下文和统计

`REPOCODER_CONTEXT_WINDOW_TOKENS` 是默认上下文窗口，未填按 32768 估算。可用 `REPOCODER_OPENAI_CONTEXT_WINDOW_TOKENS` 等单独指定。执行 Agent 对历史按窗口约 55% 触发压缩，尽量保留最近 25%，发出请求前按窗口的 80% 估算输入上限。工具批次保持配对，厂商回传字段也计入估算。摘要模型需容纳被压缩的历史。字符估算存在误差。

在「运行详情 → 模型调用明细」按角色和型号查看调用次数、耗时、输入、缓存、输出和推理 Token。推理 Token 是输出的子项，缓存 Token 是输入的子项。调用耗时包括 SDK 重试，多个角色并行时累计值可能大于任务总耗时。

可选的 `REPOCODER_PRICES` 或 `REPOCODER_QWEN_PRICES` 等参数填写三项每百万 Token 的人民币单价，顺序为普通输入、输出、缓存命中输入。例如 `2,4,1` 是演示值。无折扣时第一项和第三项相同。缺单价或缺少必要用量时不估算。价格固定计算，不自动处理时段、分档、汇率或赠送额度，结算以厂商账单为准。

## 维护适配器

`profiles.py` 读取和验证本地配置。`model.py` 在请求时绑定具体客户端，保留 LangChain 的工具格式，处理厂商字段、结构化验收和跨轮回传。`usage.py` 选择当前轮次和角色并记录用量。适配器依赖 langchain-openai 1.8 的消息转换接口，升级版本前运行以下离线检查。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m unittest tests.test_model_profiles tests.test_model_config tests.test_context_window tests.test_gui
```

这组测试使用本地模拟模型响应和临时 SQLite 数据库。它不检查实际账户权限、供应商服务可用性或任务成功率。
