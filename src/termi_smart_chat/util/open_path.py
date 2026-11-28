import os
import subprocess
import sys
from pathlib import Path


def open_path(path: Path) -> None:
    """用系统关联的应用打开本地文件。"""
    if sys.platform == "win32":
        os.startfile(path)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])
