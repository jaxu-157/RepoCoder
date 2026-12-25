from pathlib import Path

from pptx import Presentation


def read_pptx_slide(
    root: Path,
    relative_path: str,
    slide_number: int = 1,
    start_char: int = 0,
    max_chars: int = 12000,
) -> dict:
    target = (root / relative_path).resolve()

    if not target.is_relative_to(root):
        raise ValueError("PPTX 不在工作仓库内")
    if not target.is_file():
        raise FileNotFoundError(relative_path)
    if target.suffix.lower() != ".pptx":
        raise ValueError("指定文件不是 PPTX")
    if start_char < 0 or not 1 <= max_chars <= 30000:
        raise ValueError(
            f"读取范围不合法：start_char 必须 >= 0，max_chars 必须在 1 到 30000 之间（当前 start_char={start_char}, max_chars={max_chars}）"
        )

    presentation = Presentation(str(target))
    if not 1 <= slide_number <= len(presentation.slides):
        raise ValueError(
            f"幻灯片编号超出范围：必须在 1 到 {len(presentation.slides)} 之间（当前 slide_number={slide_number}）"
        )

    slide = presentation.slides[slide_number - 1]
    parts = []

    for shape in slide.shapes:
        if shape.has_text_frame and shape.text.strip():
            parts.append(shape.text.strip())

        if shape.has_table:
            for row in shape.table.rows:
                cells = [cell.text.strip() for cell in row.cells]
                parts.append(" | ".join(cells))

    text = "\n".join(parts)
    chunk = text[start_char:start_char + max_chars]
    end_char = start_char + len(chunk)

    return {
        "file": relative_path,
        "slide": slide_number,
        "total_slides": len(presentation.slides),
        "text": chunk,
        "next_char": end_char if end_char < len(text) else None,
    }