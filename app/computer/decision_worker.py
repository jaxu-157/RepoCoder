"""Safe isolated Python subprocess runner for real-time controller policies."""

import ast
from collections import deque
import heapq
import json
import math
import sys

AVAILABLE_VARS = (
    "x, y, vx, vy, dt, ref, ref_x, ref_y, rvx, rvy, head_dx, head_dy, ref_moved, "
    "reg_x1, reg_y1, reg_x2, reg_y2, error, dx, dy, width, height, obstacles, state"
)
_VALUE_VAR_NAMES = frozenset(
    {"x", "y", "vx", "vy", "dt", "ref", "ref_x", "ref_y", "rvx", "rvy", "obstacles"}
)
_FORBIDDEN_NODES = (
    ast.Import,
    ast.ImportFrom,
    ast.With,
    ast.AsyncWith,
    ast.AsyncFor,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Global,
    ast.Nonlocal,
    ast.Delete,
)
_SAFE_BUILTINS = {
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "divmod": divmod,
    "enumerate": enumerate,
    "filter": filter,
    "float": float,
    "frozenset": frozenset,
    "int": int,
    "isinstance": isinstance,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "pow": pow,
    "range": range,
    "reversed": reversed,
    "round": round,
    "set": set,
    "slice": slice,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
    "True": True,
    "False": False,
    "None": None,
}
_SAFE_MATH = {
    name: getattr(math, name)
    for name in (
        "sqrt", "hypot", "atan2", "sin", "cos", "tan", "floor", "ceil",
        "fabs", "isnan", "isfinite", "inf", "pi", "tau", "copysign",
    )
}
_SAFE_HEAPQ = {
    "heappush": heapq.heappush,
    "heappop": heapq.heappop,
    "heapify": heapq.heapify,
}


class _SafeModule:
    def __init__(self, attrs):
        for k, v in attrs.items():
            object.__setattr__(self, k, v)


def _assigns_state(fn):
    for node in ast.walk(fn):
        if isinstance(node, ast.Name) and node.id == "state" and isinstance(node.ctx, ast.Store):
            return True
    return False


def program(source):
    tree = ast.parse(source)
    decide_fn = None
    for top in tree.body:
        if isinstance(top, ast.FunctionDef) and top.name == "decide":
            decide_fn = top
    if decide_fn is None:
        raise ValueError("需要定义顶层函数 def decide():")
    if decide_fn.args.args or decide_fn.args.vararg or decide_fn.args.kwarg or decide_fn.args.kwonlyargs:
        raise ValueError("def decide(): 不接受参数，直接读取内置变量 x, y, ref_x, ref_y, obstacles 等")
    count = sum(1 for _ in ast.walk(tree))
    if count > 2500:
        raise ValueError(f"控制程序 AST 节点数 ({count}) 超出上限 2500，请精简逻辑")

    for node in ast.walk(tree):
        line = getattr(node, "lineno", "?")
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            raise ValueError(
                f"第 {line} 行不允许 import；已预置 math、deque（collections.deque）和 heapq，可直接使用"
            )
        if isinstance(node, _FORBIDDEN_NODES):
            raise ValueError(f"第 {line} 行不允许使用语法 {type(node).__name__}")
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise ValueError(f"第 {line} 行不允许访问双下划线名称 {node.id}")
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            raise ValueError(f"第 {line} 行不允许访问双下划线属性 .{node.attr}")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fname = node.func.id
            if fname in _VALUE_VAR_NAMES:
                raise ValueError(
                    f"第 {line} 行不支持调用 {fname}(...)：{fname} 是框架传入的数值/列表变量，不是像素采样函数；多目标/障碍检测请配 policy.target / policy.reference / policy.obstacles"
                )
            if fname in ("eval", "exec", "compile", "open", "__import__", "getattr", "setattr", "delattr", "globals", "locals", "vars", "dir", "type", "input", "breakpoint"):
                raise ValueError(f"第 {line} 行不允许调用内置函数 {fname}()")

    if _assigns_state(decide_fn):
        decide_fn.body.insert(0, ast.Global(names=["state"]))
        ast.fix_missing_locations(tree)

    return compile(tree, "<policy>", "exec")


def _safe_json_state(val):
    try:
        raw = json.dumps(val, ensure_ascii=False)
        if len(raw) <= 512:
            return json.loads(raw)
    except Exception:
        pass
    if isinstance(val, dict):
        return {"type": "dict", "len": len(val)}
    if isinstance(val, (list, tuple, set)):
        return {"type": type(val).__name__, "len": len(val)}
    return str(val)[:64]


def _validate_action(action):
    if action is None:
        return ""
    if isinstance(action, bool):
        raise ValueError("return 不能为布尔值")
    if isinstance(action, int) and action in (-1, 0, 1, 2):
        return int(action)
    if isinstance(action, str) and len(action) <= 24:
        return action
    raise ValueError(
        "return 只能为 -1, 0, 1, 2 或方向键名（'up'/'down'/'left'/'right'/'w'/'a'/'s'/'d'/'space'/''/'stop'）或 keys_map 中的键"
    )


if __name__ == "__main__":
    ns = None
    decide_fn = None
    for line in sys.stdin:
        try:
            data = json.loads(line)
            if decide_fn is None:
                code = program(data["source"])
                ns = {
                    "__builtins__": _SAFE_BUILTINS,
                    "math": _SafeModule(_SAFE_MATH),
                    "deque": deque,
                    "heapq": _SafeModule(_SAFE_HEAPQ),
                    "state": 0,
                }
                exec(code, ns, ns)
                decide_fn = ns.get("decide")
                if not callable(decide_fn):
                    raise ValueError("未找到可调用函数 decide()")
                result = {"ready": True}
            else:
                for k, v in data.items():
                    if k != "state":
                        ns[k] = v
                action = _validate_action(decide_fn())
                result = {"action": action, "state": _safe_json_state(ns.get("state", 0))}
        except NameError as exc:
            result = {"error": f"未知变量 {exc}。可用变量: {AVAILABLE_VARS}"[:400]}
        except KeyError as exc:
            result = {"error": f"字典/键错误 KeyError({exc})。可用变量: {AVAILABLE_VARS}"[:400]}
        except (
            ValueError,
            TypeError,
            IndexError,
            ArithmeticError,
            SyntaxError,
            RecursionError,
            AttributeError,
        ) as exc:
            result = {"error": str(exc)[:400]}
        print(json.dumps(result), flush=True)
