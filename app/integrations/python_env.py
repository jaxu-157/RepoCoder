"""Discover local Python runtimes without executing project code on the host."""
import ast
import hashlib
import json
import os
import re
import sys
import uuid
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from packaging.requirements import Requirement, InvalidRequirement
from packaging.utils import canonicalize_name

from app.persistence.storage import PROJECT_ROOT, trusted_data_dir


@dataclass(frozen=True)
class Runtime:
    kind: str
    prefix: Path
    base: Path
    parent: Path | None = None

    @property
    def python(self):
        return self.prefix / ("Scripts/python.exe" if self.prefix != self.base else "python.exe")

    @property
    def site(self):
        return self.prefix / "Lib/site-packages"

    @property
    def key(self):
        return self.kind + "-" + _key(self.python)

    def sites(self):
        yield self.site
        if self.parent:
            yield self.parent / "Lib/site-packages"

    def packages(self):
        result = {}
        for site in reversed(list(self.sites())):
            if site.is_dir():
                result.update(_packages(site, site.stat().st_mtime_ns))
        return result

    def describe(self):
        pkgs = self.packages()
        torch = pkgs.get("torch")
        source = next((s for s in self.sites() if (s/"torch").is_dir()), None)
        cuda = bool(torch and ("+cu" in torch or (source and (source/"torch/lib/torch_cuda.dll").is_file())))
        return {"id": self.key, "kind": self.kind, "python": str(self.python),
                "version": python_version(self.base), "torch": torch, "cuda_build": cuda}


def _key(path):
    return hashlib.sha256(os.path.normcase(str(path)).encode()).hexdigest()[:20]


@lru_cache(maxsize=64)
def _packages(site, mtime):
    result = {}
    for item in site.glob("*.dist-info"):
        name, sep, version = item.name[:-10].rpartition("-")
        if sep:
            result[canonicalize_name(name)] = version
    return result


def python_version(base):
    for dll in base.glob("python3*.dll"):
        match = re.fullmatch(r"python3(\d+)\.dll", dll.name.lower())
        if match:
            return "3." + match[1]
    return ""


def directory(root):
    root = root.resolve(strict=True)
    store = trusted_data_dir() / "python"
    target = store / _key(root)
    if store.resolve().is_relative_to(root) or target.resolve().parent != store.resolve():
        raise PermissionError("Python 环境目录与目标仓库重叠或指向其他目录")
    return target


def _known_bases():
    yield Path(sys.base_prefix).resolve()
    conda = Path.home()/".conda/environments.txt"
    if conda.is_file():
        for line in conda.read_text(encoding="utf-8", errors="replace").splitlines():
            path = Path(line.strip())
            if path.is_absolute() and (path/"conda-meta").is_dir():
                yield path.resolve()
    for part in os.get_exec_path():
        path = Path(part.strip('"'))
        if path.is_absolute() and path.name.lower() != "windowsapps" and (path/"python.exe").is_file():
            yield path.resolve()


def _venv_base(prefix, bases):
    cfg = prefix/"pyvenv.cfg"
    if cfg.is_file() and cfg.stat().st_size <= 16384:
        for line in cfg.read_text(encoding="utf-8", errors="replace").splitlines():
            name, _, value = line.partition("=")
            if name.strip().lower() == "home":
                home = Path(value.strip())
                return next((b for b in bases if b == home), None)
    return None


def runtimes(root):
    root = root.resolve(strict=True)
    bases = [p for p in dict.fromkeys(_known_bases()) if (p/"python.exe").is_file()
             and not p.is_relative_to(root)]
    items = []
    for name in (".venv", "venv"):
        prefix = root/name
        if prefix.resolve() != prefix or not (prefix/"Scripts/python.exe").is_file():
            continue
        base = _venv_base(prefix, bases)
        if base and (prefix/"Scripts/python.exe").resolve().is_relative_to(root):
            items.append(Runtime("project", prefix, base))
    for base in bases:
        items.append(Runtime("conda" if (base/"conda-meta").is_dir() else "system", base, base))
    prefix = PROJECT_ROOT / ".venv"
    base = _venv_base(prefix, bases)
    if base and (prefix/"Scripts/python.exe").is_file() and not prefix.is_relative_to(root):
        items.append(Runtime("repocoder", prefix, base))
    folder = directory(root)
    pointer = folder/"managed.json"
    if pointer.is_file():
        record = json.loads(pointer.read_text(encoding="utf-8"))
        prefix = folder/record["folder"]
        parent = next((r for r in items if r.key == record["parent"]), None)
        if (parent and prefix.resolve().parent == folder.resolve()
                and (prefix/"Scripts/python.exe").is_file()):
            items.insert(0, Runtime("managed", prefix, parent.base, parent.prefix))
    return items


