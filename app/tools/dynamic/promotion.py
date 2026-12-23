"""Review and publish an independent copy of an active task tool."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from app.tools.dynamic import store


SHARED_ROOT = store.TOOL_ROOT.parent / "shared_tools"


def shared_tool_specs() -> list[dict]:
    return [s for s in store.load_tool_specs(SHARED_ROOT)
            if not (s["source_path"].parent/".disabled").exists()]


def shared_catalog():
    return [{"name":s["name"], "description":s["description"][:180],
             "automatic":bool(s.get("automatic")),
             "enabled":not (s["source_path"].parent/".disabled").exists()}
            for s in store.load_tool_specs(SHARED_ROOT)]


def set_enabled(name,enabled):
    for s in store.load_tool_specs(SHARED_ROOT):
        if s["name"]==name:
            flag = s["source_path"].parent/".disabled"
            if enabled:
                flag.unlink(missing_ok=True)
            else:
                flag.touch()
            return {"name":name,"enabled":enabled}
    raise ValueError("未找到通用工具")


def review_task_tool(task_id: int, name: str) -> dict:
    directory = store.task_tool_dir(task_id, name)
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("name") != name or manifest.get("status") != "active":
        raise ValueError("只有当前任务中已启用的工具可以晋升")

    shared_name = store.SHARED_PREFIX + name
    if len(shared_name) > 64:
        raise ValueError("加上 shared_ 后，工具名不能超过 64 个字符")
    if (SHARED_ROOT / shared_name).exists():
        raise ValueError(f"通用工具 {shared_name} 已存在")
    # Older tasks could create names that are now reserved for shared tools.
    if any((task_dir / shared_name).is_dir() for task_dir in store.TOOL_ROOT.iterdir()):
        raise ValueError(f"已有任务工具使用名称 {shared_name}")

    source = (directory / "tool.py").read_text(encoding="utf-8")
    tests = json.loads((directory / "tests.json").read_text(encoding="utf-8"))
    store.validate_tool_interface(manifest, source)
    store.validate_tool_tests(tests)

    inputs = {
        json.dumps([case["args"], case.get("files", {})], sort_keys=True)
        for case in tests
    }
    if len(inputs) < 2:
        raise ValueError("晋升需要至少两组不同参数或文件内容的测试")

    review = {
        "name": shared_name,
        "description": manifest["description"],
        "parameters": manifest["parameters"],
        "source": source,
        "tests": tests,
    }
    content = json.dumps(review, ensure_ascii=False, sort_keys=True)
    return {**review, "digest": hashlib.sha256(content.encode("utf-8")).hexdigest()}


def promote_task_tool(task_id: int, name: str, digest: str) -> str:
    review = review_task_tool(task_id, name)
    if review["digest"] != digest:
        raise ValueError("工具内容已变化，请重新查看并确认")

    shared_name = review["name"]
    SHARED_ROOT.mkdir(parents=True, exist_ok=True)
    destination = SHARED_ROOT / shared_name
    with TemporaryDirectory(prefix=".promotion-", dir=SHARED_ROOT) as temporary:
        package = Path(temporary) / shared_name
        package.mkdir()
        source = package / "tool.py"
        source.write_text(review["source"], encoding="utf-8", newline="")
        from app.persistence.db import get_task
        store.run_tool_tests(source, review["tests"], get_task(task_id)["permission_mode"])

        manifest = {key: review[key] for key in ("name", "description", "parameters")}
        manifest["status"] = "active"
        for filename, data in (("manifest.json", manifest), ("tests.json", review["tests"])):
            (package / filename).write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8",
            )
        try:
            package.rename(destination)
        except OSError:
            if destination.exists():
                raise ValueError(f"通用工具 {shared_name} 已存在") from None
            raise
    return shared_name
