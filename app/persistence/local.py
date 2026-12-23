"""Local derived data, kept outside the workspace and scoped to the active DB."""
import hashlib
import os
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from pathspec import GitIgnoreSpec

EXCLUDED = {".git", ".venv", "venv", ".repocoder_deps", "__pycache__", "node_modules",
            ".pytest_cache", ".mypy_cache", ".ruff_cache", ".idea", "dist", "dist-agents",
            ".next", ".cache", "build", ".tox", ".hg", ".svn"}
SECRET = {".env", ".npmrc", ".netrc", "id_rsa", "id_ed25519", "credentials.json"}


def key(root):
    return os.path.normcase(str(Path(root).resolve()))


def digest(data):
    return hashlib.sha256(data).hexdigest()


@contextmanager
def store():
    from app.persistence import db
    path = Path(db.DB_PATH).with_suffix(".harness.sqlite")
    with closing(sqlite3.connect(path, timeout=10)) as conn, conn:
        conn.row_factory = sqlite3.Row
        if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS blobs(hash TEXT PRIMARY KEY, data BLOB);
            CREATE TABLE IF NOT EXISTS changes(id INTEGER PRIMARY KEY, repo TEXT, run INTEGER,
              actor INTEGER, path TEXT, old TEXT, new TEXT, origin TEXT, undone INTEGER DEFAULT 0);
            CREATE INDEX IF NOT EXISTS by_run ON changes(repo, run);
            CREATE TABLE IF NOT EXISTS coverage(repo TEXT, run INTEGER, detail TEXT, PRIMARY KEY(repo,run));
            CREATE TABLE IF NOT EXISTS undos(id INTEGER PRIMARY KEY, repo TEXT, run INTEGER, path TEXT,
              restored TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS artifacts(id INTEGER PRIMARY KEY, repo TEXT, task INTEGER,
              run INTEGER, call TEXT, body BLOB, created INTEGER DEFAULT(unixepoch()));
            CREATE TABLE IF NOT EXISTS documents(repo TEXT, path TEXT, stamp TEXT, revision TEXT,
              chunks TEXT, PRIMARY KEY(repo,path));
            CREATE TABLE IF NOT EXISTS vectors(repo TEXT, model TEXT, hash TEXT, vector BLOB,
              PRIMARY KEY(repo,model,hash));
            CREATE TABLE IF NOT EXISTS memory(id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT,
              body TEXT, source TEXT, state TEXT, updated INTEGER DEFAULT(unixepoch()),
              expires INTEGER, UNIQUE(scope,body));
            CREATE TABLE IF NOT EXISTS preferences(scope TEXT PRIMARY KEY, enabled INTEGER);
            PRAGMA user_version=1;
            """)
        yield conn


def allowed(rel):
    p = Path(rel)
    name = p.name.lower()
    return (not p.is_absolute() and ".." not in p.parts and ":" not in rel
            and not any(part.lower() in EXCLUDED for part in p.parts)
            and name not in SECRET and not name.startswith(".env.")
            and p.suffix.lower() not in {".key", ".pem", ".pfx", ".p12"})


def safe_path(root, rel):
    p = root / rel
    if not allowed(rel) or p == root or not p.is_relative_to(root) or p.resolve() != p:
        raise ValueError(f"路径超出可用范围：{rel}")
    if p.is_symlink() or p.is_junction() or (p.exists() and (not p.is_file() or p.stat().st_nlink != 1)):
        raise ValueError(f"不能处理链接或非普通文件：{rel}")
    return p


def files(root):
    from app.persistence import db
    control = Path(db.DB_PATH).resolve().parent
    stack = [(root, [])]
    while stack:
        folder, specs = stack.pop()
        if folder == control and folder != root:
            continue
        ignore = folder / ".gitignore"
        try:
            if ignore.is_file() and not ignore.is_symlink() and ignore.stat().st_size < 250000:
                spec = GitIgnoreSpec.from_lines(ignore.read_text(encoding="utf-8", errors="replace").splitlines())
                specs = [*specs, (folder, spec)]
            entries = sorted(folder.iterdir(), key=lambda f: f.name)
        except (OSError, ValueError):
            continue
        for p in entries:
            try:
                rel = p.relative_to(root).as_posix()
                if folder == control and p.name.startswith((Path(db.DB_PATH).stem+".", "checkpoints.db")):
                    continue
                if not allowed(rel) or p.is_symlink() or p.is_junction():
                    continue
                directory = p.is_dir()
                if any(spec.match_file(p.relative_to(base).as_posix() + ("/" if directory else ""))
                       for base, spec in specs):
                    continue
                if directory:
                    stack.append((p, specs))
                elif p.is_file() and p.stat().st_nlink == 1 and p.resolve() == p:
                    yield rel, p
            except OSError:
                continue
