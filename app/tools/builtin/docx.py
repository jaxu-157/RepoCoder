from pathlib import Path

from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph


def read_docx(
    root: Path,
    relative_path: str,
    start_char: int = 0,
    max_chars: int = 12000,
) -> dict:
    target = (root / relative_path).resolve()

    if not target.is_relative_to(root):
        raise ValueError("DOCX 不在工作仓库内")
    if not target.is_file():
        raise FileNotFoundError(relative_path)
    if target.suffix.lower() != ".docx":
        raise ValueError("指定文件不是 DOCX")
    if start_char < 0 or not 1 <= max_chars <= 30000:
        raise ValueError(
            f"读取范围不合法：start_char 必须 >= 0，max_chars 必须在 1 到 30000 之间（当前 start_char={start_char}, max_chars={max_chars}）"
        )

    document = Document(str(target))
    parts = []

    for block in document.iter_inner_content():
        if isinstance(block, Paragraph):
            if block.text.strip():
                parts.append(block.text.strip())

        elif isinstance(block, Table):
            for row in block.rows:
                cells = [cell.text.strip() for cell in row.cells]
                parts.append(" | ".join(cells))

    text = "\n".join(parts)
    chunk = text[start_char:start_char + max_chars]
    end_char = start_char + len(chunk)

    return {
        "file": relative_path,
        "text": chunk,
        "next_char": end_char if end_char < len(text) else None,
    }