import argparse
import json
import sys
from threading import Event, Thread

from app.config import DEFAULT_TASK_MODEL_CALLS, task_exhausted


COMMANDS = {
    "/snapshot": "查看某次运行的文件变化，/snapshot 运行编号 [文件路径]",
    "/undo": "撤销指定运行，/undo 运行编号 [文件路径]，确认后执行",
    "/memory": "查看记忆，或 /memory project|global add|edit|delete|pause|accept|enable|disable [编号] [内容]",
    "/follow": "继续上次快速问答，或 /follow #运行编号 问题",
    "/thread": "查看当前会话的目标和最近轮次",
    "/goal": "在当前会话新增并启动长期目标，如 /goal 实现导出",
    "/discuss": "只读讨论，保留当前目标和计划",
    "/audit": "暂停当前执行并只读审计，可附问题",
    "/interrupt": "中断本轮并执行新指令",
    "/turn-budget": "设置后续每轮调用上限，0 取消单轮限制",
    "/watch": "立即询问监管 Agent，如 /watch 训练进度如何？",
    "/exec": "给执行 Agent 发送指令，忙时排队",
    "/stop": "停止整个执行任务，可附作业编号仅停止该命令",
    "/extend": "延长作业时限，如 /extend 3600，可再附作业编号",
    "/watch-budget": "提高监管总预算，如 /watch-budget 200",
    "/python": "列出当前仓库环境，/python inspect 检测 GPU，/python 编号 或 /python auto 切换",
    "/permissions": "查看或切换权限模式：/permissions ask 或 /permissions full",
    "/learning": "查看或切换失败学习挡位：/learning off|low|medium|high",
    "/help": "查看交互命令",
    "/tasks": "列出任务，可加 --all",
    "/resume": "选择历史任务，也可以输入 /resume 12",
    "/new": "新建并启动长任务",
    "/ask": "发起普通问答，例如 /ask 这个项目如何启动",
    "/attach": "给当前任务补充仓库外文件，可选只读或读写",
    "/status": "查看当前任务的进度和预算",
    "/continue": "恢复中断的运行，或继续当前任务",
    "/budget": "设置或提高执行总上限，/budget 0 取消限制",
    "/approve": "处理当前任务的审批，或用 /approve 运行编号 处理指定运行",
    "/promote": "查看可审查的任务工具，或用 /promote 工具名 审查并晋升",
    "/exit": "退出终端",
}


def ask_external_files() -> list[dict]:
    files = []
    for mode, label in (
        ("read", "仓库外只读文件"),
        ("write", "仓库外可修改文件"),
    ):
        raw = input(f"{label}（绝对路径，多个用分号分隔；可留空）：").strip()
        files.extend(
            {"path": path.strip(), "mode": mode}
            for path in raw.replace("；", ";").split(";")
            if path.strip()
        )
    return files


def print_approval(run_id: int, request: dict) -> None:
    print(f"运行 #{run_id} 等待审批：{request['reason']}")
    print(f"工作目录：{request['workspace']}")
    restricted = set(request["restricted_ids"])
    for call in request["calls"]:
        label = "需批准" if call["id"] in restricted else "常规操作"
        print(f"  [{label}] {call['name']}: " + json.dumps(call["args"], ensure_ascii=False))
        if call["id"] in restricted and call["name"] == "run_command" and call["args"].get("host_access"):
            print("    此命令将在 AppContainer 沙箱外运行。")
        if call["id"] in restricted and call["name"].startswith("mcp_"):
            print("    此操作会把所示参数发送给外部 MCP 服务。")


def ask_approval() -> bool | None:
    answer = input("批准这批操作？[y]批准 / [n]拒绝 / 回车稍后处理：").strip().lower()
    return answer == "y" if answer in {"y", "n"} else None


