from pathlib import Path

import pymupdf


def read_pdf_page(
    root: Path,
    relative_path: str,
    page_number: int = 1,
    start_char: int = 0,
    max_chars: int = 12000,
) -> dict:
    target = (root / relative_path).resolve()

    if not target.is_relative_to(root):
        raise ValueError("PDF 不在工作仓库内")
    if not target.is_file():
        raise FileNotFoundError(relative_path)
    if target.suffix.lower() != ".pdf":
        raise ValueError("指定文件不是 PDF")
    if start_char < 0 or not 1 <= max_chars <= 30000:
        raise ValueError(
            f"读取范围不合法：start_char 必须 >= 0，max_chars 必须在 1 到 30000 之间（当前 start_char={start_char}, max_chars={max_chars}）"
        )

    with pymupdf.open(target) as document:
        if not 1 <= page_number <= document.page_count:
            raise ValueError(
                f"页码超出 PDF 范围：必须在 1 到 {document.page_count} 之间（当前 page_number={page_number}）"
            )

        text = document[page_number - 1].get_text()
        chunk = text[start_char:start_char + max_chars]
        end_char = start_char + len(chunk)

        return {
            "file": relative_path,
            "page": page_number,
            "total_pages": document.page_count,
            "text": chunk,
            "next_char": end_char if end_char < len(text) else None,
        }