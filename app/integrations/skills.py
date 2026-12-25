"""Discover, evaluate, promote, revise, and read general, user-persistent, and task-specific skills."""

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from app.persistence.storage import trusted_data_dir

SKILLS_ROOT = Path(__file__).resolve().parent.parent.parent / "skills"
TASK_SKILLS_ROOT = trusted_data_dir() / "task_skills"
USER_SKILLS_ROOT = trusted_data_dir() / "user_skills"
MAX_SKILL_BYTES = 64_000
MAX_RESOURCE_BYTES = 256_000
MAX_CATALOG_CHARS = 4_000
MAX_DESCRIPTION_CHARS = 500
NAME_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")

# Evaluation & lifecycle thresholds
PROMOTE_THRESHOLD = 0.60
REVISION_THRESHOLD = 0.50
DEMOTE_THRESHOLD = 0.35
SKILL_DECAY_DAYS = 90.0

SECRET_PATTERN = re.compile(
    r"(?:sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z\-_]{20,}|"
    r"(?:api[_-]?key|secret|password|passwd|token|cookie)\s*[:=]\s*['\"]?[A-Za-z0-9_\-./]{8,})",
    re.I,
)


@dataclass(frozen=True)
class SkillInfo:
    name: str
    description: str
    directory: Path
    scope: str = "builtin"
    status: str = "active"
    score: float = 1.0


def _now_iso(now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _eval_file() -> Path:
    return USER_SKILLS_ROOT / "evaluations.json"


def _load_evaluations() -> dict[str, dict]:
    path = _eval_file()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_evaluations(data: dict[str, dict]) -> None:
    USER_SKILLS_ROOT.mkdir(parents=True, exist_ok=True)
    target = _eval_file()
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)


def evaluate_score(entry: dict, *, now: datetime | None = None) -> float:
    """Compute time-decayed Bayesian success score in [0.0, 1.0] for a skill."""
    uses = max(0, int(entry.get("uses", 0)))
    successes = max(0, int(entry.get("successes", 0)))
    failures = max(0, int(entry.get("failures", 0)))
    total = max(uses, successes + failures)
    # Bayesian smoothing: 0/0 -> 0.50, 1/1 -> 0.67, 2/2 -> 0.75, 0/2 -> 0.25
    base = (successes + 1.0) / (total + 2.0)

    ref_time = _parse_iso(entry.get("last_used_at")) or _parse_iso(entry.get("updated_at"))
    if ref_time is not None:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (current - ref_time).total_seconds() / 86400.0)
        if age_days > SKILL_DECAY_DAYS:
            extra_windows = (age_days - SKILL_DECAY_DAYS) / SKILL_DECAY_DAYS
            decay = max(0.50, 0.85 ** extra_windows)
            base *= decay
    return round(min(1.0, max(0.0, base)), 4)


def _derive_status(entry: dict, *, now: datetime | None = None) -> tuple[str, float]:
    score = evaluate_score(entry, now=now)
    failures = max(0, int(entry.get("failures", 0)))
    if score < DEMOTE_THRESHOLD and failures >= 2:
        return "demoted", score
    if score < REVISION_THRESHOLD and failures >= 1:
        return "needs_revision", score
    return "active", score


def _sanitize_check(description: str, instructions: str) -> None:
    if SECRET_PATTERN.search(description) or SECRET_PATTERN.search(instructions):
        raise ValueError("Skill 内容疑似包含密钥、令牌或密码，禁止持久化保存")


def _skill_text(path: Path, directory: Path) -> str:
    path = path.resolve()
    if not path.is_relative_to(directory):
        raise PermissionError(f"Skill 路径越界：{path}")
    if path.stat().st_size > MAX_SKILL_BYTES:
        raise ValueError(f"Skill 文件过大：{path}")
    return path.read_text(encoding="utf-8")


def _parse_skill(path: Path, directory: Path, *, scope: str = "builtin",
                 status: str = "active", score: float = 1.0) -> SkillInfo:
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
    return SkillInfo(
        name=name,
        description=description.strip(),
        directory=directory,
        scope=scope,
        status=status,
        score=score,
    )


