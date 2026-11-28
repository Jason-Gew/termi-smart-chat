"""跨平台文件系统辅助工具（Windows 磁盘枚举与安全文件大小读取）。"""

import os
from pathlib import Path
import string
import sys


def is_windows_platform(platform_name: str | None = None) -> bool:
    """判断目标平台是否为 Windows。"""
    return (platform_name or sys.platform).startswith("win")


def list_windows_drives() -> list[Path]:
    """枚举当前 Windows 系统中可访问的逻辑磁盘根目录（如 C:\\、D:\\）。"""
    listdrives = getattr(os, "listdrives", None)
    if callable(listdrives):
        drives = [Path(drive) for drive in listdrives() if drive]
        if drives:
            return sorted(drives, key=lambda p: str(p).upper())
    found: list[Path] = []
    for letter in string.ascii_uppercase:
        root = Path(f"{letter}:\\")
        if root.exists():
            found.append(root)
    return found


def safe_file_size(path: Path) -> int | None:
    """安全读取普通文件字节数；目录或无权访问路径返回 None。"""
    try:
        if path.is_dir():
            return None
        return path.stat().st_size
    except OSError:
        return None
