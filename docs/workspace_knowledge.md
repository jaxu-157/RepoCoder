# 文件撤销、上下文、代码检索与记忆

现有环境更新后执行 `python -m pip install -r requirements.txt`，需要 Python LSP 时再执行 `python -m pip install -r requirements/lsp.txt`。工作台在 ui 目录运行 `npm.cmd run build` 后重启。新数据保存在原数据库旁的 `repocoder.harness.sqlite`，与 LangGraph checkpoint 分开。

## M2 · 文件快照

在已结束的运行下展开「文件快照」。点路径查看差异，可撤销一个文件或整轮。命令行支持以下操作，数字是运行编号。

```text
/snapshot 42
/snapshot 42 src/service.py
/undo 42 src/service.py
/undo 42
```

- 内置编辑器保存首次触碰时的原始字节、后续版本和执行者。写入前记录待处理状态，写入完成后确认。恢复新建文件意味着删除该文件，恢复已删除文件会使用快照中的内容。只恢复文件内容，保留 Git 暂存区和提交历史。不会撤销浏览器操作、外部服务、环境安装或文件权限变化。
- 首次可能写入的本地工具批次前和执行结束时对比工作区。命令、其他进程及手动编辑可能混在一起，来源待核实的文件只能核对后单独恢复。并发修改导致版本断裂、当前内容不符或路径改变时拒绝覆盖。批量撤销先整体检查，逐文件写回并记录；磁盘异常可能导致部分完成，请刷新后确认。审批、进程崩溃等中断可能使外部命令变化无法完整归因。
- 扫描排除常见依赖、构建目录、忽略文件、链接和常见密钥文件。单文件上限 2 MiB，自动对比上限 5000 个文件或 40 MiB；超限仍保留符合大小限制的内置编辑记录。文件版本按 SHA-256 去重。大仓库、未覆盖目录和外部资料需另行检查。快照是本地持久记录，不会随记忆删除。
- 撤销入口只给 CLI 和工作台。下一次请求会看到最近的撤销记录，已有工具结果按当前版本复核。

## M3 · 上下文

模型请求优先保留目标、修正、计划、必要工具配对及近期记录，再按剩余预算加入撤销信息、记忆和检索结果。Token 估算区分 ASCII 代码与中文字符，按当前模型窗口动态计算压缩触发线（75%）、保留近尾（20%）与输入上限（85%）。原始记录与呈现给模型的截取视图分离；摘要保留错误、失败方案、工具编号、文件版本和产物引用。

- **防碎步读取与去重折叠**：`read_file` 采用紧凑行号格式，默认返回 300 行（上限 500 行、24,000 字符），对 `<= 250` 行的小文件自动整读返回；`model_view` 对同一文件未变化时的重复读取自动折叠为单行引用。
- **局部失效保留与版本缓存**：近期 16 条消息内的 `read_file`、`code_search`、`code_symbol`、`code_map` 在关联文件发生修改后，不再整条清空，而是保留头尾共 12,000 字符并附带旧版本失效提示；单次模型请求内复用文件版本缓存避免重复读盘算哈希。
- **长输出产物池**：长输出（普通工具 > 4,000 字符，`read_file` > 24,000 字符）自动落盘，可通过 `read_artifact(artifact_id, start_line, count, keyword, offset)` 按行、关键词或字符偏移查看。单项最多约 2 MB，保留最近 1,000 项，7 天后不可检索。

## M4 · 代码导航和 RAG

- `code_map` 按路径前缀查看仓库结构。Python 由 AST 解析，JS/JSX 由 Tree-sitter 解析（索引格式 `syntax-v2`，按 120 行切块）。其他支持的文本文件按段落和行号检索。
- `code_symbol` 支持 definition、references、callers、source，使用完整限定名区分同名方法；`action="source"` 自动合并同一符号的相邻分块（上限 400 行 / 16,000 字符）并输出紧凑行号，便于直接定位编辑。
- `code_lsp` 使用当前 Windows 虚拟环境安装的 basedpyright 查询 Python 定义、引用和诊断，输入行号与 UTF-16 列号从 1 开始。按次启动，在宿主机运行。没有该依赖时使用静态索引。
- `code_search` 提供 lexical、structure、hybrid 三种模式，支持 `path` 路径前缀过滤，默认返回 8 条（上限 20），相邻同作用域片段自动合并（上限 3,200 字符）。`search_text` 支持 `path`、`glob`、`is_regex`、`case_insensitive`、`context_lines`（0..10）与 `files_only`，本机安装 `rg` 时优先用 ripgrep 预过滤并无缝回退 Python 扫描。设置 `REPOCODER_AUTO_RAG=off` 关闭请求前自动检索。
- 每次检索检查当前文件，小文件按内容哈希、>= 100 KB 大文件按 `stamp`（`mtime_ns + ctime_ns + size + ino`）复用未变化文件的解析结果，处理删除、重命名及撤销。扫描上限为 3000 个文件、约 24 MB 或 16000 个片段，单文件 500 KB。返回 limited 时可用 `search_text` 和 `read_file` 补充。
- 默认 `REPOCODER_VECTOR=local` 在本地拟合轻量 LSA 向量，代码库变化时重算向量空间。语料较小时语义推断有限。设为 `off` 仅用关键词和符号。
- 可选 `REPOCODER_VECTOR=openai` 使用兼容 OpenAI 的向量接口。仅显式设置 `REPOCODER_EMBEDDING_ROOT` 为当前项目绝对路径、`REPOCODER_EMBEDDING_URL`、`REPOCODER_EMBEDDING_MODEL` 后才会向配置的接口提交检索词和仓库片段。密钥使用独立变量 `REPOCODER_EMBEDDING_KEY`。每次默认最多 256 个未缓存片段，可用 `REPOCODER_EMBEDDING_MAX_CHUNKS` 调整。超过预算或接口不可用时返回 fallback 并使用本地 LSA。常规模型请求仍会收到选中的上下文。

## M5 · 长期记忆

打开已有任务或快速问答，在右栏「记忆」中选择当前项目或全局偏好。可手动添加、编辑、停用、启用、删除。命令行示例：

```text
/memory
/memory global add 回答语言：中文
/memory project add Python 环境：ml
/memory project edit 3 Python 环境：dev
/memory project pause 3
/memory project accept 3
/memory project delete 3
/memory global disable
/memory global enable
```

编号以实际列表为准。项目按绝对路径隔离。形如「键：值」的偏好优先使用同项目最新一项。当前用户指令优先于长期记忆。手动添加使用面板或命令；聊天中的普通陈述不会自动变成全局偏好。

通过验收的长任务可从成功的 pytest/unittest 调用中提取带来源的项目经验候选，60 天有效。用户确认前不参与召回。记忆从 SQLite 直接检索，不写入代码向量索引。删除后后续请求不再从记忆库召回；已有对话、快照或摘要不随之改写。

## 已验证范围

`tests/test_workspace_knowledge.py` 覆盖真实执行图与工作台撤销接口、用户改动冲突、命令候选、长日志回读、文件失效、跨语言检索、子任务调用和记忆隔离。正式 Benchmark、OCR 和桌面控制在后续阶段。
