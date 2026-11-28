import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse
import webbrowser

_ALLOWED_URL_SCHEMES = frozenset({"http", "https"})


def open_path(path: Path) -> None:
    """用系统关联的应用打开本地文件。"""
    if sys.platform == "win32":
        os.startfile(path)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])


def validate_external_url(url: str) -> str | None:
    """校验外链仅允许 http/https 且包含有效主机，无效返回 None。"""
    cleaned = url.strip()
    if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in _ALLOWED_URL_SCHEMES or not parsed.netloc:
        return None
    return cleaned


def open_url(url: str) -> None:
    """仅打开经校验的 http/https 外部链接。"""
    safe = validate_external_url(url)
    if safe is None:
        raise ValueError("unsupported url scheme")
    webbrowser.open(safe, new=2)