def _discover_from(root: Path, *, scope: str = "builtin",
                   evals: dict[str, dict] | None = None,
                   include_demoted: bool = False,
                   now: datetime | None = None) -> list[SkillInfo]:
    if not root.is_dir():
        return []
    root = root.resolve()
    skills = []
    for directory in sorted(root.iterdir()):
        if not directory.is_dir() or directory.name.startswith("."):
            continue
        manifest = directory / "SKILL.md"
        if not manifest.is_file():
            continue
        resolved_dir = directory.resolve()
        if not resolved_dir.is_relative_to(root):
            raise PermissionError(f"Skill 路径越界：{manifest}")
        status, score = "active", 1.0
        if scope == "user" and evals is not None:
            entry = evals.get(directory.name)
            if entry:
                status, score = _derive_status(entry, now=now)
                if status == "demoted" and not include_demoted:
                    continue
        skills.append(_parse_skill(manifest, resolved_dir, scope=scope, status=status, score=score))
    if scope == "user":
        skills.sort(key=lambda s: (-s.score, s.name))
    return skills


def _task_skill_root(task_id: int) -> Path:
    if type(task_id) is not int or task_id < 1:
        raise ValueError("任务编号必须为正整数")
    root = TASK_SKILLS_ROOT.parent.resolve() / TASK_SKILLS_ROOT.name / str(task_id)
    if root.resolve() != root:
        raise PermissionError(f"任务 Skill 目录不能重定向：{root}")
    return root


def _write_skill_dir(root: Path, name: str, description: str, instructions: str, *, overwrite: bool) -> None:
    if NAME_PATTERN.fullmatch(name) is None:
        raise ValueError("Skill 名称只能包含小写字母、数字和分隔用的连字符")
    description = description.strip()
    instructions = instructions.strip()
    if not description or len(description) > MAX_DESCRIPTION_CHARS:
        raise ValueError(f"Skill 描述必须为 1 到 {MAX_DESCRIPTION_CHARS} 个字符")
    if not instructions:
        raise ValueError("Skill 正文不能为空")

    header = yaml.safe_dump(
        {"name": name, "description": description}, allow_unicode=True, sort_keys=False,
    )
    content = f"---\n{header}---\n{instructions}\n".encode("utf-8")
    if len(content) > MAX_SKILL_BYTES:
        raise ValueError(f"Skill 文件不能超过 {MAX_SKILL_BYTES} 字节")

    root.mkdir(parents=True, exist_ok=True)
    destination = root / name
    if not overwrite and (destination.exists() or destination.is_symlink()):
        raise FileExistsError(f"已存在同名 Skill：{name}")

    with TemporaryDirectory(prefix=".skill-", dir=root) as temporary:
        directory = Path(temporary) / name
        directory.mkdir()
        (directory / "SKILL.md").write_bytes(content)
        if overwrite and destination.exists():
            (destination / "SKILL.md").write_bytes(content)
        else:
            directory.rename(destination)


def create_task_skill(task_id: int, name: str, description: str, instructions: str) -> None:
    root = _task_skill_root(task_id)
    destination = root / name
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"该任务已存在同名 Skill：{name}")
    if (SKILLS_ROOT / name / "SKILL.md").is_file():
        raise ValueError(f"该名称已用于通用 Skill，请选择一个新名称：{name}")
    _write_skill_dir(root, name, description, instructions, overwrite=False)


