import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import RLock
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.persistence import db
from app.computer import session as desktop_session
from app.execution import runner, background
from app.execution.operator_actions import snapshot, workspace
from app.agent.context import memory
from app.agent import supervisor
from app.agent.profiles import catalog
from app.agent.workflow.evidence import observe
from app.integrations import python_env
from app.persistence.coordination import enqueue, inbox, control, increase_supervisor_budget, request_stop
from app.config import DEFAULT_TASK_MODEL_CALLS, task_exhausted
from app.security.external_files import grant_external_files
from app.gui.changes import changed_files, file_diff
from app.gui.history import live_task_state
from app.persistence.history import run_history, task_index
from app.persistence import threads
from app.persistence.storage import PROJECT_ROOT
from app.tools.dynamic.promotion import promote_task_tool, review_task_tool
from app.tools.dynamic.store import load_active_tool_specs
from app.workspace import resolve_workspace


class PythonSelection(BaseModel):
    environment_id: str = Field(min_length=1, max_length=80)


class Material(BaseModel):
    path: str = Field(min_length=1)
    mode: Literal["read", "write"] = "read"
    kind: Literal["file", "directory"] = "file"


class ModelSelection(BaseModel):
    model_profile: str = Field(default="",max_length=100)


TaskBudget = Literal[0] | Annotated[int, Field(ge=3, le=2**63-1)]


class TaskBudgetRequest(BaseModel):
    budget: TaskBudget


class StartRequest(ModelSelection):
    repo_path: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    kind: Literal["auto", "task", "quick"] = "task"
    thread_id: int | None = None
    budget: TaskBudget = DEFAULT_TASK_MODEL_CALLS
    criteria: list[str] = Field(default_factory=list)
    materials: list[Material] = Field(default_factory=list)
    permission_mode: Literal["ask", "full"] = "ask"


class DesktopRequest(BaseModel):
    session: str = Field(min_length=1, max_length=64)
    action: Literal["pause", "resume", "stop"]


class PermissionRequest(BaseModel):
    permission_mode: Literal["ask", "full"]


class LearningSettingsRequest(BaseModel):
    learning_mode: Literal["off", "low", "medium", "high"]


class UndoRequest(BaseModel):
    path: str | None = None
    candidate: bool = False


class MemoryRequest(BaseModel):
    action: Literal["add","edit","accept","delete","pause","enable","disable"]
    scope: Literal["project","global"]
    identifier: int | None = None
    body: str = ""
    days: int = 0


class ContinueRequest(BaseModel):
    instruction: str = ""
    mode: Literal["auto","execute","discuss","audit","interrupt"] = "auto"
    expected_turn_id: int | None = None


class TurnBudget(BaseModel):
    budget: int | None = Field(default=None, ge=3)


class Goal(ModelSelection):
    objective: str = Field(min_length=1)
    budget: TaskBudget = DEFAULT_TASK_MODEL_CALLS
    permission_mode: Literal["ask", "full"] = "ask"


class BudgetRequest(BaseModel):
    budget: int = Field(ge=3)


class ControlRequest(BaseModel):
    action: Literal["stop", "extend"]
    seconds: int = 0


class ApprovalRequest(BaseModel):
    approved: bool


class PromotionRequest(BaseModel):
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class Worker:
    def __init__(self):
        self.lock = RLock()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="repocoder")
        self.job: dict | None = None

    def current(self):
        with self.lock:
            return dict(self.job) if self.job else None

    def require_idle(self):
        if self.job and self.job["status"] == "running":
            raise HTTPException(409, "已有任务在执行，请等它结束或进入待审批。")

    def start(self, task_id, prompt, work, *, run_id=None):
        self.job = {"task_id": task_id, "run_id": run_id, "prompt": prompt,
                    "status": "running", "error": None}

        def on_run_started(identifier):
            with self.lock:
                self.job["run_id"] = identifier
                if task_id is not None:
                    self.job["task_id"] = db.get_run(identifier)["task_id"]

        def execute():
            try:
                result = work(on_run_started)
                status = "awaiting_approval" if isinstance(result, runner.ApprovalPending) else "done"
                error = None
                if isinstance(result, runner.ApprovalPending):
                    on_run_started(result.run_id)
            except runner.JobStopped:
                status, error = "paused", None
            except Exception as exc:
                logging.exception("RepoCoder workbench run failed")
                status = "failed"
                error = str(exc)
            with self.lock:
                self.job.update(status=status, error=error)

        self.executor.submit(execute)
        return dict(self.job)


