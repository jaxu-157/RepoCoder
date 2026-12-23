import re
import json
from pathlib import Path, PureWindowsPath
import ast
from tempfile import TemporaryDirectory
from app.tools.dynamic.runner import run_tool_in_subprocess
from app.persistence.storage import trusted_data_dir


TOOL_ROOT = trusted_data_dir() / "task_tools"
SHARED_PREFIX = "shared_"


def task_tool_dir(task_id: int, name: str) -> Path:
    if task_id < 1:
        raise ValueError("task_id必须是正整数")
    if re.fullmatch(r"[a-z][a-z0-9_]*", name) is None:
        raise ValueError("工具名只能由小写字母、数字和下划线组成，且必须以字母开头")
    
    return TOOL_ROOT / str(task_id) / name


def save_tool_draft(
    task_id: int,
    name: str,
    description: str,
    parameters: dict,
    source: str,
) -> Path:
    directory = task_tool_dir(task_id, name)
    if name=="discover_tools" or name.startswith(SHARED_PREFIX):
        raise ValueError("shared_ 前缀保留给晋升工具")
    
    directory.mkdir(parents=True, exist_ok=False)

    manifest = {
        "name": name,
        "description": description,
        "parameters": parameters,
        "status": "draft",
    }

    (directory / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (directory / "tool.py").write_text(source, encoding="utf-8")
    return directory



    
    
def revise_tool_draft(
    task_id: int,
    name: str,
    *,
    source: str | None = None,
    description: str | None = None,
    parameters: dict | None = None,
) -> None:
    directory = task_tool_dir(task_id, name)
    manifest_path = directory / "manifest.json"
    source_path = directory / "tool.py"

    if not manifest_path.is_file() or not source_path.is_file():
        raise FileNotFoundError(f"工具草稿不存在：{name}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("status") != "draft":
        raise ValueError("只能修改 draft 状态的工具")

    if source is not None:
        source_path.write_text(source, encoding="utf-8")
    if description is not None:
        manifest["description"] = description
    if parameters is not None:
        manifest["parameters"] = parameters

    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    
    
def validate_tool_draft(task_id: int, name: str) -> dict:
    directory = task_tool_dir(task_id, name)
    manifest = json.loads(
        (directory / "manifest.json").read_text(encoding="utf-8")
    )

    if manifest.get("name") != name or manifest.get("status") != "draft":
        raise ValueError("工具名称不符，或工具不是 draft 状态")

    validate_tool_interface(manifest, (directory / "tool.py").read_text(encoding="utf-8"))
    return manifest


def validate_tool_interface(manifest: dict, source: str) -> None:
    if not isinstance(manifest.get("description"), str) or not manifest["description"].strip():
        raise ValueError("工具说明不能为空")

    parameters = manifest.get("parameters")
    if not isinstance(parameters, dict) or parameters.get("type") != "object":
        raise ValueError("parameters 必须是 object 类型的参数描述")

    properties = parameters.get("properties")
    required = parameters.get("required", [])
    if not isinstance(properties, dict):
        raise ValueError("parameters.properties 必须是字典")
    if not isinstance(required, list) or any(
        not isinstance(key, str) or key not in properties for key in required
    ):
        raise ValueError("required 必须列出 properties 中已有的参数")

    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError) as error:
        raise ValueError(f"无法解析工具代码：{error}") from error
    run_functions = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "run"
    ]
    if len(run_functions) != 1:
        raise ValueError("工具代码必须在顶层定义一个 run 函数")

    args = run_functions[0].args
    if (len(args.args) != 1 or args.args[0].arg != "args"
            or args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg):
        raise ValueError("工具入口必须写成 def run(args):")


