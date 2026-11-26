import json
import re
from datetime import datetime

from rich.cells import cell_len

from termi_smart_chat.i18n import t
from termi_smart_chat.util.time import to_local, utc_now

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean_text(text: str) -> str:
    """过滤 C0/C1 控制字符，保留换行和制表符。"""
    return _CONTROL.sub("", text)


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def format_time(value: datetime) -> str:
    return to_local(value).strftime("%H:%M")


def format_date(value: datetime) -> str:
    return to_local(value).strftime("%Y-%m-%d")


def clip_text(text: str, width: int) -> str:
    """压成一行，超出宽度时在末尾加省略号。"""
    text = " ".join(clean_text(text).split())
    if width <= 0 or not text:
        return ""
    if cell_len(text) <= width:
        return text
    if width == 1:
        return "…"
    kept = ""
    for char in text:
        if cell_len(kept + char) > width - 1:
            break
        kept += char
    return kept + "…"


def format_local(value: datetime) -> str:
    return to_local(value).strftime("%Y-%m-%d %H:%M")


def relative_ago(value: datetime) -> str:
    seconds = max(0, int((utc_now() - value).total_seconds()))
    if seconds < 3600:
        return t("presence.minutes_ago", n=seconds // 60)
    if seconds < 86400:
        return t("presence.hours_ago", n=seconds // 3600)
    return t("presence.days_ago", n=seconds // 86400)


def system_text(content: str) -> str:
    try:
        data = json.loads(content)
        return t(data["key"], **data.get("params", {}))
    except (ValueError, KeyError, TypeError):
        return clean_text(content)