def show_result(result) -> None:
    from app.execution.runner import ApprovalPending, resume_approval

    while isinstance(result, ApprovalPending):
        print_approval(result.run_id, result.request)
        approved = ask_approval()
        if approved is None:
            print(f"已暂停运行 #{result.run_id}。输入 /approve {result.run_id} 可继续处理。")
            return
        pending = result
        result, _ = run_with_progress(
            lambda _: resume_approval(pending.run_id, approved),
            task_id=pending.task_id,
            resume_run_id=pending.run_id,
        )
    print(result)


def run_with_progress(action, *, task_id: int | None = None,
                      resume_run_id: int | None = None):
    """Show that a synchronous CLI run is still alive while it waits for the agent."""
    from app.persistence.db import get_run, get_task

    stopped = Event()
    run_id = None
    reporter = None

    def report():
        while not stopped.wait(15):
            try:
                run = get_run(run_id)
                if run["status"] not in {"running", "awaiting_approval"}:
                    return
                usage = ""
                if task_id is not None:
                    task = get_task(task_id)
                    usage = f"，模型调用 {task['model_calls_used']}/{task['max_model_calls'] or '不限'}"
                print(f"运行 #{run_id} 仍在执行{usage}。", flush=True)
            except Exception:
                print(f"运行 #{run_id} 仍在执行。", flush=True)

    def started(identifier: int):
        nonlocal run_id, reporter
        run_id = identifier
        action_word = "恢复" if resume_run_id is not None else "开始"
        print(f"运行 #{run_id} 已{action_word}；结束或暂停后会显示结果。", flush=True)
        if reporter is None:
            reporter = Thread(target=report, daemon=True)
            reporter.start()

    try:
        if resume_run_id is not None:
            started(resume_run_id)
        result = action(started)
    finally:
        stopped.set()
        if reporter is not None:
            reporter.join(timeout=0.2)
    return result, run_id


def ask_repo_path(repo_path: str | None) -> str:
    suffix = f"（回车使用 {repo_path}）" if repo_path else ""
    repo_path = input(f"仓库路径{suffix}：").strip() or repo_path
    if not repo_path:
        raise ValueError("请指定工作仓库")
    return repo_path


def create_task_interactively(repo_path: str | None = None,
                              permission_mode: str = "ask") -> int:
    from app.execution.runner import start_task
    from app.terminal import text_prompt

    repo_path = ask_repo_path(repo_path)
    objective = text_prompt("任务目标：").strip()
    raw_budget = input("执行总次数（回车或 0 不限，按量计费，设限至少 3 次）：").strip()
    budget = int(raw_budget) if raw_budget else DEFAULT_TASK_MODEL_CALLS
    from app.security.permissions import validate
    selected_mode = input(f"权限模式 ask=按需审批 / full=完全访问（回车默认 {permission_mode}）：").strip() or permission_mode
    validate(selected_mode)
    raw_criteria = text_prompt("额外验收要求（可留空；多条用分号分隔）：").strip()
    criteria = [item.strip() for item in raw_criteria.replace("；", ";").split(";") if item.strip()]
    return start_task(repo_path, objective, budget, criteria, ask_external_files(),
                      permission_mode=selected_mode)


def positive_id(value: str) -> int:
    try:
        identifier = int(value.removeprefix("#"))
    except ValueError:
        raise ValueError("编号必须为正整数") from None
    if identifier < 1:
        raise ValueError("编号必须为正整数")
    return identifier


