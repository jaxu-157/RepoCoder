from pathlib import Path


def resolve_workspace(repo_path: str) -> Path:
    root = Path(repo_path).expanduser().resolve()
    
    if not root.is_dir():
        raise ValueError(f"仓库目录不存在：{root}")
    
    return root