def promote_task_skill(task_id: int, name: str, *, now: datetime | None = None) -> dict:
    """Validate, sanitize, and promote a task skill into persistent user_skills."""
    if NAME_PATTERN.fullmatch(name) is None:
        raise ValueError("Skill 名称不合法")
    if (SKILLS_ROOT / name / "SKILL.md").is_file():
        raise ValueError(f"内置通用 Skill 已占用名称：{name}")
    src_dir = _task_skill_root(task_id) / name
    manifest = src_dir / "SKILL.md"
    if not manifest.is_file():
        raise FileNotFoundError(f"任务 {task_id} 中不存在 Skill：{name}")

    text = _skill_text(manifest, src_dir.resolve())
    info = _parse_skill(manifest, src_dir.resolve(), scope="task")
    _, _, body = text[4:].partition("\n---\n")
    _sanitize_check(info.description, body)

    _write_skill_dir(USER_SKILLS_ROOT, name, info.description, body.strip(), overwrite=True)

    evals = _load_evaluations()
    ts = _now_iso(now)
    entry = dict(evals.get(name) or {})
    entry.setdefault("uses", 0)
    entry.setdefault("successes", 0)
    entry.setdefault("failures", 0)
    entry.setdefault("revisions", 0)
    entry["uses"] += 1
    entry["successes"] += 1
    entry["scope"] = "user"
    entry["source_task_id"] = task_id
    entry["last_used_at"] = ts
    entry["updated_at"] = ts
    status, score = _derive_status(entry, now=now)
    entry["status"] = status
    entry["score"] = score
    evals[name] = entry
    _save_evaluations(evals)
    return entry


