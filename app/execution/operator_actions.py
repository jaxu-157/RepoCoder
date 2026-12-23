"""User-facing actions shared by CLI and workbench, outside the agent registry."""
from contextlib import nullcontext
from app.execution import snapshots
from app.persistence import db
from app.workspace import resolve_workspace


def workspace(task_id=None,run_id=None):
    if (task_id is None)==(run_id is None):
        raise ValueError("请选择一个任务或运行")
    row = db.get_task(task_id) if task_id is not None else db.get_run(run_id)
    return resolve_workspace(row["repo_path"])


def snapshot(run_id,path=None,*,undo=False,candidate=False):
    run = db.get_run(run_id)
    root = resolve_workspace(run["repo_path"])
    if not undo:
        return snapshots.preview(root,run_id,path)
    from app.execution.runner import _task_execution
    guard = _task_execution(run["task_id"],probe=True) if run["task_id"] else nullcontext()
    with guard:
        if db.get_run(run_id)["status"] in {"running","awaiting_approval"}:
            raise ValueError("请先结束执行或处理待审批操作")
        return {"restored":snapshots.restore(root,run_id,path,allow_candidate=candidate)}