def _requirements(root):
    required = {}
    file = root/"requirements.txt"
    if file.is_file() and file.resolve().is_relative_to(root) and file.stat().st_size < 200000:
        for line in file.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            try:
                req = Requirement(line.partition("#")[0].strip())
                if not req.marker or req.marker.evaluate():
                    required[canonicalize_name(req.name)] = req.specifier
            except (InvalidRequirement, ValueError):
                continue
    pyproject = root/"pyproject.toml"
    if pyproject.is_file() and pyproject.resolve().is_relative_to(root) and pyproject.stat().st_size < 200000:
        try:
            import tomllib
            data = tomllib.loads(pyproject.read_text(encoding="utf-8-sig", errors="replace"))
            project = data.get("project") if isinstance(data, dict) else None
            if isinstance(project, dict):
                deps = list(project.get("dependencies") or [])
                for raw in deps:
                    if not isinstance(raw, str):
                        continue
                    try:
                        req = Requirement(raw.strip())
                        if not req.marker or req.marker.evaluate():
                            required.setdefault(canonicalize_name(req.name), req.specifier)
                    except (InvalidRequirement, ValueError):
                        continue
        except (OSError, ValueError):
            pass
    # Cover standalone scripts with no dependency manifest, without importing them.
    for file in list(root.glob("*.py"))[:30]:
        if not file.resolve().is_relative_to(root) or file.stat().st_size > 150000:
            continue
        try:
            tree = ast.parse(file.read_text(encoding="utf-8-sig", errors="replace"))
        except (SyntaxError, ValueError, RecursionError):
            continue
        for node in tree.body:
            names = [n.name for n in node.names] if isinstance(node, ast.Import) else (
                [node.module] if isinstance(node, ast.ImportFrom) and node.module and not node.level else [])
            for name in names:
                module = name.split(".")[0]
                if module in sys.stdlib_module_names or (root/(module+".py")).exists() or (root/module).exists():
                    continue
                package = {"PIL":"pillow", "yaml":"pyyaml", "sklearn":"scikit-learn",
                           "cv2":"opencv-python"}.get(module, module)
                required.setdefault(canonicalize_name(package), None)
    return required


def _score(runtime, requirements):
    packages = runtime.packages()
    matched = conflicts = 0
    for name, spec in requirements.items():
        version = packages.get(name)
        if version:
            if spec and not spec.contains(version):
                conflicts += 1
            else:
                matched += 1
    gpu = "torch" in requirements and runtime.describe()["cuda_build"]
    return (-conflicts, int(gpu), matched, int(runtime.kind == "project"))


def _save(file, data):
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_suffix("." + uuid.uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(file)


def selected(root, items=None):
    root = root.resolve(strict=True)
    items = runtimes(root) if items is None else items
    choice = directory(root)/"selection.json"
    if choice.is_file():
        key = json.loads(choice.read_text(encoding="utf-8"))["id"]
        runtime = next((item for item in items if item.key == key), None)
        if runtime:
            return runtime
        raise ValueError("已选 Python 环境不存在，请重新选择或切换到自动")
    if not items:
        raise ValueError("没有找到可用的 Python 环境")
    if items[0].kind in ("project", "managed"):
        return items[0]
    required = _requirements(root)
    return max(items, key=lambda item: _score(item, required)) if required else items[0]


def listing(root):
    items = runtimes(root)
    try:
        current = selected(root, items).key
    except ValueError:
        current = None
    return {"selected": current, "automatic": not (directory(root)/"selection.json").exists(),
            "environments": [item.describe() for item in items]}


def choose(root, key):
    path = directory(root)/"selection.json"
    if key == "auto":
        path.unlink(missing_ok=True)
    else:
        if not any(item.key == key for item in runtimes(root)):
            raise ValueError("请选择已发现的 Python 环境")
        _save(path, {"id": key})
    return listing(root)


def inspect_environment(root, key="", packages=()):
    from app.security.sandbox.windows import run_sandboxed_process
    item = selected(root) if not key or key == "auto" else next(
        (r for r in runtimes(root) if r.key == key), None)
    if not item:
        raise ValueError("没有找到对应的 Python 环境")
    if len(packages) > 60 or not all(re.fullmatch(r"[\w.-]{1,100}", p) for p in packages):
        raise ValueError("请提供最多 60 个包名")
    code = """
import json, sys, importlib.metadata as md, importlib.util
data = dict(python=sys.executable, version=sys.version.split()[0], packages={})
for name in json.loads(sys.argv[1]):
    try:
        data['packages'][name] = md.version(name)
    except md.PackageNotFoundError:
        data['packages'][name] = None
if importlib.util.find_spec('torch'):
    try:
        import torch
        data.update(torch=torch.__version__, torch_path=torch.__file__, cuda=torch.cuda.is_available())
        if data['cuda']:
            data['gpu'] = torch.cuda.get_device_name(0)
            data['gpu_compute'] = (torch.ones(2,device='cuda') * 2).sum().item() == 4
    except Exception as exc:
        data.update(cuda=False, torch_error=str(exc)[:600])
print(json.dumps(data))
"""
    result = run_sandboxed_process([str(item.python), "-I", "-X", "utf8", "-c", code,
                                    json.dumps(list(packages))], root, 180, runtime=item, readonly=True)
    if result.returncode or not result.stdout.strip():
        raise RuntimeError("环境检查失败 " + result.stderr[-900:])
    return {"id":item.key, **json.loads(result.stdout.splitlines()[-1])}
