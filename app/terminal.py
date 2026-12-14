"""Task selection and display for RepoCoder's interactive terminal."""

import sys


STATUSES = {
    "active": "可继续",
    "waiting": "等待回复",
    "budget_limited": "预算已用尽",
    "completed": "已完成",
    "blocked": "已阻塞",
    "awaiting_approval": "待审批",
    "running": "运行中或待恢复",
    "live": "执行中",
    "interrupted": "已中断",
    "failed": "运行失败",
    "paused": "已暂停",
}


def single_line(value: str) -> str:
    return " ".join("".join(char if char.isprintable() else " " for char in value).split())


def status_label(task: dict) -> str:
    status = task.get("run_status")
    if status not in {"awaiting_approval", "live", "running", "interrupted", "failed", "paused"}:
        status = task["status"]
    return STATUSES.get(status, status)


def print_tasks(tasks: list[dict]) -> None:
    if not tasks:
        print("当前范围内没有保存的任务。")
        return
    for task in tasks:
        print(f"#{task['id']}  {single_line(task['objective'])}  [{status_label(task)}]")
        print(f"     {single_line(task['repo_path'])}  ·  {task['updated_at']} UTC")


def _matches(tasks: list[dict], query: str, repo: str | None) -> list[dict]:
    words = query.casefold().split()
    return [
        task for task in tasks
        if (repo is None or task["repo_path"].casefold() == repo.casefold())
        and all(word in f"#{task['id']} {task['objective']} {task['repo_path']}".casefold()
                for word in words)
    ]


def _toolkit_available() -> bool:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    try:
        import prompt_toolkit  # noqa: F401
    except ImportError:
        return False
    return True


def command_prompt(commands: dict[str, str]):
    if not _toolkit_available():
        return input
    from prompt_toolkit import PromptSession
    from prompt_toolkit.completion import Completer, Completion
    from prompt_toolkit.key_binding import KeyBindings

    class SlashCompleter(Completer):
        def get_completions(self, document, complete_event):
            current = document.text_before_cursor
            if current.startswith("/"):
                for name, hint in commands.items():
                    if name.startswith(current):
                        yield Completion(name, start_position=-len(current), display_meta=hint)

    keys = KeyBindings()

    @keys.add("enter")
    def enter(event):
        value = event.current_buffer.text
        # Free text uses an explicit send key so pasted newlines stay editable.
        if value.startswith("/") and not value.startswith("/ask "):
            event.current_buffer.validate_and_handle()
        else:
            event.current_buffer.newline()

    @keys.add("escape", "enter")
    def send(event):
        event.current_buffer.validate_and_handle()

    session = PromptSession(
        completer=SlashCompleter(), complete_while_typing=True,
        multiline=True, key_bindings=keys,
        bottom_toolbar="文字输入：Enter 换行，Esc 后 Enter 提交；/命令直接 Enter",
    )
    return session.prompt


def text_prompt(label: str) -> str:
    """Read free text without treating pasted line breaks as submit."""
    if not _toolkit_available():
        return input(label)

    from prompt_toolkit import PromptSession
    from prompt_toolkit.key_binding import KeyBindings

    keys = KeyBindings()

    @keys.add("enter")
    def newline(event):
        event.current_buffer.newline()

    @keys.add("escape", "enter")
    def send(event):
        event.current_buffer.validate_and_handle()

    session = PromptSession(
        multiline=True, key_bindings=keys,
        bottom_toolbar="Enter 换行 · Esc 后 Enter 提交",
    )
    return session.prompt(label)


def select_task(tasks: list[dict], repo: str | None = None) -> int | None:
    if not tasks:
        print("还没有保存的任务。可用 /new 新建一个。")
        return None
    if not _toolkit_available():
        return _simple_picker(tasks, repo)
    return _task_picker(tasks, repo).run()


def _simple_picker(tasks: list[dict], repo: str | None) -> int | None:
    visible = _matches(tasks, "", repo)
    print_tasks(visible)
    while True:
        value = input("搜索名称或仓库，或输入任务编号（/all 查看全部，回车取消）：").strip()
        if not value:
            return None
        if value == "/all":
            repo = None
            visible = tasks
        elif value.removeprefix("#").isdecimal():
            task_id = int(value.removeprefix("#"))
            if any(task["id"] == task_id for task in visible):
                return task_id
            print("当前结果没有这个编号。")
            continue
        else:
            visible = _matches(tasks, value, repo)
        print_tasks(visible)


def _task_picker(tasks: list[dict], repo: str | None, **io):
    from prompt_toolkit.application import Application
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import HSplit, Layout, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.styles import Style
    from prompt_toolkit.widgets import TextArea

    scope = repo
    selection = 0
    search = TextArea(multiline=False, prompt="搜索任务 > ")

    def current():
        return _matches(tasks, search.text, scope)

    def reset(_):
        nonlocal selection
        selection = 0

    search.buffer.on_text_changed += reset

    def rows():
        results = current()
        if not results:
            return [("class:muted", "没有匹配任务。")]
        start = max(0, selection - 6)
        fragments = []
        for i, task in enumerate(results[start:start + 7], start):
            selected = i == selection
            name = single_line(task["objective"])
            if len(name) > 44:
                name = name[:43] + "…"
            line = f"{'›' if selected else ' '}  #{task['id']}  {name}  [{status_label(task)}]"
            fragments.append(("class:selected" if selected else "", line + "\n"))
            fragments.append(("class:muted", f"     {single_line(task['repo_path'])}\n"))
        return fragments

    keys = KeyBindings()

    @keys.add("up")
    def up(event):
        nonlocal selection
        selection = max(selection - 1, 0)

    @keys.add("down")
    def down(event):
        nonlocal selection
        selection = min(selection + 1, max(len(current()) - 1, 0))

    @keys.add("enter")
    def open_selected(event):
        results = current()
        if results:
            event.app.exit(result=results[selection]["id"])

    @keys.add("f2")
    def toggle_scope(event):
        nonlocal scope
        if repo:
            scope = None if scope else repo
            reset(None)

    @keys.add("escape")
    @keys.add("c-c")
    @keys.add("c-d")
    def cancel(event):
        event.app.exit(result=None)

    def header():
        name = single_line(scope) if scope else "所有仓库"
        return [("class:header", f"打开已有任务  ·  {name}  ·  {len(current())} 项")]

    def text(get_text, **kwargs):
        return Window(FormattedTextControl(get_text), **kwargs)

    return Application(
        layout=Layout(HSplit([
            text(header, height=1, wrap_lines=False),
            search,
            text(rows, height=14, wrap_lines=False),
            text([("class:muted", "↑↓ 选择   Enter 打开   F2 切换仓库范围   Esc 取消")], height=1),
        ]), focused_element=search),
        key_bindings=keys, full_screen=True, mouse_support=False,
        style=Style.from_dict({"header": "bold ansicyan", "selected": "bold ansicyan",
                               "muted": "ansibrightblack"}),
        **io,
    )