class InteractiveSession:
    def __init__(self, repo_path: str | None):
        self.repo_path = repo_path
        self.permission_mode = "ask"
        self.task_id: int | None = None
        self.quick_id = None
        self.interactive = False
        self.last_event = {}

    def _watch(self, question):
        from app.agent.supervisor import ask
        task, _ = self._task_and_last_run()
        if not question:
            return self._status()
        def reply():
            try:
                print(f"\n[任务 #{task['id']} · 监管] {ask(task['id'], question)}")
            except Exception as exc:
                print(f"监管问答失败 {exc}，仍可用 /status 查看")
        if self.interactive:
            Thread(target=reply, daemon=True).start()
        else:
            reply()

    def _notifications(self, stop):
        from app.persistence.coordination import rows
        from app.persistence.history import run_history
        while not stop.wait(1.5):
            tid = self.task_id
            if not tid or tid not in self.last_event:
                continue
            try:
                for item in rows("SELECT * FROM events WHERE task_id=? AND id>? ORDER BY id",
                                 tid, self.last_event[tid]):
                    self.last_event[tid] = item["id"]
                    print(f"\n[任务 #{tid}] {item['detail']}")
                    if item["kind"] == "goal_switch" and self.task_id == tid:
                        latest = run_history(tid, limit=1)
                        if latest and latest[0]["next_task_id"]:
                            self.task_id = latest[0]["next_task_id"]
                            self.last_event[self.task_id] = 0
                            break
                    if item["kind"] == "approval":
                        print("输入 /approve 查看和处理。")
                    if item["kind"] == "turn":
                        latest = run_history(tid, limit=1)
                        if latest and latest[0]["answer"]:
                            print(latest[0]["answer"])
            except Exception as exc:
                print(f"状态刷新失败 {exc}")
                stop.wait(5)

    def _subscribe(self, tid):
        from app.persistence.coordination import rows
        self.last_event[tid] = rows("SELECT coalesce(max(id),0) AS n FROM events WHERE task_id=?",
                                    tid)[0]["n"]

    def _task_and_last_run(self):
        from app.persistence.db import get_task
        from app.persistence.history import run_history

        if self.task_id is None:
            raise ValueError("请先用 /resume 打开任务，或用 /new 创建任务。")
        task = get_task(self.task_id)
        runs = run_history(self.task_id, limit=1)
        return task, runs[0] if runs else None

    def _status(self, *, show_history: bool = False):
        from app.terminal import single_line, status_label

        task, run = self._task_and_last_run()
        from app.agent.supervisor import snapshot
        info = snapshot(task["id"])
        state = {**task, "run_status": run["status"] if run else None}
        if info["running"]:
            state["run_status"] = "live"
        elif state["run_status"] == "running":
            state["run_status"] = "interrupted"
        print(f"\n任务 #{task['id']}  {single_line(task['objective'])}  [{status_label(state)}]")
        print(f"会话 #{task['thread_id']} · 单轮上限 {task['turn_budget'] or '默认'}")
        print(f"仓库：{task['repo_path']}")
        print(f"权限：{'完全访问' if task['permission_mode'] == 'full' else '按需审批'}")
        print(f"模型调用：{task['model_calls_used']} / {task['max_model_calls'] or '不限'}")
        print(f"执行 {'运行中' if info['running'] else '当前未运行'} · 排队 {info['queued']} · 监管 {info['used']}/{info['budget']}")
        if info["legacy"]:
            print("旧版正在执行，暂时无法读取实时输出或调整时限。排队指令需等旧版结束后在新版 /continue。")
        for agent in info.get("children", [])[:6]:
            print(f"子 Agent #{agent['agent_id']} · {agent['status']} · {agent['mode']} · {agent['used']}/{agent['budget']} · {single_line(agent['task'][:100])}")
        for job in info["jobs"]:
            if job["finished"] and job != info["jobs"][0]:
                continue
            print(f"作业 #{job['id']} {job['status']} · 已用 {job['elapsed']} 秒 · {single_line(job['label'])}")
            if job.get("executable"):
                print("启动程序 " + job["executable"])
            if job["remaining"] is not None:
                print(f"距超时 {job['remaining']} 秒 · 距上次输出 {job['silent']} 秒")
            if job["tail"]:
                print(single_line(job["tail"][-500:]))
        for message in info["messages"][:3]:
            print(f"指令 #{message['id']} {message['status']} {single_line(message['body'][:120])}")
        if info["events"]:
            print("最近事件 " + single_line(info["events"][0]["detail"]))
        if show_history:
            from app.persistence.history import run_history
            for turn in run_history(task["id"], role="supervisor", limit=1):
                print("最近监管回复 " + (turn["answer"] or turn["error"] or "暂无"))
        if task["progress_summary"]:
            print(f"进度：{task['progress_summary']}")
        if run and show_history:
            print(f"最近运行 #{run['id']}：{run['question']}")
            if run["answer"]:
                print(f"上次回复：\n{run['answer']}")
            if run.get("draft_answer") and not run["answer"] and run["status"]=="failed":
                print("未验收的答复草稿",run["draft_answer"])
            if run["error"]:
                print(f"上次运行信息：{run['error']}")
        if info["running"]:
            print("可用 /watch 询问进度，/exec 补充指令，/exit 离开新版后台任务。")
            return
        if run and run["approval_request"] and run["status"] == "awaiting_approval":
            print_approval(run["id"], run["approval_request"])
            print("输入 /approve 处理后继续。")
        elif task_exhausted(task):
            print("预算已用尽。可用 /budget 提高总预算。")
        elif run and run["status"] in {"running", "interrupted", "failed", "paused"}:
            print("先用 /continue 恢复上次运行，或继续任务。")
        elif task["status"] in {"completed", "blocked"}:
            print("输入新的修改意见，可在同一任务中继续；/continue 不会重新运行已结束的任务。")
        elif show_history:
            print("输入补充指令以开始下一轮，或用 /continue 继续。")

    def open_task(self, task_id: int | None = None, *, all_repos: bool = False,
                  last: bool = False) -> bool:
        from app.persistence.db import get_task
        from app.persistence.history import task_index
        from app.terminal import select_task

        scope = None if all_repos else self.repo_path
        if task_id is None and last:
            tasks = task_index(repo_path=scope, limit=1)
            if not tasks:
                print("当前范围内没有保存的任务。")
                return False
            task_id = tasks[0]["id"]
        if task_id is None:
            task_id = select_task(task_index(), scope)
            if task_id is None:
                return False
        task = get_task(task_id)
        self.task_id = task_id
        self.repo_path = task["repo_path"]
        self.permission_mode = task["permission_mode"]
        self._subscribe(task_id)
        self._status(show_history=True)
        return True

    def list_tasks(self, *, all_repos: bool = False) -> None:
        from app.persistence.history import task_index
        from app.terminal import print_tasks

        print_tasks(task_index(repo_path=None if all_repos else self.repo_path))

    def _run(self, instruction: str | None = None, mode="auto"):
        from app.execution.runner import run_task_turn

        task, run = self._task_and_last_run()
        from app.execution import background
        from app.persistence.coordination import enqueue
        if mode not in ("auto", "execute") and not (instruction or "").strip():
            raise ValueError("请填写本轮请求")
        if mode == "interrupt" and task_exhausted(task):
            raise ValueError("请先提高执行预算")
        if run and run["status"] == "awaiting_approval" and mode not in ("execute", "auto"):
            raise ValueError("请先处理待审批操作，或用 /watch 提问")
        if background.busy(task["id"]):
            if mode in ("audit","interrupt"):
                background.launch(task["id"],instruction,interrupt=True,mode="audit" if mode=="audit" else "execute")
                print("正在中断本轮，随后处理新指令。")
                return
            if mode == "discuss":
                return self._watch(instruction)
        if mode == "interrupt":
            mode = "execute"
        if background.busy(task["id"]) or (run and run["status"] == "awaiting_approval"):
            if instruction:
                mid = enqueue(task["id"], instruction)
                print(f"执行指令 #{mid} 已排队，新版执行 Agent 下次调用模型时读取。")
                return
            raise ValueError("运行中或等待审批，请用 /status 查看。")
        if mode == "auto":
            mode = "execute"
        resumable = run and run["status"] in {"running", "interrupted", "failed", "paused"}
        if task["status"] in {"completed", "blocked"} and not instruction and not resumable:
            from app.persistence.coordination import inbox
            if inbox(task["id"]):
                instruction = "处理排队的用户指令。"
        if task["status"] in {"completed", "blocked"} and not (instruction and instruction.strip()) and not resumable:
            raise ValueError("请输入新的修改意见，以继续当前任务。")
        if mode == "execute" and task_exhausted(task):
            raise ValueError("预算已用尽，请先用 /budget 提高预算。")
        if self.interactive:
            background.launch(task["id"], instruction, mode=mode)
            print("已提交后台执行。可随时 /watch 提问，/exec 追加指令，/status 查看状态。")
            return
        print("正在启动任务运行…", flush=True)
        result, run_id = run_with_progress(
            lambda started: run_task_turn(task["id"], instruction, mode=mode,on_run_started=started),
            task_id=task["id"],
        )
        show_result(result)
        if run_id is not None:
            from app.persistence.db import get_run, get_task
            from app.terminal import status_label
            run = get_run(run_id)
            if run["task_id"] != self.task_id:
                self.task_id = run["task_id"]
                self._subscribe(self.task_id)
            latest_task = get_task(self.task_id)
            print(f"运行 #{run_id}：{status_label(run)}；任务 #{self.task_id}：{status_label(latest_task)}。")

    def _ask(self, question: str, follow=False):
        from app.execution.runner import run_agent
        from app.terminal import text_prompt

        thread_id = None
        if follow:
            from app.persistence.db import get_run
            rid = self.quick_id
            if question.startswith("#"):
                number, _, question = question.partition(" ")
                rid = positive_id(number[1:])
            if not rid:
                raise ValueError("请指定 /follow #运行编号 问题")
            old = get_run(rid)
            if old["task_id"] is not None or old["status"] != "completed":
                raise ValueError("请指定已完成的快速问答编号")
            repo_path, thread_id = old["repo_path"], old["thread_id"]
            permission_mode = old["permission_mode"]
        else:
            repo_path = ask_repo_path(self.repo_path)
            permission_mode = self.permission_mode
        question = question or text_prompt("问题：").strip()
        if not question:
            raise ValueError("请输入问题")
        files = [] if follow else ask_external_files()
        print("正在启动运行…", flush=True)
        result, run_id = run_with_progress(
            lambda started: run_agent(question, repo_path, files, thread_id=thread_id,
                                      on_run_started=started,
                                      permission_mode=permission_mode),
        )
        show_result(result)
        if run_id is not None:
            from app.persistence.db import get_run
            from app.terminal import status_label
            self.quick_id = run_id
            print(f"运行 #{run_id}：{status_label(get_run(run_id))}。")

    def _attach(self):
        from app.execution.runner import add_task_external_files

        task, run = self._task_and_last_run()
        from app.execution.background import busy
        if busy(task["id"]):
            raise ValueError("任务运行中，请在本轮结束后调整资料")
        if run and run["status"] == "awaiting_approval":
            raise ValueError("请先处理任务的待审批操作，再添加文件")
        files = ask_external_files()
        if not files:
            print("没有指定文件。")
            return
        records = add_task_external_files(task["id"], files)
        print(f"当前任务共有 {len(records)} 个已授权的仓库外资料，继续任务时生效。")

    def _approve(self, run_id: int | None = None):
        from app.execution.runner import ApprovalPending
        from app.persistence.db import get_run

        if run_id is None:
            if self.task_id is None:
                raise ValueError("请输入 /approve 运行编号，或先用 /resume 打开任务。")
            _, run = self._task_and_last_run()
        else:
            run = get_run(run_id)
        if not run or run["status"] != "awaiting_approval" or not run["approval_request"]:
            raise ValueError("没有待处理的审批。")
        if self.interactive and run["task_id"] is not None:
            from app.execution.background import launch
            print_approval(run["id"], run["approval_request"])
            decision = ask_approval()
            if decision is not None:
                launch(run["task_id"], approval=[run["id"], decision])
                print("审批决定已提交后台。")
            return
        show_result(ApprovalPending(run["id"], run["approval_request"], run["task_id"]))

    def _promote(self, name: str):
        from app.tools.dynamic.promotion import promote_task_tool, review_task_tool
        from app.tools.dynamic.store import load_active_tool_specs

        task, _ = self._task_and_last_run()
        task_id = task["id"]
        if not name:
            names = [spec["name"] for spec in load_active_tool_specs(task_id)]
            print("已启用的任务工具：" + ("、".join(names) if names else "无"))
            if names:
                print("输入 /promote 工具名 查看代码、参数和测试。")
            return
        review = review_task_tool(task_id, name)
        source = "".join(char if char.isprintable() or char in "\n\t" else ascii(char)[1:-1]
                         for char in review["source"])
        print(f"通用工具名：{review['name']}")
        print(json.dumps({key: review[key] for key in ("description", "parameters", "tests")},
                         ensure_ascii=False, indent=2))
        print(source)
        print("请确认工具在其适用场景中可复用，且不依赖当前任务的私有路径、数据或密钥。")
        if input("确认晋升？[y/N]：").strip().lower() == "y":
            print(f"已晋升 {promote_task_tool(task_id, name, review['digest'])}。")

    def _handle(self, line: str) -> bool:
        command, _, argument = line.partition(" ")
        argument = argument.strip()
        if not command.startswith("/"):
            self._run(line)
        elif command in ("/snapshot","/undo"):
            from app.execution.operator_actions import snapshot
            number,_,path = argument.partition(" ")
            run_id = positive_id(number)
            path = path.strip() or None
            data = snapshot(run_id,path)
            print(data["patch"] if path else json.dumps(data,ensure_ascii=False,indent=2))
            if command=="/undo" and input("将恢复写入前内容，单文件操作也可能含命令或外部变化。输入 YES 确认：").strip()=="YES":
                print(snapshot(run_id,path,undo=True,candidate=bool(path)))
        elif command=="/memory":
            from app.agent.context import memory
            from app.execution.operator_actions import workspace
            from app.workspace import resolve_workspace
            root = (workspace(task_id=self.task_id) if self.task_id else
                    workspace(run_id=self.quick_id) if self.quick_id else
                    resolve_workspace(ask_repo_path(self.repo_path)))
            if argument:
                scope,_,rest = argument.partition(" ")
                action,_,body = rest.strip().partition(" ")
                identifier = None
                if action in {"edit","delete","pause","accept"}:
                    number,_,body = body.partition(" ")
                    identifier = positive_id(number)
                if action=="suggest":
                    raise ValueError("请用 add 添加记忆")
                memory.change(root,action,scope,body,identifier)
            print(json.dumps(memory.listing(root),ensure_ascii=False,indent=2))
        elif command in ("/audit","/interrupt","/discuss"):
            self._run(argument or ("请审计当前目标与进度并汇报，保持暂停。" if command=="/audit" else ""),command[1:])
        elif command == "/turn-budget":
            from app.persistence.threads import set_turn_budget
            task,_ = self._task_and_last_run()
            set_turn_budget(task["id"],None if argument=="0" else positive_id(argument))
            self._status()
        elif command == "/thread":
            from app.persistence.threads import history,rows
            task,_ = self._task_and_last_run()
            tid = task["thread_id"]
            print(f"会话 #{tid}")
            for goal in rows("SELECT id,status,objective FROM tasks WHERE thread_id=?",tid):
                print(f"任务 #{goal['id']} [{goal['status']}] {goal['objective'][:100]}")
            for turn in history(tid,12):
                print(f"轮次 #{turn['id']} · 任务 #{turn['task_id']} [{turn['status']}] {turn['question'][:120]}")
                if turn["answer"]:
                    print(turn["answer"][:350])
        elif command == "/goal":
            from app.execution.runner import start_task
            task,_ = self._task_and_last_run()
            self.task_id=start_task(task["repo_path"],argument,thread_id=task["thread_id"],
                                    permission_mode=task["permission_mode"])
            self._subscribe(self.task_id)
            print(f"会话 #{task['thread_id']} · 新目标 #{self.task_id}")
            self._run()
        elif command == "/permissions":
            from app.security.permissions import validate
            from app.execution.runner import change_task_permissions
            if not argument:
                print("当前权限：" + ("完全访问" if self.permission_mode == "full" else "按需审批"))
                return True
            validate(argument)
            if self.task_id is not None:
                change_task_permissions(self.task_id, argument)
            self.permission_mode = argument
            print("权限已设为：" + ("完全访问" if argument == "full" else "按需审批"))
        elif command == "/learning":
            from app.agent.workflow.strategy import learning_mode, save_learning_settings
            labels = {"off": "停止（off）", "low": "低（low）", "medium": "中（medium）", "high": "高（high）"}
            aliases = {"停止": "off", "关": "off", "低": "low", "中": "medium", "高": "high"}
            if not argument:
                cur = learning_mode()
                print("当前失败学习挡位：" + labels.get(cur, cur))
                return True
            target = aliases.get(argument.strip(), argument.strip().lower())
            saved = save_learning_settings(learning_mode_value=target)["learning_mode"]
            print("失败学习挡位已设为：" + labels.get(saved, saved))
        elif command == "/python":
            from app.integrations.python_env import listing, choose, inspect_environment
            from app.execution.background import busy
            from pathlib import Path
            task, _ = self._task_and_last_run()
            root = Path(task["repo_path"])
            data = listing(root)
            if argument:
                if busy(task["id"]):
                    raise ValueError("请在本轮结束后切换或检测 Python 环境")
                if argument == "inspect":
                    print(json.dumps(inspect_environment(root), ensure_ascii=False, indent=2))
                    return True
                if argument == "auto":
                    key = "auto"
                else:
                    n = positive_id(argument)
                    if n > len(data["environments"]):
                        raise ValueError("请输入列表中的编号")
                    key = data["environments"][n-1]["id"]
                data = choose(root, key)
            print("自动选择" if data["automatic"] else "仓库已保存选择")
            for n, item in enumerate(data["environments"], 1):
                mark = "*" if data["selected"] == item["id"] else " "
                print(f"{mark} {n}  {item['kind']}  Python {item['version']}  torch {item['torch'] or '未安装'}  {item['python']}")
        elif command == "/watch":
            self._watch(argument)
        elif command == "/exec":
            if not argument:
                raise ValueError("请输入要发送的执行指令")
            self._run(argument)
        elif command == "/watch-budget":
            from app.persistence.coordination import increase_supervisor_budget
            task, _ = self._task_and_last_run()
            increase_supervisor_budget(task["id"], positive_id(argument))
            self._status()
        elif command == "/stop" and not argument:
            from app.persistence.coordination import request_stop
            task, _ = self._task_and_last_run()
            print(request_stop(task["id"]))
        elif command in ("/stop", "/extend"):
            from app.persistence.coordination import active_jobs, control
            task, _ = self._task_and_last_run()
            args = argument.split()
            if command == "/extend" and not args:
                raise ValueError("用法 /extend 秒数 [作业编号]")
            seconds = positive_id(args.pop(0)) if command == "/extend" else 0
            jobs = [j for j in active_jobs(task["id"]) if command == "/stop" or j["status"] == "running"]
            if len(args) > 1 or (not args and len(jobs) != 1):
                raise ValueError("请用 /status 查看运行中的作业并指定编号")
            job_id = positive_id(args[0]) if args else jobs[0]["id"]
            print(control(task["id"], job_id, command[1:], seconds))
        elif command in {"/", "/help"}:
            for name, description in COMMANDS.items():
                print(f"  {name:<12} {description}")
        elif command == "/exit":
            return False
        elif command == "/tasks":
            if argument not in {"", "--all"}:
                raise ValueError("用法：/tasks [--all]")
            self.list_tasks(all_repos=argument == "--all")
        elif command == "/resume":
            self.open_task(positive_id(argument) if argument and argument != "--all" else None,
                           all_repos=argument == "--all")
        elif command == "/new":
            self.task_id = create_task_interactively(self.repo_path, self.permission_mode)
            self._subscribe(self.task_id)
            task, _ = self._task_and_last_run()
            self.repo_path = task["repo_path"]
            self.permission_mode = task["permission_mode"]
            print(f"任务编号：{self.task_id}")
            self._run()
        elif command == "/follow":
            self._ask(argument,True)
        elif command == "/ask":
            self._ask(argument)
        elif command == "/attach":
            if argument:
                raise ValueError("用法：/attach")
            self._attach()
        elif command == "/status":
            self._status()
        elif command == "/continue":
            self._run()
        elif command == "/budget":
            from app.persistence.db import increase_task_budget

            task, _ = self._task_and_last_run()
            increase_task_budget(task["id"], int(argument or input("新的执行总上限（0 不限）：")))
            self._status()
        elif command == "/approve":
            self._approve(positive_id(argument) if argument else None)
        elif command == "/promote":
            self._promote(argument)
        else:
            print("未知命令。输入 /help 查看可用操作。")
        return True

    def run(self):
        from app.terminal import _toolkit_available
        self.interactive = _toolkit_available()
        if not self.interactive:
            return self._loop()
        from prompt_toolkit.patch_stdout import patch_stdout
        output = patch_stdout()
        stop = Event()
        with output:
            Thread(target=self._notifications, args=(stop,), daemon=True).start()
            try:
                self._loop()
            finally:
                stop.set()

    def _loop(self):
        from app.terminal import command_prompt

        prompt = command_prompt(COMMANDS)
        print("RepoCoder  ·  /resume 打开任务  ·  /new 新建  ·  /help 帮助")
        print("输入文字时 Enter 换行，按 Esc 再按 Enter 提交；/命令可直接按 Enter。")
        while True:
            prefix = f"任务 #{self.task_id}" if self.task_id is not None else "RepoCoder"
            try:
                if self.task_id:
                    prefix += " · 执行"
                line = prompt(f"{prefix} > ").strip()
                if line and not self._handle(line):
                    return
            except EOFError:
                return
            except KeyboardInterrupt:
                print("\n已中断。输入 /exit 退出。")
            except Exception as error:
                print(f"操作失败：{error}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="RepoCoder 交互终端。无子命令时进入交互界面。",
        epilog="示例：python cli.py task list  |  python cli.py resume 12",
    )
    parser.add_argument("-C", "--repo", metavar="PATH", help="指定默认工作仓库和历史筛选范围")
    parser.add_argument("--learning", choices=("off", "low", "medium", "high"), help="设置失败学习挡位（off/low/medium/high）")
    commands = parser.add_subparsers(dest="command", metavar="命令")
    task = commands.add_parser("task", help="查看任务记录")
    task_commands = task.add_subparsers(dest="task_command", required=True, metavar="操作")
    listing = task_commands.add_parser("list", help="按更新时间列出历史任务")
    listing.add_argument("--all", action="store_true", help="忽略 -C 的筛选，显示所有仓库")
    resume = commands.add_parser("resume", help="打开历史任务，省略编号时显示选择器")
    resume.add_argument("task_id", nargs="?", type=positive_id, metavar="ID", help="任务编号")
    latest = resume.add_mutually_exclusive_group()
    latest.add_argument("--all", action="store_true", help="在选择器里显示所有仓库")
    latest.add_argument("--last", action="store_true", help="直接打开当前范围内最近的任务")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "resume" and args.task_id is not None and (args.last or args.all):
        parser.error("指定任务编号时无需 --all 或 --last")
    try:
        repo_path = None
        if args.repo:
            from app.workspace import resolve_workspace

            repo_path = str(resolve_workspace(args.repo))
        if args.learning:
            from app.agent.workflow.strategy import save_learning_settings
            save_learning_settings(learning_mode_value=args.learning)
        session = InteractiveSession(repo_path)
        if args.command == "task":
            session.list_tasks(all_repos=args.all)
        else:
            if args.command != "resume" or session.open_task(args.task_id, all_repos=args.all, last=args.last):
                session.run()
    except (ValueError, RuntimeError, OSError) as error:
        print(f"操作失败：{error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except EOFError:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
