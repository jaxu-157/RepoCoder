"""Discover and read general and task-specific skills."""

import json
import re
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from app.persistence.storage import trusted_data_dir

SKILLS_ROOT = Path(__file__).resolve().parent.parent.parent / "skills"
TASK_SKILLS_ROOT = trusted_data_dir() / "task_skills"
MAX_SKILL_BYTES = 64_000
MAX_RESOURCE_BYTES = 256_000
MAX_CATALOG_CHARS = 4_000
MAX_DESCRIPTION_CHARS = 500
NAME_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")


@dataclass(frozen=True)
class SkillInfo:
    name: str
    description: str
    directory: Path


def _skill_text(path: Path, directory: Path) -> str:
    path = path.resolve()
    if not path.is_relative_to(directory):
        raise PermissionError(f"Skill 路径越界：{path}")
    if path.stat().st_size > MAX_SKILL_BYTES:
        raise ValueError(f"Skill 文件过大：{path}")
    return path.read_text(encoding="utf-8")


def _parse_skill(path: Path, directory: Path) -> SkillInfo:
    text = _skill_text(path, directory)
    if not text.startswith("---\n"):
        raise ValueError(f"Skill 缺少 YAML front matter：{path}")
    header, separator, body = text[4:].partition("\n---\n")
    if not separator or not body.strip():
        raise ValueError(f"Skill 缺少结束分隔符或正文：{path}")
    metadata = yaml.safe_load(header)
    if not isinstance(metadata, dict):
        raise ValueError(f"Skill 元数据必须是字典：{path}")
    name = metadata.get("name")
    description = metadata.get("description")
    if not isinstance(name, str) or NAME_PATTERN.fullmatch(name) is None:
        raise ValueError(f"Skill 名称不合法：{path}")
    if name != path.parent.name:
        raise ValueError(f"Skill 名称必须与目录名一致：{path}")
    if not isinstance(description, str) or not description.strip():
        raise ValueError(f"Skill 描述不能为空：{path}")
    if len(description) > MAX_DESCRIPTION_CHARS:
        raise ValueError(f"Skill 描述过长：{path}")
    return SkillInfo(name=name, description=description.strip(), directory=directory)


def _discover_from(root: Path) -> list[SkillInfo]:
    if not root.is_dir():
        return []
    root = root.resolve()
    skills = []
    for directory in sorted(root.iterdir()):
        if not directory.is_dir():
            continue
        manifest = directory / "SKILL.md"
        if not manifest.is_file():
            continue
        resolved_dir = directory.resolve()
        if not resolved_dir.is_relative_to(root):
            raise PermissionError(f"Skill 路径越界：{manifest}")
        skills.append(_parse_skill(manifest, resolved_dir))
    return skills


def _task_skill_root(task_id: int) -> Path:
    if type(task_id) is not int or task_id < 1:
        raise ValueError("任务编号必须为正整数")
    root = TASK_SKILLS_ROOT.parent.resolve() / TASK_SKILLS_ROOT.name / str(task_id)
    if root.resolve() != root:
        raise PermissionError(f"任务 Skill 目录不能重定向：{root}")
    return root


def create_task_skill(task_id: int, name: str, description: str, instructions: str) -> None:
    if NAME_PATTERN.fullmatch(name) is None:
        raise ValueError("Skill 名称只能包含小写字母、数字和分隔用的连字符")
    description = description.strip()
    instructions = instructions.strip()
    if not description or len(description) > MAX_DESCRIPTION_CHARS:
        raise ValueError(f"Skill 描述必须为 1 到 {MAX_DESCRIPTION_CHARS} 个字符")
    if not instructions:
        raise ValueError("Skill 正文不能为空")

    root = _task_skill_root(task_id)
    destination = root / name
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"该任务已存在同名 Skill：{name}")
    if (SKILLS_ROOT / name / "SKILL.md").is_file():
        raise ValueError(f"该名称已用于通用 Skill，请选择一个新名称：{name}")

    header = yaml.safe_dump(
        {"name": name, "description": description}, allow_unicode=True, sort_keys=False,
    )
    content = f"---\n{header}---\n{instructions}\n".encode("utf-8")
    if len(content) > MAX_SKILL_BYTES:
        raise ValueError(f"Skill 文件不能超过 {MAX_SKILL_BYTES} 字节")

    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".skill-", dir=root) as temporary:
        directory = Path(temporary) / name
        directory.mkdir()
        (directory / "SKILL.md").write_bytes(content)
        directory.rename(destination)


def discover_skills(task_id: int | None = None) -> list[SkillInfo]:
    task_skills = _discover_from(_task_skill_root(task_id)) if task_id is not None else []
    task_names = {skill.name for skill in task_skills}
    return task_skills + [skill for skill in _discover_from(SKILLS_ROOT)
                          if skill.name not in task_names]


def skill_catalog(task_id: int | None = None) -> str:
    items = []
    for skill in discover_skills(task_id):
        item = {"name": skill.name, "description": skill.description}
        candidate = json.dumps([*items, item], ensure_ascii=False)
        if len(candidate) > MAX_CATALOG_CHARS:
            break
        items.append(item)
    return json.dumps(items, ensure_ascii=False)


def explicitly_requested_skills(messages: list, task_id: int | None = None) -> list[dict]:
    """Load skills named with $name in a user message."""
    available = {skill.name: skill for skill in discover_skills(task_id)}
    requested = []
    for message in messages:
        if getattr(message, "type", None) != "human" or not isinstance(message.content, str):
            continue
        for name in re.findall(r"(?<![\w$])\$([a-z0-9]+(?:-[a-z0-9]+)*)", message.content):
            if name in available and name not in requested:
                requested.append(name)
    return [_load_skill(available[name]) for name in requested]


def _find_skill(name: str, task_id: int | None) -> SkillInfo:
    if NAME_PATTERN.fullmatch(name) is None:
        raise ValueError("Skill 名称不合法")
    for skill in discover_skills(task_id):
        if skill.name == name:
            return skill
    raise ValueError(f"未知 Skill：{name}")


def _load_skill(skill: SkillInfo) -> dict:
    return {"name": skill.name, "content": _skill_text(skill.directory / "SKILL.md", skill.directory)}


def load_skill(name: str, *, task_id: int | None = None) -> dict:
    return _load_skill(_find_skill(name, task_id))


def read_skill_resource(
    name: str, relative_path: str, start_char: int = 0, max_chars: int = 12_000,
    *, task_id: int | None = None,
) -> dict:
    skill = _find_skill(name, task_id)
    requested = Path(relative_path)
    if requested.is_absolute() or ".." in requested.parts:
        raise ValueError("Skill 资源必须使用目录内的相对路径")
    path = (skill.directory / relative_path).resolve()
    if not path.is_relative_to(skill.directory):
        raise ValueError("Skill 资源路径越界")
    if not path.is_file():
        raise FileNotFoundError(relative_path)
    if path.stat().st_size > MAX_RESOURCE_BYTES:
        raise ValueError("Skill 资源文件过大")
    if start_char < 0 or not 1 <= max_chars <= 30_000:
        raise ValueError("读取范围不合法")
    content = path.read_text(encoding="utf-8")
    chunk = content[start_char:start_char + max_chars]
    end = start_char + len(chunk)
    return {
        "name": name,
        "path": relative_path,
        "content": chunk,
        "next_char": end if end < len(content) else None,
    }


if __name__ == "__main__":
    for skill in discover_skills():
        print(f"{skill.name}: {skill.description}")
