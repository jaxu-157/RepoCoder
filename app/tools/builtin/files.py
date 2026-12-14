from pathlib import Path


def list_files(root: Path) -> list[str]:
    result = []
    
    for current_dir, dirs, filenames in root.walk():
        dirs[:] = [
            name for name in dirs
            if name not in {".git", ".venv", "venv", ".repocoder_deps", "__pycache__"}
        ]
        
        for filename in filenames:
            path = current_dir / filename
            result.append(path.relative_to(root).as_posix())
            
    return result


def read_file(
    root: Path,
    relative_path: str,
    start_line: int = 1,
    max_lines: int = 100,
) -> list[dict]:
    if start_line < 1 or not 1 <= max_lines <= 200:
        raise ValueError("读取范围不合法")
    
    target = (root / relative_path).resolve()
    
    if not target.is_relative_to(root):
        raise ValueError("文件不在工作仓库内")
    if not target.is_file():
        raise FileNotFoundError(relative_path)
    
    result = []
    with target.open("r", encoding="utf-8") as file:
        for number, line in enumerate(file, start=1):
            if number < start_line:
                continue
            if number >= start_line + max_lines:
                break
            result.append({
                "line": number,
                "text": line.rstrip("\r\n"),
            })
    
    return result


def search_text(
    root: Path,
    keyword: str,
    max_results: int = 100,
) -> list[dict]:
    if not keyword:
        raise ValueError("关键词不能为空")
    
    matches = []
    
    for relative_path in list_files(root):
        target = (root / relative_path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            continue
        
        try:
            with target.open("r", encoding="utf-8") as file:
                for number, line in enumerate(file, start=1):
                    if keyword in line:
                        matches.append({
                            "file": relative_path,
                            "line": number,
                            "text": line.rstrip("\r\n"),
                        })
                    if(len(matches) >= max_results):
                        return matches
        except (UnicodeDecodeError, OSError):
            continue
    
    return matches   