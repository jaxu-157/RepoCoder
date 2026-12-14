"""Keep the agent control plane outside repositories it may edit."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def trusted_data_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else Path.home() / ".local" / "share"
    directory = base / "RepoCoder" / "data"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def migrate_database(source: Path, destination: Path) -> None:
    if destination.exists() or not source.is_file():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + ".migrating")
    with closing(sqlite3.connect(source)) as old, closing(sqlite3.connect(temporary)) as new:
        old.backup(new)
    temporary.replace(destination)


def trusted_database(name: str) -> Path:
    if name not in {"repocoder.db", "checkpoints.db"}:
        raise ValueError("未知的 RepoCoder 数据库")
    destination = trusted_data_dir() / name
    migrate_database(PROJECT_ROOT / name, destination)
    return destination
