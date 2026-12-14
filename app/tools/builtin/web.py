import hashlib
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urljoin

import httpx
from app.security.sandbox.resources import file_writes
from app.config import positive_int_env
from app.security.net_policy import public_url
from bs4 import BeautifulSoup


def read_webpage(url: str, max_chars: int = 12000) -> dict:
    if not public_url(url):
        raise ValueError("只允许读取公开的 http/https 网页")
    if not 1 <= max_chars <= 30000:
        raise ValueError("max_chars 必须在 1 到 30000 之间")

    with httpx.Client(timeout=positive_int_env("REPOCODER_WEB_TIMEOUT_SECONDS", 90),
                      follow_redirects=False) as client:
        current_url = url
        for _ in range(6):
            if not public_url(current_url):
                raise ValueError("网页跳转到了非公开地址")
            response = client.get(current_url)
            if response.status_code not in {301, 302, 303, 307, 308}:
                break
            location = response.headers.get("location")
            if not location:
                raise ValueError("网页跳转缺少 Location")
            current_url = urljoin(str(response.url), location)
        else:
            raise ValueError("网页跳转次数过多")
    response.raise_for_status()

    content_type = response.headers.get("content-type", "")
    if content_type and "html" not in content_type.lower():
        raise ValueError(f"该地址返回的不是 HTML 网页：{content_type}")

    soup = BeautifulSoup(response.text, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else ""

    for element in soup(["script", "style", "noscript"]):
        element.decompose()

    content = soup.find("main") or soup.find("article") or soup.body or soup
    text = content.get_text(separator="\n", strip=True)

    return {
        "url": str(response.url),
        "title": title,
        "text": text[:max_chars],
        "truncated": len(text) > max_chars,
    }


def download_public_file(root: Path, url: str, relative_path: str,
                         max_mb: int = 100) -> dict:
    """Download public data into the workspace through the host's configured proxy."""
    if not 1 <= max_mb <= 500:
        raise ValueError("max_mb 必须在 1 到 500 之间")
    root = root.resolve(strict=True)
    target = (root / relative_path).resolve()
    if target == root or not target.is_relative_to(root):
        raise ValueError("下载位置必须在工作仓库内")
    if not target.parent.is_dir():
        raise FileNotFoundError(f"目标目录不存在：{target.parent}")
    if target.exists():
        raise FileExistsError(str(target))

    limit = max_mb * 1024 * 1024
    current_url = url
    with httpx.Client(timeout=positive_int_env("REPOCODER_WEB_TIMEOUT_SECONDS", 90),
                      follow_redirects=False) as client:
        for _ in range(6):
            if not public_url(current_url):
                raise ValueError("只允许下载公开的 http/https 地址")
            with client.stream("GET", current_url) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("下载跳转缺少 Location")
                    current_url = urljoin(str(response.url), location)
                    continue
                response.raise_for_status()
                content_length = response.headers.get("content-length")
                if content_length and int(content_length) > limit:
                    raise ValueError("下载文件超过大小上限")
                digest = hashlib.sha256()
                total = 0
                temporary_path = None
                try:
                    with NamedTemporaryFile(dir=target.parent, prefix=".repocoder-download-",
                                            delete=False) as temporary:
                        temporary_path = Path(temporary.name)
                        for chunk in response.iter_bytes():
                            total += len(chunk)
                            if total > limit:
                                raise ValueError("下载文件超过大小上限")
                            temporary.write(chunk)
                            digest.update(chunk)
                    with file_writes(root, [target]):
                        if target.exists():
                            raise FileExistsError(str(target))
                        temporary_path.rename(target)
                except BaseException:
                    if temporary_path is not None:
                        temporary_path.unlink(missing_ok=True)
                    raise
                return {"url": str(response.url), "path": str(target.relative_to(root)),
                        "bytes": total, "sha256": digest.hexdigest()}
        raise ValueError("下载跳转次数过多")