def revise_user_skill(
    name: str,
    description: str,
    instructions: str,
    reason: str = "",
    *,
    task_id: int | None = None,
    now: datetime | None = None,
) -> dict:
    """Revise a persisted user skill (or an in-task skill if not yet promoted) and recover evaluation."""
    if NAME_PATTERN.fullmatch(name) is None:
        raise ValueError("Skill 名称只能包含小写字母、数字和分隔用的连字符")
    if (SKILLS_ROOT / name / "SKILL.md").is_file():
        raise ValueError(f"内置通用 Skill 不可修改：{name}")

    user_target = USER_SKILLS_ROOT / name / "SKILL.md"
    task_target = (_task_skill_root(task_id) / name / "SKILL.md") if task_id is not None else None
    if not user_target.is_file():
        if task_target is not None and task_target.is_file():
            _sanitize_check(description, instructions)
            _write_skill_dir(_task_skill_root(task_id), name, description, instructions, overwrite=True)
            return {
                "scope": "task",
                "status": "active",
                "score": 0.67,
                "revisions": 1,
                "last_revision_reason": reason.strip()[:200],
            }
        raise FileNotFoundError(f"用户持久化 Skill 不存在：{name}")

    _sanitize_check(description, instructions)
    _write_skill_dir(USER_SKILLS_ROOT, name, description, instructions, overwrite=True)

    evals = _load_evaluations()
    ts = _now_iso(now)
    entry = dict(evals.get(name) or {"uses": 1, "successes": 1, "failures": 0, "revisions": 0})
    entry["revisions"] = int(entry.get("revisions", 0)) + 1
    # Lift evaluation score after a substantive revision so it gets a fair probation window.
    prev_failures = max(0, int(entry.get("failures", 0)))
    entry["failures"] = max(0, prev_failures // 2 - 1) if prev_failures > 0 else 0
    entry["successes"] = max(int(entry.get("successes", 0)) + 1, entry["failures"] + 1)
    entry["uses"] = max(int(entry.get("uses", 0)), entry["successes"] + entry["failures"])
    entry["scope"] = "user"
    entry["last_revision_reason"] = reason.strip()[:200]
    entry["last_used_at"] = ts
    entry["updated_at"] = ts
    status, score = _derive_status(entry, now=now)
    entry["status"] = status
    entry["score"] = score
    evals[name] = entry
    _save_evaluations(evals)
    return entry


def evaluate_and_promote(
    task_id: int | None,
    records: list[dict],
    *,
    succeeded: bool,
    allow_promote: bool = True,
    now: datetime | None = None,
) -> dict:
    """Update evaluation metrics for loaded user skills and auto-promote verified task skills."""
    from app.agent.workflow import strategy
    mode = strategy.learning_mode()
    if mode == "off" or os.getenv("REPOCODER_AUTO_PROMOTE_SKILLS", "1") != "1":
        return {"evaluated": [], "promoted": []}
    if mode == "low":
        allow_promote = False

    evals = _load_evaluations()
    ts = _now_iso(now)
    evaluated = []
    promoted = []

    used_names: set[str] = set()
    for record in records or []:
        if record.get("tool_name") == "load_skill" and record.get("status") == "success":
            args = record.get("arguments") or {}
            sname = args.get("name")
            if isinstance(sname, str) and NAME_PATTERN.fullmatch(sname):
                used_names.add(sname)

    # 1. Update evaluations for any persisted user skills used in this run
    changed = False
    for name in sorted(used_names):
        if not (USER_SKILLS_ROOT / name / "SKILL.md").is_file():
            continue
        entry = dict(evals.get(name) or {"uses": 0, "successes": 0, "failures": 0, "revisions": 0, "scope": "user"})
        entry["uses"] = int(entry.get("uses", 0)) + 1
        if succeeded:
            entry["successes"] = int(entry.get("successes", 0)) + 1
        else:
            entry["failures"] = int(entry.get("failures", 0)) + 1
        entry["last_used_at"] = ts
        entry["updated_at"] = ts
        status, score = _derive_status(entry, now=now)
        entry["status"] = status
        entry["score"] = score
        evals[name] = entry
        evaluated.append({"name": name, "status": status, "score": score})
        changed = True

    if changed:
        _save_evaluations(evals)

    # 2. Promote newly created task skills from verified completed runs
    if succeeded and allow_promote and task_id is not None:
        task_root = _task_skill_root(task_id)
        for skill in _discover_from(task_root, scope="task"):
            if (SKILLS_ROOT / skill.name / "SKILL.md").is_file():
                continue
            try:
                entry = promote_task_skill(task_id, skill.name, now=now)
                if entry.get("score", 0.0) >= PROMOTE_THRESHOLD:
                    promoted.append({"name": skill.name, "score": entry["score"]})
            except (ValueError, PermissionError, OSError):
                continue

    return {"evaluated": evaluated, "promoted": promoted}


def list_skill_evaluations(*, now: datetime | None = None) -> list[dict]:
    """Return evaluation summary for all persisted user skills."""
    evals = _load_evaluations()
    rows = []
    for name, entry in sorted(evals.items()):
        if not (USER_SKILLS_ROOT / name / "SKILL.md").is_file():
            continue
        status, score = _derive_status(entry, now=now)
        rows.append({**entry, "name": name, "status": status, "score": score})
    rows.sort(key=lambda r: (-r["score"], r["name"]))
    return rows


def discover_skills(task_id: int | None = None, *, include_demoted: bool = False,
                    now: datetime | None = None) -> list[SkillInfo]:
    task_skills = _discover_from(_task_skill_root(task_id), scope="task") if task_id is not None else []
    seen = {skill.name for skill in task_skills}
    evals = _load_evaluations()
    user_skills = [
        skill for skill in _discover_from(
            USER_SKILLS_ROOT, scope="user", evals=evals, include_demoted=include_demoted, now=now
        )
        if skill.name not in seen
    ]
    seen.update(skill.name for skill in user_skills)
    builtin_skills = [
        skill for skill in _discover_from(SKILLS_ROOT, scope="builtin")
        if skill.name not in seen
    ]
    return task_skills + user_skills + builtin_skills


def skill_catalog(task_id: int | None = None) -> str:
    items = []
    for skill in discover_skills(task_id):
        desc = skill.description
        if skill.scope == "user" and skill.status == "needs_revision":
            desc = f"[需修订 eval={skill.score:.2f}] {desc}"
        item = {"name": skill.name, "description": desc}
        candidate = json.dumps([*items, item], ensure_ascii=False)
        if len(candidate) > MAX_CATALOG_CHARS:
            break
        items.append(item)
    return json.dumps(items, ensure_ascii=False)


def explicitly_requested_skills(messages: list, task_id: int | None = None) -> list[dict]:
    """Load skills named with $name in a user message."""
    available = {skill.name: skill for skill in discover_skills(task_id, include_demoted=True)}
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
    for skill in discover_skills(task_id, include_demoted=True):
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
        raise ValueError(
            f"读取范围不合法：start_char 必须 >= 0，max_chars 必须在 1 到 30000 之间（当前 start_char={start_char}, max_chars={max_chars}）"
        )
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
        print(f"{skill.name} [{skill.scope}/{skill.status}]: {skill.description}")