def create_app(dist: Path | None = None, *, detached=False) -> FastAPI:
    dist = dist or PROJECT_ROOT / "ui" / "dist-agents"
    worker = Worker()
    app = FastAPI(title="RepoCoder", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def guard_local_api(request: Request, call_next):
        if request.url.path.startswith("/api/"):
            origin = request.headers.get("origin")
            if (request.headers.get("x-repocoder-workbench") != "1"
                    or (origin and origin != f"{request.url.scheme}://{request.headers.get('host', '')}")):
                return JSONResponse({"detail": "仅允许本机工作台访问"}, status_code=403)
        return await call_next(request)

    @app.exception_handler(ValueError)
    @app.exception_handler(OSError)
    @app.exception_handler(RuntimeError)
    async def user_error(request: Request, error: Exception):
        return JSONResponse({"detail": str(error)}, status_code=400)

    @app.get("/api/home")
    def home():
        tasks = task_index(limit=200)
        for task in tasks:
            if task["run_status"] == "running" and not background.busy(task["id"]):
                task["run_status"] = "interrupted"
        return {"tasks": tasks, "quick": run_history(limit=30), "job": worker.current(),
                "default_budget": DEFAULT_TASK_MODEL_CALLS}

    @app.get("/api/models")
    def models():
        return catalog()

    @app.post("/api/tasks/{task_id}/model")
    def set_model(task_id: int, request: ModelSelection):
        with worker.lock:
            worker.require_idle()
            db.get_task(task_id)
            if background.busy(task_id) or background.busy(task_id, "supervisor"):
                raise HTTPException(409, "请在本轮结束后切换模型")
            return runner.change_task_model(task_id, request.model_profile)

    @app.get("/api/threads")
    def conversations():
        db.init_db()
        return threads.rows("SELECT * FROM threads ORDER BY id DESC")

    @app.get("/api/threads/{thread_id}")
    def conversation(thread_id: int):
        db.init_db()
        return {"turns":threads.history(thread_id),
                "tasks":threads.rows("SELECT id,objective,status FROM tasks WHERE thread_id=? ORDER BY id",thread_id)}

    @app.post("/api/threads/{thread_id}/goals", status_code=201)
    def new_goal(thread_id: int, request: Goal):
        db.init_db()
        thread = threads.rows("SELECT * FROM threads WHERE id=?",thread_id)
        if not thread:
            raise ValueError("会话不存在")
        tid = runner.start_task(thread[0]["repo_path"], request.objective, request.budget,
                                thread_id=thread_id, permission_mode=request.permission_mode,
                                model_profile=request.model_profile)
        return {"task_id":tid, "thread_id":thread_id}

    @app.post("/api/tasks/{task_id}/turn-budget")
    def turn_budget(task_id: int, request: TurnBudget):
        db.get_task(task_id)
        threads.set_turn_budget(task_id,request.budget)
        return db.get_task(task_id)

    @app.get("/api/tasks/{task_id}")
    def task_detail(task_id: int):
        task = db.get_task(task_id)
        return {"task": task, "runs": run_history(task_id), "progress": live_task_state(task_id),
                "monitor": supervisor.snapshot(task_id),
                "desktop": desktop_session.status(task_id),
                "supervisor": run_history(task_id, role="supervisor", limit=30)}

    @app.post("/api/tasks/{task_id}/permissions")
    def set_permissions(task_id: int, request: PermissionRequest):
        with worker.lock:
            worker.require_idle()
            task = db.get_task(task_id)
            if background.busy(task_id):
                raise HTTPException(409, "任务运行中，请在本轮结束后切换权限")
            return runner.change_task_permissions(task_id, request.permission_mode)

    @app.post("/api/tasks/{task_id}/auto", status_code=202)
    def auto_message(task_id:int,request:ContinueRequest):
        # Older clients can keep using this URL; the main Agent handles the text.
        return continue_task(task_id, request)

    @app.post("/api/tasks/{task_id}/supervisor")
    def ask_supervisor(task_id: int, request: ContinueRequest):
        return {"answer": supervisor.ask(task_id, request.instruction)}

    @app.post("/api/tasks/{task_id}/supervisor-budget")
    def raise_supervisor_limit(task_id: int, request: BudgetRequest):
        increase_supervisor_budget(task_id, request.budget)
        return {"budget": request.budget}

    @app.post("/api/tasks/{task_id}/jobs/{job_id}")
    def manage_job(task_id: int, job_id: int, request: ControlRequest):
        return {"detail": control(task_id, job_id, request.action, request.seconds)}

    @app.post("/api/tasks/{task_id}/desktop", status_code=202)
    def desktop_command(task_id: int, request: DesktopRequest):
        db.get_task(task_id)
        desktop_session.request(task_id, request.session, request.action)
        return {"status":"requested"}

    @app.post("/api/tasks/{task_id}/stop")
    def stop_task(task_id: int):
        return {"detail": request_stop(task_id)}

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: int):
        tools = db.get_tool_calls(run_id)
        for record in tools:
            record["observation"] = observe(record).summary
        return {"run": db.get_run(run_id), "tools": tools,
                "approvals": db.get_approvals(run_id)}

    def python_root(task_id):
        return resolve_workspace(db.get_task(task_id)["repo_path"])

    @app.get("/api/tasks/{task_id}/python")
    def python_list(task_id: int):
        return python_env.listing(python_root(task_id))

    @app.post("/api/tasks/{task_id}/python")
    def python_select(task_id: int, request: PythonSelection):
        root = python_root(task_id)
        if background.busy(task_id):
            raise HTTPException(409, "请在本轮执行结束后切换环境")
        return python_env.choose(root, request.environment_id)

    @app.post("/api/tasks/{task_id}/python/inspect")
    def python_inspect(task_id: int, request: PythonSelection):
        return python_env.inspect_environment(python_root(task_id), request.environment_id)

    @app.get("/api/capabilities")
    def capabilities():
        from app.computer.experience import listing
        from app.tools.dynamic.promotion import shared_catalog
        return {"tools": shared_catalog(), "techniques": listing()}

    @app.get("/api/learning-settings")
    def learning_settings():
        from app.agent.workflow.strategy import get_learning_settings
        return {"learning_mode": get_learning_settings()["learning_mode"]}

    @app.post("/api/learning-settings")
    def update_learning_settings(request: LearningSettingsRequest):
        from app.agent.workflow.strategy import save_learning_settings
        saved = save_learning_settings(learning_mode_value=request.learning_mode)
        return {"learning_mode": saved["learning_mode"]}

    @app.post("/api/capabilities/{name}/{action}")
    def change_capability(name: str, action: Literal["enable","disable"]):
        from app.tools.dynamic.promotion import set_enabled
        return set_enabled(name,action=="enable")

    @app.get("/api/tasks/{task_id}/task-tools")
    def task_tools(task_id: int):
        db.get_task(task_id)
        return [spec["name"] for spec in load_active_tool_specs(task_id)]

    @app.get("/api/tasks/{task_id}/task-tools/{name}")
    def review_tool(task_id: int, name: str):
        db.get_task(task_id)
        return review_task_tool(task_id, name)

    @app.post("/api/tasks/{task_id}/task-tools/{name}/promote", status_code=201)
    def promote_tool(task_id: int, name: str, request: PromotionRequest):
        db.get_task(task_id)
        return {"name": promote_task_tool(task_id, name, request.digest)}

    @app.post("/api/start", status_code=202)
    def start(request: StartRequest):
        root = resolve_workspace(request.repo_path)
        prompt = request.prompt.strip()
        if not prompt:
            raise ValueError("请输入你的任务")
        documents = [item.model_dump() for item in request.materials]
        with worker.lock:
            worker.require_idle()
            if request.kind == "quick":
                grant_external_files(root, documents)
                return worker.start(None, prompt, lambda notify: runner.run_agent(
                    prompt, str(root), documents, on_run_started=notify, thread_id=request.thread_id,
                    permission_mode=request.permission_mode,
                    model_profile=request.model_profile,
                ))
            task_id = runner.start_task(str(root), prompt, request.budget, request.criteria, documents,
                                        thread_id=request.thread_id,
                                        permission_mode=request.permission_mode,
                                        model_profile=request.model_profile)
            return launch_turn(task_id, None, "execute", prompt)

    def launch_turn(task_id, instruction, mode, prompt):
        if detached:
            return background.launch(task_id, instruction, mode=mode)
        return worker.start(task_id, prompt, lambda notify: runner.run_task_turn(
            task_id, instruction, mode=mode, on_run_started=notify,
        ))

    @app.post("/api/tasks/{task_id}/continue", status_code=202)
    def continue_task(task_id: int, request: ContinueRequest):
        instruction = request.instruction.strip()
        mode = request.mode
        if mode not in ("execute", "auto") and not instruction:
            raise ValueError("请填写本轮请求")
        with worker.lock:
            task = db.get_task(task_id)
            running = background.busy(task_id)
            runs = run_history(task_id)
            latest = runs[-1] if runs else None
            if request.expected_turn_id is not None and (
                not running or not latest or latest["turn_id"] != request.expected_turn_id
            ):
                raise HTTPException(409, "当前轮次已变化，请确认后重新发送")
            if any(r["status"] == "awaiting_approval" for r in runs):
                if instruction and mode in ("execute", "auto"):
                    return {"status": "queued", "message_id": enqueue(task_id, instruction)}
                raise HTTPException(409, "请先处理待审批操作，或使用监管提问")
            if running:
                if mode in ("audit", "interrupt"):
                    if mode == "interrupt" and task_exhausted(task):
                        raise HTTPException(409, "请先提高执行预算")
                    return background.launch(task_id, instruction, interrupt=True,
                                             mode="audit" if mode == "audit" else "execute")
                if not instruction:
                    raise HTTPException(409, "执行 Agent 正在运行")
                return {"status": "queued", "message_id": enqueue(task_id, instruction)}
            worker.require_idle()

            if mode in ("auto", "interrupt"):
                mode = "execute"
            if mode == "execute" and task_exhausted(task):
                raise HTTPException(409, "请先提高任务预算")
            resumable = latest and latest["status"] in {"running", "interrupted", "failed", "paused"}
            if not instruction and not resumable and inbox(task_id):
                instruction = "处理排队的用户指令。"
            if task["status"] in {"completed", "blocked"} and not instruction and not resumable:
                raise HTTPException(409, "请输入新的修改意见，以继续当前任务")
            return launch_turn(task_id, instruction or None, mode, instruction or "继续任务")

    @app.post("/api/tasks/{task_id}/budget")
    def budget(task_id: int, request: TaskBudgetRequest):
        with worker.lock:
            db.increase_task_budget(task_id, request.budget)
            return db.get_task(task_id)

    @app.post("/api/tasks/{task_id}/materials")
    def add_material(task_id: int, material: Material):
        with worker.lock:
            worker.require_idle()
            if background.busy(task_id):
                raise HTTPException(409, "任务运行中，请在本轮结束后调整资料")
            if any(run["status"] == "awaiting_approval" for run in run_history(task_id)):
                raise HTTPException(409, "请先处理待审批操作，再调整任务资料")
            return runner.add_task_external_files(task_id, [material.model_dump()], replace_modes=True)

    @app.post("/api/runs/{run_id}/approval", status_code=202)
    def approve(run_id: int, request: ApprovalRequest):
        with worker.lock:
            worker.require_idle()
            run = db.get_run(run_id)
            if run["status"] != "awaiting_approval":
                raise HTTPException(409, "这条运行已经没有待处理的审批")
            if detached and run["task_id"] is not None:
                return background.launch(run["task_id"], approval=[run_id, request.approved])
            return worker.start(run["task_id"], run["question"],
                                lambda _: runner.resume_approval(run_id, request.approved),
                                run_id=run_id)

    @app.get("/api/browse")
    def browse(path: str = "", files: bool = False):
        folder = Path(path).expanduser().resolve(strict=True) if path else Path.home().resolve()
        if not folder.is_dir():
            raise ValueError("请选择目录")
        entries = []
        with os.scandir(folder) as items:
            for item in items:
                try:
                    is_dir = item.is_dir()
                    if not is_dir and not (files and item.is_file()):
                        continue
                    entries.append({"name": item.name, "path": item.path, "directory": is_dir})
                except OSError:
                    continue
        entries.sort(key=lambda item: (not item["directory"], item["name"].casefold()))
        return {"path": str(folder), "parent": str(folder.parent), "entries": entries[:1000],
                "home": str(Path.home()), "desktop": str(Path.home() / "Desktop")}

    @app.get("/api/runs/{run_id}/snapshot")
    def snapshot_view(run_id:int, path:str|None=None):
        return snapshot(run_id,path)

    @app.post("/api/runs/{run_id}/undo")
    def undo(run_id:int, request:UndoRequest):
        with worker.lock:
            worker.require_idle()
            return snapshot(run_id,request.path,undo=True,candidate=request.candidate)

    @app.get("/api/memory")
    def memories(task_id:int|None=None, run_id:int|None=None):
        return memory.listing(workspace(task_id,run_id))

    @app.post("/api/memory")
    def edit_memory(request:MemoryRequest, task_id:int|None=None, run_id:int|None=None):
        root = workspace(task_id,run_id)
        memory.change(root,**request.model_dump())
        return memory.listing(root)

    @app.get("/api/changes")
    def changes(task_id: int | None = None, run_id: int | None = None, path: str | None = None):
        if (task_id is None) == (run_id is None):
            raise ValueError("需要指定一个任务或运行")
        record = db.get_task(task_id) if task_id is not None else db.get_run(run_id)
        root = resolve_workspace(record["repo_path"])
        return file_diff(root, path) if path is not None else {"files": changed_files(root)}

    if (dist / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

    @app.get("/")
    def index():
        if not (dist / "index.html").is_file():
            return JSONResponse({"detail": "请先执行 npm ci --prefix ui 和 npm run build --prefix ui"}, 503)
        return FileResponse(dist / "index.html")

    return app
