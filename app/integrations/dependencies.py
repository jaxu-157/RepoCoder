"""Install binary wheels in a per-repository venv only when reuse is insufficient."""
import os
import sys
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from app.config import positive_int_env
from app.integrations import python_env as env
from app.security.approval import valid_package_spec
from app.security.sandbox.windows import run_host_process
from app.security.sandbox.resources import resource


def _run(args, folder, timeout):
    environment = {
        name: value for name, value in os.environ.items()
        if name.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "HTTP_PROXY",
                            "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "LOCALAPPDATA", "USERPROFILE"}
    }
    environment.update({"PYTHONNOUSERSITE": "1", "PIP_CONFIG_FILE": os.devnull})
    result = run_host_process(args, cwd=folder, environment=environment, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"项目环境安装失败 {result.stderr[-1800:] or result.stdout[-1000:]}")
    return result.stdout[-2000:]


def _target(root, current):
    if current.kind == "managed":
        return current
    folder = env.directory(root)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder/current.key
    if target.resolve() != target or current.base.is_relative_to(root):
        raise PermissionError("项目环境路径异常")
    runtime = env.Runtime("managed", target, current.base, current.prefix)
    if not runtime.python.is_file() or not (target/"pyvenv.cfg").is_file():
        _run([str(current.base/"python.exe"), "-I", "-m", "venv", str(target)], folder, 180)
    # A plain path in .pth appends the parent's packages after the project's own.
    # Only sandboxed Python starts in this environment. The installer runs separately.
    (runtime.site/"repocoder_parent.pth").write_text(str(current.site)+"\n", encoding="utf-8")
    return runtime


def _torch_spec(package, variant):
    if variant not in {"auto", "cpu", "cu121", "cu124", "cu126", "cu128", "cu130"}:
        raise ValueError("未知 PyTorch 版本类型")
    if variant == "auto":
        if "+" in package:
            variant = package.rsplit("+",1)[1]
            if variant not in {"cpu","cu121","cu124","cu126","cu128","cu130"}:
                raise ValueError("不支持该 PyTorch 构建版本")
        else:
            # CUDA 12.1 is the tested default for this Windows profile.
            variant = "cu121" if (Path(os.environ["SystemRoot"])/"System32/nvidia-smi.exe").exists() else "cpu"
    if "+" in package and not package.endswith("+"+variant):
        raise ValueError("包版本与指定的 CPU/CUDA 版本冲突")
    if "==" in package and "+" not in package:
        package += "+" + variant
    return package, variant


def install_dependency(root: Path, package: str, variant="auto") -> dict:
    if not valid_package_spec(package):
        raise ValueError("仅支持包名或 包名==版本，不接受 URL、路径或 pip 参数")
    root = root.resolve(strict=True)
    broker = Path(sys.base_prefix).resolve()/"python.exe"
    if broker.is_relative_to(root):
        raise PermissionError("安装程序位于目标仓库内")
    with resource("environment", root):
        current = env.selected(root)
        req = Requirement(package)
        name = canonicalize_name(req.name)
        existing = current.packages().get(name)
        compatible = existing and req.specifier.contains(existing)
        if name == "torch":
            if variant == "auto" and "+" not in package and compatible and current.describe()["cuda_build"]:
                return {"package":package, "version":existing, "reused":True, "python":str(current.python)}
            package, variant = _torch_spec(package, variant)
            compatible = compatible and (existing.endswith("+"+variant) or
                                          (variant == "cpu" and not current.describe()["cuda_build"]))
        elif variant != "auto":
            raise ValueError("只有 torch 支持选择 GPU 或 CPU 版本")
        if compatible:
            return {"package":package, "version":existing, "reused":True, "python":str(current.python)}
        runtime = _target(root, current)
        folder = env.directory(root)
        timeout = positive_int_env("REPOCODER_INSTALL_TIMEOUT_SECONDS", 5400 if name == "torch" else 1200)
        pip = [str(broker), "-I", "-m", "pip", "install", "--isolated",
               "--timeout", "120", "--disable-pip-version-check", "--no-input", "--only-binary=:all:", "--no-compile",
               "--progress-bar", "off", "--target", str(runtime.site), "--upgrade",
               "--python-version", env.python_version(runtime.base)]
        if name == "torch":
            # Choose torch from the official build index alone, and resolve its
            # dependencies from PyPI using that local wheel as the direct input.
            from tempfile import TemporaryDirectory
            with TemporaryDirectory(dir=folder) as temp:
                _run([str(broker), "-I", "-m", "pip", "download", "--isolated", "--no-input",
                      "--timeout", "120", "--disable-pip-version-check", "--only-binary=:all:", "--no-deps",
                      "--python-version", env.python_version(runtime.base), "--dest", temp,
                      "--index-url", "https://download.pytorch.org/whl/"+variant, package], folder, timeout)
                wheel, = Path(temp).glob("torch-*.whl")
                output = _run([*pip, "--index-url", "https://pypi.org/simple", str(wheel)], folder, timeout)
        else:
            output = _run([*pip, "--index-url", "https://pypi.org/simple", package], folder, timeout)
        env._packages.cache_clear()
        if current.kind != "managed":
            env._save(folder/"managed.json", {"folder":runtime.prefix.name,"parent":current.key})
            env.choose(root, runtime.key)
        return {"package":package, "location":str(runtime.site), "python":str(runtime.python),
                "output":output, "reused":False}
