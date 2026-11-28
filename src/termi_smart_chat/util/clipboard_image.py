"""本机剪贴板读图与终端拖放路径解析工具。"""

from pathlib import Path
import shlex
import shutil
import subprocess
import sys

from PIL import Image, ImageGrab

from termi_smart_chat.util.time import utc_now


def parse_dropped_paths(text: str) -> list[Path]:
    """将终端拖放产生的粘贴文本解析为存在的本地文件路径列表。"""
    raw = text.strip()
    if not raw:
        return []
    candidates: list[str] = []
    for line in raw.splitlines():
        item = line.strip()
        if not item:
            continue
        if item.startswith("& "):
            item = item[2:].strip()
        direct = _strip_quotes(item)
        if direct and _is_local_file(direct):
            candidates.append(direct)
            continue
        try:
            parts = shlex.split(item, posix=sys.platform != "win32")
        except ValueError:
            return []
        if not parts:
            return []
        for part in parts:
            cleaned = _strip_quotes(part)
            if not cleaned or not _is_local_file(cleaned):
                return []
            candidates.append(cleaned)
    paths: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        resolved = Path(candidate).expanduser().resolve()
        if resolved not in seen:
            seen.add(resolved)
            paths.append(resolved)
    return paths


def grab_clipboard_upload(tmp_dir: Path) -> Path | None:
    """读取本机剪贴板中的图片或复制的文件；无图片/文件时返回 None。"""
    try:
        content = ImageGrab.grabclipboard()
    except Exception:  # noqa: BLE001 - clipboard may be unavailable in headless/SSH terminals
        content = None

    if isinstance(content, Image.Image):
        return _save_clipboard_image(content, tmp_dir)
    if isinstance(content, list):
        for entry in content:
            candidate = Path(str(entry)).expanduser()
            if candidate.is_file():
                return candidate.resolve()
    if sys.platform.startswith("linux"):
        return _grab_linux_clipboard_png(tmp_dir)
    return None


def _save_clipboard_image(image: Image.Image, tmp_dir: Path) -> Path:
    tmp_dir.mkdir(parents=True, exist_ok=True)
    stamp = utc_now().strftime("%Y%m%d%H%M%S%f")
    target = tmp_dir / f"clipboard-{stamp}.png"
    image.save(target, format="PNG")
    return target


def _grab_linux_clipboard_png(tmp_dir: Path) -> Path | None:
    commands: list[list[str]] = []
    if shutil.which("wl-paste"):
        commands.append(["wl-paste", "--no-newline", "--type", "image/png"])
    if shutil.which("xclip"):
        commands.append(["xclip", "-selection", "clipboard", "-t", "image/png", "-o"])
    for cmd in commands:
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=2, check=False)
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0 and proc.stdout:
            tmp_dir.mkdir(parents=True, exist_ok=True)
            stamp = utc_now().strftime("%Y%m%d%H%M%S%f")
            target = tmp_dir / f"clipboard-{stamp}.png"
            target.write_bytes(proc.stdout)
            return target
    return None


def _strip_quotes(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1].strip()
    return text


def _is_local_file(value: str) -> bool:
    if value.startswith(("http://", "https://", "tsc://")):
        return False
    try:
        path = Path(value).expanduser()
        return path.is_file()
    except OSError:
        return False
