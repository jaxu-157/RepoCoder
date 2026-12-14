import os
import stat
from dataclasses import dataclass
from pathlib import Path
from app.persistence.storage import PROJECT_ROOT


@dataclass(frozen=True)
class ExternalFileGrant:
    path: Path
    resolved_path: Path
    writable: bool = False
    kind: str = "file"

    def checked_path(self, *, for_write: bool = False) -> Path:
        if for_write and not self.writable:
            raise PermissionError("这个外部文件只有读取权限")
        if self.path.resolve(strict=True) != self.resolved_path:
            raise PermissionError("外部文件路径已改变，请重新指定")
        matches_kind = (self.resolved_path.is_dir() if self.kind == "directory"
                        else self.resolved_path.is_file())
        if not matches_kind:
            raise FileNotFoundError(self.path)
        return self.resolved_path

    def as_record(self) -> dict:
        return {
            "path": str(self.path),
            "resolved_path": str(self.resolved_path),
            "mode": "write" if self.writable else "read",
            "kind": self.kind,
        }


def grant_external_files(root: Path, files: list[dict] | None) -> tuple[ExternalFileGrant, ...]:
    grants: dict[Path, ExternalFileGrant] = {}
    for item in files or []:
        raw = Path(item["path"]).expanduser()
        mode = item["mode"]
        kind = item.get("kind", "file")
        if not raw.is_absolute():
            raise ValueError("外部文件必须使用绝对路径")
        if mode not in ("read", "write"):
            raise ValueError("外部文件权限只能是 read 或 write")
        path = Path(os.path.abspath(raw))
        resolved = path.resolve(strict=True)
        if kind not in {"file", "directory"}:
            raise ValueError("资料类型必须是文件或文件夹")
        if kind == "directory":
            if not resolved.is_dir():
                raise ValueError(f"指定的不是文件夹：{path}")
            local = os.environ.get("LOCALAPPDATA")
            storage = ((Path(local) if local else Path.home() / ".local" / "share")
                       / "RepoCoder").resolve()
            if (root.is_relative_to(resolved) or storage.is_relative_to(resolved)
                    or resolved.is_relative_to(storage)):
                raise ValueError("请选择独立的参考目录，不能包含主仓库或 RepoCoder 数据目录")
            if mode == "write" and (PROJECT_ROOT.is_relative_to(resolved)
                                    or resolved.is_relative_to(PROJECT_ROOT)):
                raise ValueError("参考目录的写权限不能覆盖 RepoCoder 程序文件")
        elif not resolved.is_file():
            raise ValueError(f"指定的不是文件：{path}")
        if resolved.is_relative_to(root):
            raise ValueError(f"文件已经位于工作仓库内：{path}")
        previous = grants.get(resolved)
        grants[resolved] = ExternalFileGrant(
            path=path,
            resolved_path=resolved,
            writable=mode == "write" or (previous.writable if previous else False),
            kind=kind,
        )
    return tuple(grants.values())


def restore_external_files(records: list[dict]) -> tuple[ExternalFileGrant, ...]:
    return tuple(
        ExternalFileGrant(
            path=Path(item["path"]),
            resolved_path=Path(item["resolved_path"]),
            writable=item["mode"] == "write",
            kind=item.get("kind", "file"),
        )
        for item in records
    )


def selected_file(
    grants: tuple[ExternalFileGrant, ...], file_id: int, *, for_write: bool = False
) -> Path:
    if not 0 <= file_id < len(grants):
        raise ValueError("未知的外部文件编号")
    if grants[file_id].kind != "file":
        raise ValueError("指定的资料是目录，请使用参考目录工具")
    return grants[file_id].checked_path(for_write=for_write)


def selected_directory(grants, directory_id: int, *, for_write: bool = False) -> Path:
    if not 0 <= directory_id < len(grants) or grants[directory_id].kind != "directory":
        raise ValueError("未知的参考目录编号")
    return grants[directory_id].checked_path(for_write=for_write)


def directory_entry(root: Path, relative_path: str, *, for_write: bool = False) -> Path:
    """Check each component before giving an external file to a reader or editor."""
    relative = Path(relative_path)
    if (not relative.parts or relative.anchor
            or any(part.lower() in {"..", ".git", ".venv", "__pycache__"}
                   or part.lower().startswith(".env") or ":" in part
                   or part.endswith((" ", ".")) or Path(part).is_reserved()
                   for part in relative.parts)):
        raise ValueError("请指定参考目录内的相对文件路径")
    target = root
    for part in relative.parts:
        target = target / part
        try:
            info = target.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise PermissionError("参考目录工具不能访问符号链接或重解析点")
    if not target.resolve().is_relative_to(root):
        raise PermissionError("文件路径超出了参考目录")
    if for_write and target.exists() and target.stat().st_nlink > 1:
        raise PermissionError("参考目录工具不能写入带硬链接的文件")
    return target