def save_tool_tests(task_id: int, name: str, tests: list[dict]) -> Path:
    directory = task_tool_dir(task_id, name)
    manifest = json.loads(
        (directory / "manifest.json").read_text(encoding="utf-8")
    )
    if manifest.get("status") != "draft":
        raise ValueError("只能修改 draft 工具的测试")

    validate_tool_tests(tests)
    path = directory / "tests.json"
    path.write_text(
        json.dumps(tests, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def validate_tool_tests(tests: list[dict]) -> None:
    if not isinstance(tests, list) or not tests:
        raise ValueError("tests.json 至少需要一个测试用例")
    for index, case in enumerate(tests, start=1):
        if (
            not isinstance(case, dict)
            or not isinstance(case.get("args"), dict)
            or "expected" not in case
        ):
            raise ValueError(f"第 {index + 1} 个测试需要 args 和 expected")

        files = case.get("files", {})
        if not isinstance(files, dict):
            raise ValueError(f"第 {index} 个测试的 files 必须是路径到文本的映射")
        for path, content in files.items():
            if (not isinstance(path, str) or not isinstance(content, str)
                    or any(char in path for char in '\\:<>|?*"')
                    or any(ord(char) < 32 for char in path)
                    or any(part in {"", ".", ".."} or part.endswith((" ", "."))
                           or PureWindowsPath(part).is_reserved()
                           for part in path.split("/"))):
                raise ValueError(f"第 {index} 个测试含无效的相对文件路径或文本")


def test_tool_draft(task_id: int, name: str, permission_mode: str = "ask") -> int:
    validate_tool_draft(task_id, name)

    directory = task_tool_dir(task_id, name)
    tests = json.loads(
        (directory / "tests.json").read_text(encoding="utf-8")
    )
    return run_tool_tests(directory / "tool.py", tests, permission_mode)


def run_tool_tests(source_path: Path, tests: list[dict],
                   permission_mode: str = "ask") -> int:
    validate_tool_tests(tests)
    for index, case in enumerate(tests, start=1):
        with TemporaryDirectory(prefix="RepoCoderToolTest-") as temporary:
            workspace = Path(temporary)
            for relative_path, content in case.get("files", {}).items():
                target = workspace / relative_path
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("x", encoding="utf-8", newline="") as file:
                    file.write(content)
            try:
                actual = run_tool_in_subprocess(source_path, case["args"], cwd=workspace,
                                                permission_mode=permission_mode)
            except RuntimeError as error:
                raise RuntimeError(f"第 {index} 个测试执行失败：{error}") from error

            if actual != case["expected"]:
                raise ValueError(
                    f"第 {index} 个测试结果不符："
                    f"预期 {case['expected']!r}，实际 {actual!r}"
                )

    return len(tests)


def activate_tool_draft(task_id: int, name: str,
                        permission_mode: str = "ask") -> int:
    passed = test_tool_draft(task_id, name, permission_mode)

    manifest_path = task_tool_dir(task_id, name) / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("status") != "draft":
        raise ValueError("只能启用 draft 工具")

    manifest["status"] = "active"

    temporary_path = manifest_path.with_name("manifest.json.tmp")
    temporary_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary_path.replace(manifest_path)

    return passed


def load_active_tool_specs(task_id: int | None) -> list[dict]:
    if task_id is None:
        return []
    if task_id < 1:
        raise ValueError("task_id 必须是正整数")

    return load_tool_specs(TOOL_ROOT / str(task_id))


def load_tool_specs(root: Path) -> list[dict]:
    if not root.is_dir():
        return []

    specs = []
    for directory in sorted(root.iterdir()):
        if directory.name.startswith(".") or not directory.is_dir():
            continue

        manifest_path = directory / "manifest.json"
        source_path = directory / "tool.py"
        if not manifest_path.is_file() or not source_path.is_file():
            continue

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("status") != "active":
            continue
        if manifest.get("name") != directory.name:
            raise ValueError(f"工具目录与名称不一致：{directory}")

        extra = {}
        if manifest.get("automatic"):
            import hashlib
            if hashlib.sha256(source_path.read_bytes()).hexdigest()!=manifest.get("sha256"):
                continue
            extra = {"automatic":True}
        specs.append({
            **extra,
            "name": manifest["name"],
            "description": manifest["description"],
            "parameters": manifest["parameters"],
            "source_path": source_path,
        })

    return specs
